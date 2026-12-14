"""The Pydantic AI adapter through a FunctionModel that reports gpt-4o / openai usage."""

import asyncio
import os
import threading
from collections.abc import Iterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("pydantic_ai")
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from contract import *  # noqa: E402, F403
from contract import Call, Result, Say, Step, flushed, named, roots  # noqa: E402
from pydantic_ai import Agent  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402
from pydantic_ai.models.test import TestModel  # noqa: E402
from pydantic_ai.usage import RequestUsage  # noqa: E402

import haltwatch  # noqa: E402
from haltwatch.adapters import pydantic_ai as adapter  # noqa: E402
from haltwatch.adapters._kit import RunHandle  # noqa: E402
from haltwatch.adapters.pydantic_ai import HaltwatchCapability  # noqa: E402
from sdk_fakes import FakeServer  # noqa: E402


class FakeModel(FunctionModel):
    @property
    def system(self) -> str:
        return "openai"


class PydanticDriver:
    framework = "pydantic-ai"

    def __init__(self) -> None:
        self.model_calls = 0
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.lock = threading.Lock()

    def agent(
        self, steps: Sequence[Step], summaries: Mapping[str, Any] | None, name: str
    ) -> Agent[None, str]:
        script = iter(steps)

        def respond(messages: Any, info: AgentInfo) -> ModelResponse:
            with self.lock:
                self.model_calls += 1
            step = next(script)
            part = (
                ToolCallPart(step.name, step.args)
                if isinstance(step, Call)
                else TextPart(step.text)
            )
            return ModelResponse(
                parts=[part],
                usage=RequestUsage(input_tokens=1000, output_tokens=100),
                model_name="gpt-4o",
            )

        agent: Agent[None, str] = Agent(
            FakeModel(respond, model_name="gpt-4o"),
            name=name,
            capabilities=[HaltwatchCapability(summaries=summaries)],
        )
        ran = self.ran

        @agent.tool_plain
        def lookup_order(order_id: str) -> str:
            ran.append(("lookup_order", {"order_id": order_id}))
            return "shipped"

        @agent.tool_plain
        def send_email(to: str, subject: str = "", api_key: str = "") -> str:
            ran.append(("send_email", {"to": to, "subject": subject, "api_key": api_key}))
            return f"sent to {to}"

        @agent.tool_plain
        def fail_order(order_id: str) -> str:
            ran.append(("fail_order", {"order_id": order_id}))
            raise ValueError("no such order")

        return agent

    @staticmethod
    def result(output: Any) -> Result:
        returns = [
            str(part.content)
            for message in output.all_messages()
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolReturnPart)
        ]
        return Result(answer=str(output.output), tool_results=returns)

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        try:
            return self.result(self.agent(steps, summaries, agent).run_sync("hi"))
        except Exception as exc:
            return Result(error=exc)

    async def arun(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        try:
            return self.result(await self.agent(steps, summaries, agent).run("hi"))
        except Exception as exc:
            return Result(error=exc)

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]:
        async def main() -> list[Result]:
            return list(await asyncio.gather(*(self.arun(steps) for steps in step_lists)))

        return asyncio.run(main())

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter, "CAPABILITY_HOOKS", (*adapter.CAPABILITY_HOOKS, "wrap_everything")
        )


@pytest.fixture(autouse=True)
def event_loop_for_run_sync() -> Iterator[None]:
    """run_sync asks asyncio for the current loop; with none set, Python 3.12 warns and Pydantic AI
    leaves the loop it makes unclosed. Giving each test a loop of its own keeps -W error quiet."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield
    asyncio.set_event_loop(None)
    loop.close()


@pytest.fixture
def driver() -> PydanticDriver:
    return PydanticDriver()


def test_run_stream_and_iter_are_runs_too(nr: FakeServer) -> None:
    """FunctionModel can't stream without a stream function, so this uses Pydantic AI's
    TestModel (it calls each tool once, then answers)."""
    agent: Agent[None, str] = Agent(TestModel(), capabilities=[HaltwatchCapability()])

    @agent.tool_plain
    def lookup_order(order_id: str) -> str:
        return "shipped"

    async def main() -> None:
        async with agent.run_stream("hi") as stream:
            await stream.get_output()
        async with agent.iter("hi") as run:
            async for _ in run:
                pass

    asyncio.run(main())
    spans = flushed(nr)
    assert len(roots(spans)) == 2
    assert len(named(spans, "execute_tool lookup_order")) == 2


def test_plain_sdk_calls_inside_a_tool_nest_in_the_run(
    driver: PydanticDriver, nr: FakeServer
) -> None:
    @haltwatch.tool
    def audit(order_id: str) -> None:
        pass

    agent = driver.agent(
        [Call("audited_lookup", {"order_id": "A1"}), Say("Done.")], None, "support"
    )

    @agent.tool_plain
    def audited_lookup(order_id: str) -> str:
        audit(order_id)
        return "shipped"

    agent.run_sync("hi")
    spans = flushed(nr)
    [root] = roots(spans)
    [inner] = named(spans, "execute_tool audit")
    assert inner["trace_id"] == root["trace_id"]
    assert len(nr.bodies("/v1/runs")) == 1


def test_one_capability_keeps_overlapping_runs_apart(nr: FakeServer) -> None:
    async def main() -> None:
        barrier = asyncio.Barrier(2)

        async def respond(messages: Any, info: AgentInfo) -> ModelResponse:
            async with asyncio.timeout(5):
                await barrier.wait()  # both runs are open before either model call finishes
            return ModelResponse(
                parts=[TextPart("hi")],
                usage=RequestUsage(input_tokens=1000, output_tokens=100),
                model_name="gpt-4o",
            )

        agent: Agent[None, str] = Agent(
            FakeModel(respond, model_name="gpt-4o"), capabilities=[HaltwatchCapability()]
        )
        async with asyncio.timeout(10):
            await asyncio.gather(agent.run("a"), agent.run("b"))

    asyncio.run(main())
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    for span in models:
        assert span["parent_span_id"] == root_of[span["trace_id"]]


def test_a_response_without_usage_never_crashes_the_run(nr: FakeServer) -> None:
    class Bare:  # a response from a model wrapper that doesn't carry usage
        model_name = "gpt-4o"

    async def handler(request_context: Any) -> Any:
        return Bare()

    async def main() -> Any:
        capability = await HaltwatchCapability().for_run(None)  # type: ignore[arg-type]
        request = SimpleNamespace(model=SimpleNamespace(system="openai", model_name="gpt-4o"))
        return await capability.wrap_model_request(
            None,  # type: ignore[arg-type]
            request_context=request,  # type: ignore[arg-type]
            handler=handler,
        )

    before = haltwatch.stats()["internal_errors"]
    assert isinstance(asyncio.run(main()), Bare)
    assert haltwatch.stats()["internal_errors"] == before + 1
    [span] = named(flushed(nr), "chat gpt-4o")
    assert "gen_ai.usage.input_tokens" not in span["attributes"]


def test_a_failing_close_on_success_never_reaches_the_agent(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: RunHandle, error: BaseException | None = None) -> None:
        raise RuntimeError("close bug")

    monkeypatch.setattr(RunHandle, "close", broken)
    agent = Agent(TestModel(), capabilities=[HaltwatchCapability()])
    before = haltwatch.stats()["internal_errors"]
    result = agent.run_sync("hi")
    assert result.output
    assert haltwatch.stats()["internal_errors"] == before + 1
