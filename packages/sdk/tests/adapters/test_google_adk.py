"""The Google ADK adapter through a local fake model that reports gpt-4o / openai usage."""

import pytest

pytest.importorskip("google.adk")

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import itertools  # noqa: E402
import logging  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence  # noqa: E402
from typing import Any  # noqa: E402

from contract import *  # noqa: E402, F403
from contract import BUDGET, LOOKUP, Call, Result, Say, Step, flushed, named, roots  # noqa: E402
from google.adk.agents import LlmAgent, RunConfig  # noqa: E402
from google.adk.agents.run_config import StreamingMode  # noqa: E402
from google.adk.apps import App  # noqa: E402
from google.adk.events import Event  # noqa: E402
from google.adk.models.base_llm import BaseLlm  # noqa: E402
from google.adk.models.llm_request import LlmRequest  # noqa: E402
from google.adk.models.llm_response import LlmResponse  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

import haltwatch  # noqa: E402
from haltwatch import context  # noqa: E402
from haltwatch.adapters import google_adk as adapter  # noqa: E402
from haltwatch.adapters.google_adk import HaltwatchPlugin  # noqa: E402
from haltwatch.fingerprint import fingerprint  # noqa: E402
from sdk_fakes import FakeServer  # noqa: E402

# ADK 2.12 warns once that its default-on JSON_SCHEMA_FOR_FUNC_DECL feature is experimental.
pytestmark = pytest.mark.filterwarnings(r"ignore:\[EXPERIMENTAL\] feature:UserWarning")

# A step may also be a tuple of calls: one model response asking for several tools at once.
Turn = Step | tuple[Call, ...]


def make_runner(agent: LlmAgent, plugin: HaltwatchPlugin) -> Runner:
    """Plugins go on the App: Runner's own `plugins` argument is deprecated in ADK 2.12."""
    return Runner(
        app=App(name="demo", root_agent=agent, plugins=[plugin]),
        session_service=InMemorySessionService(),
        auto_create_session=True,
    )


def start(runner: Runner, run_config: RunConfig | None = None) -> AsyncGenerator[Event, None]:
    return runner.run_async(
        user_id="u",
        session_id=str(uuid.uuid4()),
        new_message=types.Content(role="user", parts=[types.Part(text="hi")]),
        run_config=run_config,
    )


def usage() -> types.GenerateContentResponseUsageMetadata:
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=1000, candidates_token_count=100
    )


class FakeGemini(BaseLlm):
    """A fully local model: each call takes the next scripted step."""

    model: str = "openai/gpt-4o"
    steps: Any = None  # an iterator of Turn
    driver: Any = None  # counts model calls
    barrier: Any = None  # an asyncio.Barrier the calls wait on

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        if self.driver is not None:
            self.driver.count()
        if self.barrier is not None:
            async with asyncio.timeout(5):
                await self.barrier.wait()  # both runs are open before either call finishes
        step = next(self.steps)
        calls = step if isinstance(step, tuple) else (step,) if isinstance(step, Call) else ()
        if calls:
            parts = [
                types.Part(
                    function_call=types.FunctionCall(
                        id=f"call-{next(_ids)}", name=c.name, args=dict(c.args)
                    )
                )
                for c in calls
            ]
        else:
            assert isinstance(step, Say)
            parts = [types.Part(text=step.text)]
        yield LlmResponse(
            content=types.Content(role="model", parts=parts),
            usage_metadata=usage(),
            model_version="gpt-4o",
        )


_ids = itertools.count()


class AdkDriver:
    framework = "google-adk"

    def __init__(self) -> None:
        self.model_calls = 0
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.lock = threading.Lock()

    def count(self) -> None:
        with self.lock:
            self.model_calls += 1

    def tools(self) -> list[Any]:
        ran = self.ran

        def lookup_order(order_id: str) -> str:
            """Look up an order."""
            ran.append(("lookup_order", {"order_id": order_id}))
            return "shipped"

        def send_email(to: str, subject: str = "", api_key: str = "") -> str:
            """Send an email."""
            ran.append(("send_email", {"to": to, "subject": subject, "api_key": api_key}))
            return f"sent to {to}"

        def fail_order(order_id: str) -> str:
            """Fail an order."""
            ran.append(("fail_order", {"order_id": order_id}))
            raise ValueError("no such order")

        return [lookup_order, send_email, fail_order]

    def runner(
        self,
        steps: Sequence[Turn],
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
        tools: Sequence[Any] = (),
    ) -> Runner:
        model = FakeGemini(steps=iter(steps), driver=self)
        return make_runner(
            LlmAgent(name=agent, model=model, tools=[*self.tools(), *tools]),
            HaltwatchPlugin(summaries=summaries),
        )

    async def collect(self, runner: Runner, run_config: RunConfig | None = None) -> Result:
        result = Result()
        try:
            async for event in start(runner, run_config):
                for response in event.get_function_responses():
                    body = response.response or {}
                    result.tool_results.append(str(body.get("result", body.get("error"))))
                if event.is_final_response() and event.content and event.content.parts:
                    text = "".join(p.text or "" for p in event.content.parts)
                    if text:
                        result.answer = text
        except Exception as exc:
            return Result(error=exc)
        return result

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        return asyncio.run(self.arun(steps, summaries=summaries, agent=agent))

    async def arun(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        return await self.collect(self.runner(steps, summaries, agent))

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]:
        async def main() -> list[Result]:
            return list(await asyncio.gather(*(self.arun(steps) for steps in step_lists)))

        return asyncio.run(main())

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter, "HOOKS", (*adapter.HOOKS, "missing_callback"))


@pytest.fixture(autouse=True)
def quiet_adk() -> Iterator[None]:
    """ADK logs its own traceback for every plugin error; the tests expect those errors."""
    logger = logging.getLogger("google_adk")
    level = logger.level
    logger.setLevel(logging.CRITICAL)
    yield
    logger.setLevel(level)


@pytest.fixture
def driver() -> AdkDriver:
    return AdkDriver()


def test_a_stop_comes_out_as_runtime_error_with_our_cause(
    driver: AdkDriver, nr: FakeServer
) -> None:
    nr.set(deny=BUDGET)
    result = driver.run(LOOKUP)
    error = result.error
    assert isinstance(error, RuntimeError)
    assert "Error in plugin 'haltwatch'" in str(error)
    assert isinstance(error.__cause__, haltwatch.BudgetExceeded)
    assert haltwatch.stopped_by(error) is error.__cause__


def test_one_runner_two_overlapping_runs(driver: AdkDriver, nr: FakeServer) -> None:
    async def main() -> list[Result]:
        model = FakeGemini(steps=itertools.repeat(Say("hi")), barrier=asyncio.Barrier(2))
        runner = make_runner(LlmAgent(name="support", model=model), HaltwatchPlugin())
        async with asyncio.timeout(10):
            return list(await asyncio.gather(driver.collect(runner), driver.collect(runner)))

    results = asyncio.run(main())
    assert [r.error for r in results] == [None, None]
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    assert {r["name"] for r in roots(spans)} == {"invoke_agent demo"}
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    for span in models:
        assert span["parent_span_id"] == root_of[span["trace_id"]]


def test_tool_spans_are_keyed_by_function_call_id(driver: AdkDriver, nr: FakeServer) -> None:
    async def main() -> Result:
        barrier = asyncio.Barrier(2)

        async def slow_lookup(order_id: str) -> str:
            """Look up an order, slowly."""
            async with asyncio.timeout(5):
                await barrier.wait()  # both calls are in flight before either finishes
            return "shipped"

        both = (Call("slow_lookup", {"order_id": "A1"}), Call("slow_lookup", {"order_id": "B2"}))
        return await driver.collect(driver.runner([both, Say("Done.")], tools=[slow_lookup]))

    result = asyncio.run(main())
    assert result.error is None and result.tool_results == ["shipped", "shipped"]
    spans = flushed(nr)
    [root] = roots(spans)
    tools = named(spans, "execute_tool slow_lookup")
    assert len(tools) == 2  # same tool name, two calls at once: neither handle is lost
    assert {t["attributes"]["haltwatch.tool.input_fp"] for t in tools} == {
        fingerprint({"order_id": "A1"}),
        fingerprint({"order_id": "B2"}),
    }
    for tool in tools:
        assert tool["parent_span_id"] == root["span_id"]
        assert "error.type" not in tool["attributes"]


def test_plain_sdk_tools_nest_under_the_run(driver: AdkDriver, nr: FakeServer) -> None:
    @haltwatch.tool
    def audit(order_id: str) -> None:
        pass

    def audited_lookup(order_id: str) -> str:
        """Look up an order, with an audit trail."""
        audit(order_id)
        return "shipped"

    steps = [Call("audited_lookup", {"order_id": "A1"}), Say("Done.")]
    result = asyncio.run(driver.collect(driver.runner(steps, tools=[audited_lookup])))
    assert result.error is None
    spans = flushed(nr)
    [root] = roots(spans)
    [outer] = named(spans, "execute_tool audited_lookup")
    [inner] = named(spans, "execute_tool audit")
    assert inner["trace_id"] == root["trace_id"]
    assert inner["parent_span_id"] in {root["span_id"], outer["span_id"]}
    assert len(nr.bodies("/v1/runs")) == 1


def test_a_failing_tool_fails_the_run_and_leaves_no_context_behind(
    driver: AdkDriver, nr: FakeServer
) -> None:
    def broken_lookup(order_id: str) -> str:
        """Look up an order, badly."""
        raise RuntimeError("database down")

    async def main() -> tuple[Result, object]:
        steps = [Call("broken_lookup", {"order_id": "A1"}), Say("Sorry.")]
        result = await driver.collect(driver.runner(steps, tools=[broken_lookup]))
        return result, context.current()

    result, left = asyncio.run(main())
    assert result.error is not None and haltwatch.stopped_by(result.error) is None
    assert left is None
    spans = flushed(nr)
    [root] = roots(spans)
    assert root["attributes"]["error.type"]
    assert "haltwatch.run.outcome" not in root["attributes"]
    [tool] = named(spans, "execute_tool broken_lookup")
    assert tool["attributes"]["error.type"] == "RuntimeError"


def test_a_sub_agent_model_call_carries_its_name(driver: AdkDriver, nr: FakeServer) -> None:
    model = FakeGemini(
        steps=iter([Call("transfer_to_agent", {"agent_name": "billing"}), Say("Billing here.")]),
        driver=driver,
    )
    billing = LlmAgent(name="billing", model=model, description="Handles billing.")
    router = LlmAgent(name="router", model=model, sub_agents=[billing])
    runner = make_runner(router, HaltwatchPlugin())
    result = asyncio.run(driver.collect(runner))
    assert result.error is None and result.answer == "Billing here."
    spans = flushed(nr)
    [root] = roots(spans)
    models = named(spans, "chat gpt-4o")
    assert [m["attributes"]["gen_ai.agent.name"] for m in models] == ["router", "billing"]
    for span in models:
        assert span["parent_span_id"] == root["span_id"]
        assert span["attributes"]["gen_ai.usage.input_tokens"] == "1000"


# --- runs whose end never comes ------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(adapter, "_now", lambda: now[0])
    return now


def endless_runner(plugin: HaltwatchPlugin) -> Runner:
    model = FakeGemini(steps=itertools.repeat(Call("lookup_order", {"order_id": "A1"})))
    return make_runner(LlmAgent(name="support", model=model, tools=AdkDriver().tools()), plugin)


async def abandon(runner: Runner) -> AsyncGenerator[Event, None]:
    """Start a run in a task of its own, take its first event and walk away (the generator
    is kept, unclosed: the run's end callbacks never fire)."""

    async def first() -> AsyncGenerator[Event, None]:
        events = start(runner)
        await anext(events)
        return events

    return await asyncio.create_task(first())


async def close_all(generators: Sequence[AsyncGenerator[Event, None]]) -> None:
    for events in generators:
        with contextlib.suppress(Exception):
            await events.aclose()


def released_leases(nr: FakeServer, wanted: set[str]) -> set[str]:
    deadline = time.monotonic() + 2.0
    while True:
        haltwatch.flush(timeout=2.0)
        released = {str(b.get("lease_id")) for b in nr.bodies("/v1/control/release")}
        if wanted <= released or time.monotonic() > deadline:
            return released & wanted
        time.sleep(0.01)


def test_an_abandoned_run_is_evicted_and_closed(
    driver: AdkDriver, nr: FakeServer, clock: list[float]
) -> None:
    plugin = HaltwatchPlugin()

    async def main() -> Result:
        abandoned = await abandon(endless_runner(plugin))
        assert len(plugin._runs) == 1
        clock[0] += adapter.IDLE_LIMIT_S + 1
        try:
            return await driver.collect(make_runner(driver_agent(driver), plugin))
        finally:
            await close_all([abandoned])

    result = asyncio.run(main())
    assert result.error is None and result.answer == "Order A1 has shipped."
    spans = flushed(nr)
    first = nr.bodies("/v1/runs")[0]["trace_id"]
    [evicted] = [r for r in roots(spans) if r["trace_id"] == first]
    assert evicted["attributes"]["error.type"] == "RunEvicted"
    [later] = [r for r in roots(spans) if r["trace_id"] != first]
    assert "error.type" not in later["attributes"]
    leases = {
        str(m["attributes"]["haltwatch.lease.id"])
        for m in named(spans, "chat gpt-4o")
        if m["trace_id"] == first
    }
    assert leases and released_leases(nr, leases) == leases
    assert list(plugin._runs) == []  # the later run ended normally; nothing is left behind


def test_an_active_run_is_not_evicted(nr: FakeServer, clock: list[float]) -> None:
    plugin = HaltwatchPlugin()
    before = haltwatch.stats()["internal_errors"]

    async def main() -> None:
        abandoned = await abandon(endless_runner(plugin))
        clock[0] += adapter.IDLE_LIMIT_S - 1
        await anext(abandoned)  # activity: a tool call, then the next model call
        clock[0] += 2  # idle 1 s since that activity, but over an hour since it started
        later = await abandon(endless_runner(plugin))
        assert len(plugin._runs) == 2
        # Closing a generator ends its run through after_run_callback, even from another task.
        await close_all([abandoned, later])
        assert len(plugin._runs) == 0

    asyncio.run(main())
    spans = flushed(nr)
    assert len(roots(spans)) == 2
    assert not [r for r in roots(spans) if "error.type" in r["attributes"]]
    assert haltwatch.stats()["internal_errors"] == before


def test_runs_past_the_open_cap_are_closed_not_dropped(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter, "MAX_OPEN_RUNS", 2)
    plugin = HaltwatchPlugin()

    async def main() -> None:
        runner = endless_runner(plugin)
        generators = [await abandon(runner) for _ in range(3)]
        assert len(plugin._runs) == 2
        await close_all(generators)

    asyncio.run(main())
    spans = flushed(nr)
    oldest = nr.bodies("/v1/runs")[0]["trace_id"]
    [evicted] = [r for r in roots(spans) if "error.type" in r["attributes"]]
    assert evicted["trace_id"] == oldest
    assert evicted["attributes"]["error.type"] == "RunEvicted"


def driver_agent(driver: AdkDriver) -> LlmAgent:
    model = FakeGemini(steps=iter(LOOKUP), driver=driver)
    return LlmAgent(name="support", model=model, tools=driver.tools())


# --- streaming ----------------------------------------------------------------------------


class StreamingGemini(FakeGemini):
    """In SSE mode, a partial chunk without usage, then the final aggregate with usage."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        assert stream
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="Hel")]), partial=True
        )
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="Hello.")]),
            usage_metadata=usage(),
            model_version="gpt-4o",
        )


def test_a_streamed_response_records_one_model_call_with_the_final_usage(
    driver: AdkDriver, nr: FakeServer
) -> None:
    runner = make_runner(LlmAgent(name="support", model=StreamingGemini()), HaltwatchPlugin())
    config = RunConfig(streaming_mode=StreamingMode.SSE)
    result = asyncio.run(driver.collect(runner, config))
    assert result.error is None and result.answer == "Hello."
    [model] = named(flushed(nr), "chat gpt-4o")
    assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
    assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"


# --- callers that stop reading early (final review F1) -------------------------------------


def test_turns_that_break_at_the_final_response_are_runs_of_their_own(nr: FakeServer) -> None:
    """ADK's tutorials break out of run_async at the final response: the generator is never
    finished in the caller's task, so the run's end callbacks don't fire there."""
    model = FakeGemini(steps=itertools.repeat(Say("hi")))
    runner = make_runner(LlmAgent(name="support", model=model), HaltwatchPlugin())

    async def main() -> list[object]:
        between: list[object] = []
        for _ in range(3):
            events = start(runner)
            async for event in events:
                if event.is_final_response():
                    break
            between.append(context.current())
        return between

    assert asyncio.run(main()) == [None, None, None]
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 3 and len(set(traces)) == 3
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    models = named(spans, "chat gpt-4o")
    assert sorted(m["trace_id"] for m in models) == sorted(traces)
    for span in models:
        assert span["parent_span_id"] == root_of[span["trace_id"]]


def test_a_tool_runs_with_its_run_as_the_current_span(driver: AdkDriver, nr: FakeServer) -> None:
    seen: list[context.SpanContext | None] = []

    def peek(order_id: str) -> str:
        """Look up an order, noting the current span."""
        seen.append(context.current())
        return "shipped"

    async def main() -> object:
        steps = [Call("peek", {"order_id": "A1"}), Say("Done.")]
        result = await driver.collect(driver.runner(steps, tools=[peek]))
        assert result.error is None
        return context.current()

    assert asyncio.run(main()) is None
    [root] = roots(flushed(nr))
    [current] = seen
    assert current is not None
    assert (current.trace_id, current.span_id) == (root["trace_id"], root["span_id"])


# --- Gemini usage fields (final review F2) -------------------------------------------------


class ThinkingGemini(FakeGemini):
    """Gemini 2.5 reports thinking tokens and tool-use prompt tokens in fields of their own."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="Hello.")]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=1000,
                tool_use_prompt_token_count=20,
                candidates_token_count=100,
                thoughts_token_count=50,
            ),
            model_version="gpt-4o",
        )


def test_thinking_and_tool_use_prompt_tokens_are_counted(driver: AdkDriver, nr: FakeServer) -> None:
    runner = make_runner(LlmAgent(name="support", model=ThinkingGemini()), HaltwatchPlugin())
    result = asyncio.run(driver.collect(runner))
    assert result.error is None and result.answer == "Hello."
    [model] = named(flushed(nr), "chat gpt-4o")
    assert model["attributes"]["gen_ai.usage.input_tokens"] == "1020"
    assert model["attributes"]["gen_ai.usage.output_tokens"] == "150"


class SilentGemini(FakeGemini):
    """Only the candidates count is reported; every other field is None."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="Hello.")]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(candidates_token_count=7),
            model_version="gpt-4o",
        )


def test_usage_fields_left_none_are_not_guessed(driver: AdkDriver, nr: FakeServer) -> None:
    runner = make_runner(LlmAgent(name="support", model=SilentGemini()), HaltwatchPlugin())
    assert asyncio.run(driver.collect(runner)).error is None
    [model] = named(flushed(nr), "chat gpt-4o")
    assert "gen_ai.usage.input_tokens" not in model["attributes"]
    assert model["attributes"]["gen_ai.usage.output_tokens"] == "7"
