"""The OpenAI Agents adapter through a ScriptedModel that reports gpt-4o usage."""

import asyncio
import contextlib
import gc
import threading
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import pytest

pytest.importorskip("agents")

from agents import (  # noqa: E402
    Agent,
    FunctionTool,
    RunConfig,
    Runner,
    function_tool,
    trace,
)
from agents.items import ToolCallOutputItem  # noqa: E402
from agents.testing.model import (  # noqa: E402
    ModelStep,
    ScriptedModel,
    assistant_message,
    function_call,
)
from agents.tracing import get_trace_provider  # noqa: E402
from agents.usage import Usage  # noqa: E402
from contract import *  # noqa: E402, F403
from contract import (  # noqa: E402
    DENY,
    EMAIL,
    LOOKUP,
    Call,
    Result,
    Say,
    Step,
    flushed,
    load_rules,
    named,
    roots,
)

import haltwatch  # noqa: E402
from haltwatch.adapters import openai_agents as adapter  # noqa: E402
from haltwatch.adapters.openai_agents import GUARDRAIL, HaltwatchHooks  # noqa: E402
from haltwatch.fingerprint import fingerprint  # noqa: E402
from sdk_fakes import FakeServer  # noqa: E402

USAGE = Usage(requests=1, input_tokens=1000, output_tokens=100, total_tokens=1100)


class FakeModel(ScriptedModel):
    def __init__(self, steps: Sequence[Step]) -> None:
        super().__init__(
            [
                ModelStep(output=[function_call(s.name, s.args, call_id=f"call-{i}")], usage=USAGE)
                if isinstance(s, Call)
                else ModelStep(output=[assistant_message(s.text)], usage=USAGE)
                for i, s in enumerate(steps)
            ]
        )
        self.model = "gpt-4o"


class OpenAIDriver:
    framework = "openai-agents"

    def __init__(self) -> None:
        self.models: list[FakeModel] = []
        self.ran: list[tuple[str, dict[str, Any]]] = []
        ran = self.ran

        @function_tool
        def lookup_order(order_id: str) -> str:
            ran.append(("lookup_order", {"order_id": order_id}))
            return "shipped"

        @function_tool
        def send_email(to: str, subject: str = "", api_key: str = "") -> str:
            ran.append(("send_email", {"to": to, "subject": subject, "api_key": api_key}))
            return f"sent to {to}"

        @function_tool
        def fail_order(order_id: str) -> str:
            ran.append(("fail_order", {"order_id": order_id}))
            raise ValueError("no such order")

        self.tools: list[FunctionTool] = [lookup_order, send_email, fail_order]

    @property
    def model_calls(self) -> int:
        return sum(len(m.calls) for m in self.models)

    def agent(self, steps: Sequence[Step], name: str) -> Agent[Any]:
        model = FakeModel(steps)
        self.models.append(model)
        return Agent(name=name, model=model, tools=list(self.tools))

    @staticmethod
    def result(output: Any) -> Result:
        returns = [
            str(item.output) for item in output.new_items if isinstance(item, ToolCallOutputItem)
        ]
        return Result(answer=str(output.final_output), tool_results=returns)

    async def arun(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        try:
            output = await Runner.run(
                self.agent(steps, agent), "hi", hooks=HaltwatchHooks(summaries=summaries)
            )
            return self.result(output)
        except Exception as exc:
            return Result(error=exc)

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        return asyncio.run(self.arun(steps, summaries=summaries, agent=agent))

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]:
        async def main() -> list[Result]:
            return list(await asyncio.gather(*(self.arun(steps) for steps in step_lists)))

        return asyncio.run(main())

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter, "HOOKS", (*adapter.HOOKS, "on_everything"))


@pytest.fixture(autouse=True)
def only_our_trace_processor() -> Iterator[None]:
    """Keep OpenAI's own exporter out of the tests (no network, no 'no API key' lines)."""
    multi = get_trace_provider()._multi_processor  # type: ignore[attr-defined]
    saved = list(multi._processors)
    adapter._install_processor()
    assert adapter._processor is not None
    multi.set_processors([adapter._processor])
    yield
    multi.set_processors(saved)


@pytest.fixture
def driver() -> OpenAIDriver:
    return OpenAIDriver()


def test_a_stop_inside_a_guardrail_comes_out_wrapped_and_is_found(
    driver: OpenAIDriver, nr: FakeServer
) -> None:
    nr.set(status="killed")
    haltwatch.api._controller.poll_once()  # type: ignore[union-attr]
    result = driver.run(EMAIL)  # killed at the first model call: unwrapped
    assert isinstance(result.error, haltwatch.AgentKilled)
    nr.set(status="active")
    haltwatch.api._controller.poll_once()  # type: ignore[union-attr]

    load_rules(nr, {"pattern": "send_email", "action": "approve", "timeout_s": 600})
    nr.set(approval_states=[nr.approval("denied", reason="Denied: the agent was killed")])
    result = driver.run(EMAIL)  # killed while waiting: raised inside the guardrail
    assert type(result.error).__name__ == "UserError"
    assert isinstance(haltwatch.stopped_by(result.error), haltwatch.AgentKilled)
    stopped = [
        r for r in roots(flushed(nr)) if r["attributes"].get("haltwatch.run.outcome") == "stopped"
    ]
    assert len(stopped) == 2


def test_a_failed_run_closes_as_failed_not_stopped(nr: FakeServer) -> None:
    model = ScriptedModel([ModelStep.raise_error(RuntimeError("provider down"))])
    model.model = "gpt-4o"  # type: ignore[attr-defined]

    async def main() -> None:
        with pytest.raises(RuntimeError, match="provider down"):
            await Runner.run(Agent(name="support", model=model), "hi", hooks=HaltwatchHooks())

    asyncio.run(main())
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "AgentRunError"
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_tracing_off_still_gates_and_closes_the_run(driver: OpenAIDriver, nr: FakeServer) -> None:
    load_rules(nr, DENY)

    async def main() -> Any:
        return await Runner.run(
            driver.agent(EMAIL, "support"),
            "hi",
            hooks=HaltwatchHooks(),
            run_config=RunConfig(tracing_disabled=True),
        )

    output = asyncio.run(main())
    assert driver.ran == []
    assert [str(i.output) for i in output.new_items if isinstance(i, ToolCallOutputItem)] == [
        "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    ]
    assert len(roots(flushed(nr))) == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"order_id": "A1"}', {"order_id": "A1"}),
        ("", {}),
        ("{not json", {"input": "{not json"}),
        ("[1, 2]", {"input": [1, 2]}),
    ],
)
def test_tool_arguments_are_parsed_forgivingly(raw: str, expected: object) -> None:
    assert adapter._arguments(raw) == expected


def test_deeply_nested_tool_arguments_are_taken_as_text() -> None:
    raw = "[" * 100_000
    assert adapter._arguments(raw) == {"input": raw}


def test_malformed_tool_arguments_never_crash_the_run(nr: FakeServer) -> None:
    @function_tool(strict_mode=False)
    def note(text: str = "") -> str:
        return "ok"

    script = ScriptedModel(
        [
            ModelStep(output=[function_call("note", "{not json", call_id="c1")], usage=USAGE),
            ModelStep(output=[assistant_message("done")], usage=USAGE),
        ]
    )
    script.model = "gpt-4o"  # type: ignore[attr-defined]
    output = asyncio.run(
        Runner.run(Agent(name="support", model=script, tools=[note]), "hi", hooks=HaltwatchHooks())
    )
    assert output.final_output == "done"  # the SDK told the model its arguments were bad
    [tool_span] = named(flushed(nr), "execute_tool note")
    assert tool_span["attributes"]["haltwatch.tool.input_fp"] == fingerprint({"input": "{not json"})


def test_tools_are_guarded_once(driver: OpenAIDriver, nr: FakeServer) -> None:
    driver.run(LOOKUP)
    driver.run(LOOKUP)
    for tool in driver.tools:
        assert [g for g in tool.tool_input_guardrails or [] if g is GUARDRAIL] == [GUARDRAIL]


def test_a_secret_in_json_string_arguments_is_masked_in_the_preview(
    driver: OpenAIDriver, nr: FakeServer
) -> None:
    load_rules(nr, {"pattern": "send_email", "action": "approve", "timeout_s": 600})
    nr.set(approval_states=[nr.approval("approved")])
    steps = [
        Call("send_email", {"to": "a@b.c", "api_key": "sk-test-123"}),
        Say("Done."),
    ]
    assert driver.run(steps).error is None
    [create] = nr.bodies("/v1/control/approvals")
    assert "sk-test-123" not in str(create["preview"])
    assert create["preview"]["api_key"] == "••••••"
    assert create["preview"]["to"] == "a@b.c"


def test_one_agent_instance_run_twice_concurrently_keeps_the_runs_apart(nr: FakeServer) -> None:
    # One Agent, shared. Tracing is on, so the adapter keys each run by its OpenAI trace; each
    # run still gets its own HaltwatchHooks (the hooks are only per-run when tracing is off).
    class BarrierModel(FakeModel):
        def __init__(self, steps: Sequence[Step], barrier: asyncio.Barrier) -> None:
            super().__init__(steps)
            self.barrier = barrier

        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.wait_for(self.barrier.wait(), timeout=5)  # both runs are mid-model
            return await super().get_response(*args, **kwargs)

    async def main() -> list[Any]:
        barrier = asyncio.Barrier(2)
        agent = Agent(name="support", model=BarrierModel([Say("hi"), Say("hi")], barrier))
        return list(
            await asyncio.gather(
                *(Runner.run(agent, "hi", hooks=HaltwatchHooks()) for _ in range(2))
            )
        )

    outputs = asyncio.run(main())
    assert [o.final_output for o in outputs] == ["hi", "hi"]
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    assert len(roots(spans)) == 2
    for trace_id in traces:
        [root] = [r for r in roots(spans) if r["trace_id"] == trace_id]
        [model] = [s for s in named(spans, "chat gpt-4o") if s["trace_id"] == trace_id]
        assert model["parent_span_id"] == root["span_id"]


class UsageModel(ScriptedModel):
    """A scripted model with its own usage numbers; an optional barrier forces overlap."""

    def __init__(
        self, steps: Sequence[Step], tokens: int, barrier: asyncio.Barrier | None = None
    ) -> None:
        usage = Usage(
            requests=1, input_tokens=tokens, output_tokens=tokens // 10, total_tokens=tokens
        )
        super().__init__(
            [
                ModelStep(output=[function_call(s.name, s.args, call_id="call-0")], usage=usage)
                if isinstance(s, Call)
                else ModelStep(output=[assistant_message(s.text)], usage=usage)
                for s in steps
            ]
        )
        self.model = "gpt-4o"
        self.barrier = barrier

    async def get_response(self, *args: Any, **kwargs: Any) -> Any:
        if self.barrier is not None:
            await asyncio.wait_for(self.barrier.wait(), timeout=5)
        return await super().get_response(*args, **kwargs)


@function_tool
def lookup_order(order_id: str) -> str:
    return "shipped"


def test_two_runs_under_one_shared_trace_are_one_run_with_their_own_model_spans(
    nr: FakeServer,
) -> None:
    async def main() -> None:
        barrier = asyncio.Barrier(2)
        agents = [
            Agent(
                name=name,
                model=UsageModel(LOOKUP, tokens, barrier),
                tools=[lookup_order],
            )
            for name, tokens in (("a", 1000), ("b", 2000))
        ]
        with trace("outer"):
            await asyncio.gather(
                *(Runner.run(agent, "hi", hooks=HaltwatchHooks()) for agent in agents)
            )

    asyncio.run(main())
    spans = flushed(nr)
    assert len(nr.bodies("/v1/runs")) == 1
    [root] = roots(spans)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 4
    for agent, tokens in (("a", "1000"), ("b", "2000")):
        mine = [m for m in models if m["attributes"]["gen_ai.agent.name"] == agent]
        assert [m["attributes"]["gen_ai.usage.input_tokens"] for m in mine] == [tokens] * 2
    for span in models + named(spans, "execute_tool lookup_order"):
        assert span["parent_span_id"] == root["span_id"]
        assert "error.type" not in span["attributes"]
    assert len(named(spans, "execute_tool lookup_order")) == 2


def test_a_failed_untraced_run_closes_as_failed_when_its_hooks_are_released(
    nr: FakeServer,
) -> None:
    model = ScriptedModel([ModelStep.raise_error(RuntimeError("provider down"))])
    model.model = "gpt-4o"  # type: ignore[attr-defined]

    async def attempt(hooks: HaltwatchHooks) -> None:
        with contextlib.suppress(RuntimeError):
            await Runner.run(
                Agent(name="support", model=model),
                "hi",
                hooks=hooks,
                run_config=RunConfig(tracing_disabled=True),
            )

    hooks = HaltwatchHooks()
    asyncio.run(attempt(hooks))
    assert roots(flushed(nr)) == []  # still open: nothing says the run failed yet
    del hooks
    gc.collect()
    adapter._drain()  # the close happens at the next Haltwatch hook or trace end
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "AgentRunError"
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_overlapping_untraced_runs_keep_their_tool_calls_apart(nr: FakeServer) -> None:
    async def main() -> None:
        barrier = asyncio.Barrier(2)
        agents = [
            Agent(name=name, model=UsageModel(LOOKUP, 1000, barrier), tools=[lookup_order])
            for name in ("a", "b")
        ]
        config = RunConfig(tracing_disabled=True)
        await asyncio.gather(
            *(
                Runner.run(agent, "hi", hooks=HaltwatchHooks(), run_config=config)
                for agent in agents
            )
        )

    asyncio.run(main())
    spans = flushed(nr)
    assert len(roots(spans)) == 2
    for agent in ("a", "b"):
        mine = [s for s in spans if s["attributes"].get("gen_ai.agent.name") == agent]
        [tool] = [s for s in mine if s["name"] == "execute_tool lookup_order"]
        [root] = [r for r in roots(spans) if r["trace_id"] == tool["trace_id"]]
        assert tool["parent_span_id"] == root["span_id"]
        assert {s["trace_id"] for s in mine} == {tool["trace_id"]}


def test_releasing_hooks_while_the_lock_is_held_does_not_deadlock(nr: FakeServer) -> None:
    model = ScriptedModel([ModelStep.raise_error(RuntimeError("provider down"))])
    model.model = "gpt-4o"  # type: ignore[attr-defined]

    async def attempt(hooks: HaltwatchHooks) -> None:
        with contextlib.suppress(RuntimeError):
            await Runner.run(
                Agent(name="support", model=model),
                "hi",
                hooks=hooks,
                run_config=RunConfig(tracing_disabled=True),
            )

    hooks = HaltwatchHooks()
    hooks.cycle = hooks  # type: ignore[attr-defined]  # only the cyclic GC can free it
    asyncio.run(attempt(hooks))
    del hooks
    collector = threading.Thread(target=gc.collect)
    with adapter._lock:  # the collector may run while a Haltwatch call holds the lock
        collector.start()
        collector.join(timeout=2)
        finished = not collector.is_alive()
    collector.join()
    assert finished, "the finalizer blocked on the adapter lock"
    adapter._drain()
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "AgentRunError"
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_a_cancelled_run_closes_as_failed(nr: FakeServer) -> None:
    class SlowModel(FakeModel):
        async def get_response(self, *args: Any, **kwargs: Any) -> Any:
            await asyncio.sleep(5)
            return await super().get_response(*args, **kwargs)

    async def main() -> None:
        agent = Agent(name="support", model=SlowModel([Say("hi")]))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(Runner.run(agent, "hi", hooks=HaltwatchHooks()), 0.2)

    asyncio.run(main())
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "CancelledError"
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_replacing_the_trace_processors_gets_ours_back(nr: FakeServer) -> None:
    from agents import set_trace_processors

    set_trace_processors([])  # the fixture restores the list afterwards
    hooks = HaltwatchHooks()
    model = FakeModel([Say("hi")])
    asyncio.run(Runner.run(Agent(name="support", model=model), "hi", hooks=hooks))
    [root] = roots(flushed(nr))
    assert "error.type" not in root["attributes"]
    assert len(nr.bodies("/v1/runs")) == 1


def test_the_exit_drain_closes_a_released_failed_run(nr: FakeServer) -> None:
    model = ScriptedModel([ModelStep.raise_error(RuntimeError("provider down"))])
    model.model = "gpt-4o"  # type: ignore[attr-defined]

    async def attempt(hooks: HaltwatchHooks) -> None:
        with contextlib.suppress(RuntimeError):
            await Runner.run(
                Agent(name="support", model=model),
                "hi",
                hooks=hooks,
                run_config=RunConfig(tracing_disabled=True),
            )

    hooks = HaltwatchHooks()
    asyncio.run(attempt(hooks))
    del hooks
    gc.collect()
    adapter._drain()  # what atexit calls
    [root] = roots(flushed(nr))
    assert root["attributes"]["error.type"] == "AgentRunError"


def test_overlapping_runs_keep_their_tool_spans_apart(nr: FakeServer) -> None:
    class SharedModel(ScriptedModel):
        """One model for both runs: it answers from the input, so the runs can't steal steps."""

        def __init__(self, barrier: asyncio.Barrier) -> None:
            super().__init__([])
            self.model = "gpt-4o"
            self.barrier = barrier

        async def get_response(
            self, system_instructions: Any, input: Any, *a: Any, **kw: Any
        ) -> Any:
            after_tool = isinstance(input, list) and any(
                isinstance(i, dict) and i.get("type") == "function_call_output" for i in input
            )
            if not after_tool:
                await asyncio.wait_for(self.barrier.wait(), timeout=5)  # both runs are mid-model
            step = Say("done") if after_tool else Call("lookup_order", {"order_id": "A1"})
            return await FakeModel([step]).get_response(system_instructions, input, *a, **kw)

    async def main() -> None:
        agent = Agent(name="support", model=SharedModel(asyncio.Barrier(2)), tools=[lookup_order])
        await asyncio.gather(*(Runner.run(agent, "hi", hooks=HaltwatchHooks()) for _ in range(2)))

    asyncio.run(main())
    spans = flushed(nr)
    assert len(roots(spans)) == 2
    tools = named(spans, "execute_tool lookup_order")
    assert len(tools) == 2
    for tool in tools:
        [root] = [r for r in roots(spans) if r["trace_id"] == tool["trace_id"]]
        assert tool["parent_span_id"] == root["span_id"]
