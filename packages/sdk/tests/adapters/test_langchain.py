"""The LangChain adapter through create_agent and a fake chat model."""

import asyncio
import itertools
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Annotated, Any

import pytest

pytest.importorskip("langchain")

from contract import *  # noqa: E402, F403
from contract import LOOKUP, Call, Result, Say, Step, flushed, named, roots  # noqa: E402
from langchain.agents import create_agent  # noqa: E402
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage, ToolMessage  # noqa: E402
from langchain_core.tools import InjectedToolCallId, tool  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.errors import ParentCommand  # noqa: E402
from langgraph.graph import START, MessagesState, StateGraph  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402

import haltwatch  # noqa: E402
from haltwatch.adapters import langchain as adapter  # noqa: E402
from haltwatch.adapters.langchain import HaltwatchMiddleware  # noqa: E402
from sdk_fakes import FakeServer  # noqa: E402

USAGE = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}


class FakeChat(GenericFakeChatModel):
    """Scripted responses that report gpt-4o / openai usage, counting calls on the driver."""

    driver: Any = None

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeChat":
        return self

    def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
        params = super()._get_ls_params(stop=stop, **kwargs)
        params["ls_provider"], params["ls_model_name"] = "openai", "gpt-4o"
        return params

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        if self.driver is not None:
            with self.driver.lock:
                self.driver.model_calls += 1
        return super()._generate(*args, **kwargs)


def response(step: Step, index: int) -> AIMessage:
    meta = {"model_name": "gpt-4o"}
    if isinstance(step, Call):
        call = {"name": step.name, "args": step.args, "id": f"call-{index}"}
        return AIMessage(
            content="", tool_calls=[call], usage_metadata=USAGE, response_metadata=meta
        )
    return AIMessage(content=step.text, usage_metadata=USAGE, response_metadata=meta)


class LangChainDriver:
    framework = "langgraph"

    def __init__(self) -> None:
        self.model_calls = 0
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.lock = threading.Lock()

        @tool
        def lookup_order(order_id: str) -> str:
            """Look up an order."""
            self.ran.append(("lookup_order", {"order_id": order_id}))
            return "shipped"

        @tool
        def send_email(to: str, subject: str = "", api_key: str = "") -> str:
            """Send an email."""
            self.ran.append(("send_email", {"to": to, "subject": subject, "api_key": api_key}))
            return f"sent to {to}"

        @tool
        def fail_order(order_id: str) -> str:
            """Always fails."""
            self.ran.append(("fail_order", {"order_id": order_id}))
            raise ValueError("no such order")

        self.tools = [lookup_order, send_email, fail_order]

    def agent(self, steps: Sequence[Step], summaries: Mapping[str, Any] | None, name: str) -> Any:
        model = FakeChat(messages=iter([response(s, i) for i, s in enumerate(steps)]), driver=self)
        return create_agent(
            model,
            tools=self.tools,
            middleware=[HaltwatchMiddleware(summaries=summaries)],
            name=name,
        )

    @staticmethod
    def result(output: dict[str, Any]) -> Result:
        messages = output["messages"]
        return Result(
            answer=str(messages[-1].content),
            tool_results=[str(m.content) for m in messages if isinstance(m, ToolMessage)],
        )

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        try:
            return self.result(
                self.agent(steps, summaries, agent).invoke({"messages": [("user", "hi")]})
            )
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
            output = await self.agent(steps, summaries, agent).ainvoke(
                {"messages": [("user", "hi")]}
            )
            return self.result(output)
        except Exception as exc:
            return Result(error=exc)

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]:
        with ThreadPoolExecutor(max_workers=len(step_lists)) as pool:
            return list(pool.map(self.run, step_lists))

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            adapter, "MIDDLEWARE_HOOKS", (*adapter.MIDDLEWARE_HOOKS, "wrap_everything")
        )


@pytest.fixture
def driver() -> LangChainDriver:
    return LangChainDriver()


def test_plain_sdk_tools_inside_a_langchain_tool_nest_in_the_run(nr: FakeServer) -> None:
    @haltwatch.tool
    def audit(order_id: str) -> None:
        pass

    @tool
    def lookup_order(order_id: str) -> str:
        """Look up an order."""
        audit(order_id)
        return "shipped"

    model = FakeChat(messages=iter([response(s, i) for i, s in enumerate(LOOKUP)]))
    agent = create_agent(model, tools=[lookup_order], middleware=[HaltwatchMiddleware()])
    agent.invoke({"messages": [("user", "hi")]})
    spans = flushed(nr)
    [root] = roots(spans)
    [inner] = named(spans, "execute_tool audit")
    assert inner["trace_id"] == root["trace_id"]
    assert len(nr.bodies("/v1/runs")) == 1


def test_one_middleware_keeps_overlapping_invocations_apart(nr: FakeServer) -> None:
    barrier = threading.Barrier(2, timeout=5)

    class MeetingChat(FakeChat):
        def _generate(self, *args: Any, **kwargs: Any) -> Any:
            barrier.wait()  # both runs are open before either model call finishes
            return super()._generate(*args, **kwargs)

    model = MeetingChat(messages=itertools.cycle([response(Say("hi"), 0)]))
    agent = create_agent(model, tools=[], middleware=[HaltwatchMiddleware()])
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(agent.invoke, {"messages": [("user", "hi")]}) for _ in range(2)]
        for future in futures:
            future.result(timeout=10)
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    for span in models:
        assert span["parent_span_id"] == root_of[span["trace_id"]]


def test_each_invoke_on_a_checkpointed_thread_is_its_own_run(nr: FakeServer) -> None:
    steps: list[Step] = [Say("one"), Say("two")]
    model = FakeChat(messages=iter([response(s, i) for i, s in enumerate(steps)]))
    agent = create_agent(
        model, tools=[], middleware=[HaltwatchMiddleware()], checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "T"}}
    agent.invoke({"messages": [("user", "hi")]}, config=config)
    agent.invoke({"messages": [("user", "again")]}, config=config)
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and traces[0] != traces[1]
    # The second invoke finds the first run's key in the checkpoint: a new run, not a resume.
    assert all("haltwatch.run.resumed" not in r["attributes"] for r in roots(spans))


def test_the_private_run_key_stays_out_of_the_output(nr: FakeServer) -> None:
    model = FakeChat(messages=iter([response(Say("hi"), 0)]))
    output = create_agent(model, tools=[], middleware=[HaltwatchMiddleware()]).invoke(
        {"messages": [("user", "hi")]}
    )
    assert "haltwatch_run" not in output


@tool
def ask_human(question: str) -> str:
    """Ask a person."""
    return str(interrupt(question))


ASK: list[Step] = [Call("ask_human", {"question": "ok?"}), Say("done")]


def interrupting_agent() -> Any:
    model = FakeChat(messages=iter([response(s, i) for i, s in enumerate(ASK)]))
    return create_agent(
        model, tools=[ask_human], middleware=[HaltwatchMiddleware()], checkpointer=InMemorySaver()
    )


def assert_one_unfailed_run(nr: FakeServer) -> None:
    spans = flushed(nr)
    assert len(nr.bodies("/v1/runs")) == 1
    [root] = roots(spans)
    assert "error.type" not in root["attributes"]
    assert "haltwatch.run.outcome" not in root["attributes"]
    assert all(s["trace_id"] == root["trace_id"] for s in spans)
    assert all("error.type" not in s["attributes"] for s in spans)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2  # the second is the model call after the resume
    assert all(m["parent_span_id"] == root["span_id"] for m in models)
    tools = named(spans, "execute_tool ask_human")
    assert len(tools) == 2  # interrupted, then run again on resume
    assert all(t["parent_span_id"] == root["span_id"] for t in tools)


def test_an_interrupt_and_its_resume_are_one_run(nr: FakeServer) -> None:
    agent = interrupting_agent()
    config = {"configurable": {"thread_id": "T"}}
    first = agent.invoke({"messages": [("user", "hi")]}, config=config)
    assert "__interrupt__" in first
    assert roots(flushed(nr)) == []  # the run is still open
    output = agent.invoke(Command(resume="yes"), config=config)
    assert output["messages"][-1].content == "done"
    assert_one_unfailed_run(nr)


def test_an_async_interrupt_and_its_resume_are_one_run(nr: FakeServer) -> None:
    agent = interrupting_agent()
    config = {"configurable": {"thread_id": "T"}}

    async def main() -> None:
        await agent.ainvoke({"messages": [("user", "hi")]}, config=config)
        await agent.ainvoke(Command(resume="yes"), config=config)

    asyncio.run(main())
    assert_one_unfailed_run(nr)


def test_new_input_after_an_interrupt_continues_the_open_run(nr: FakeServer) -> None:
    agent = interrupting_agent()
    config = {"configurable": {"thread_id": "T"}}
    agent.invoke({"messages": [("user", "hi")]}, config=config)
    agent.invoke({"messages": [("user", "never mind")]}, config=config)
    spans = flushed(nr)
    assert len(nr.bodies("/v1/runs")) == 1
    [root] = roots(spans)
    assert "error.type" not in root["attributes"]


def test_a_raised_parent_command_keeps_the_run_open(nr: FakeServer) -> None:
    # A ParentCommand raised through a tool comes from a graph nested inside it, and lands in
    # this agent's graph: the agent carries on, so the run stays open.
    middleware = HaltwatchMiddleware()
    state = middleware._open({}) or {}
    request = SimpleNamespace(
        tool_call={"name": "consult", "args": {}, "id": "call-1"}, state=state
    )

    def consult(request: Any) -> Any:
        raise ParentCommand(Command(graph=Command.PARENT, goto="billing"))

    with pytest.raises(ParentCommand):
        middleware.wrap_tool_call(request, consult)  # type: ignore[arg-type]
    assert list(middleware._runs) == [state["haltwatch_run"]]
    spans = flushed(nr)
    assert roots(spans) == []
    [tool_span] = named(spans, "execute_tool consult")
    assert "error.type" not in tool_span["attributes"]


def test_a_returned_parent_handoff_closes_the_run_unfailed(nr: FakeServer) -> None:
    @tool
    def transfer_to_billing(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command[Any]:
        """Hand the customer to billing."""
        done = ToolMessage("Transferred to billing", tool_call_id=tool_call_id)
        return Command(graph=Command.PARENT, goto="billing", update={"messages": [done]})

    model = FakeChat(messages=iter([response(Call("transfer_to_billing", {}), 0)]))
    support = create_agent(
        model, tools=[transfer_to_billing], middleware=[HaltwatchMiddleware()], name="support"
    )
    parent = StateGraph(MessagesState)
    parent.add_node("support", support, destinations=("billing",))
    parent.add_node("billing", lambda state: {"messages": [AIMessage("Billing here.")]})
    parent.add_edge(START, "support")
    output = parent.compile().invoke({"messages": [("user", "refund please")]})
    assert output["messages"][-1].content == "Billing here."
    spans = flushed(nr)
    [root] = roots(spans)
    assert "error.type" not in root["attributes"]
    assert root["attributes"]["haltwatch.handoff.to"] == "billing"
    assert all(s["attributes"].get("haltwatch.run.outcome") != "stopped" for s in spans)
    [tool_span] = named(spans, "execute_tool transfer_to_billing")
    assert tool_span["parent_span_id"] == root["span_id"]
    assert "error.type" not in tool_span["attributes"]


def test_a_nested_parent_command_inside_a_tool_keeps_the_run_open(nr: FakeServer) -> None:
    def specialist(state: MessagesState) -> Command[Any]:
        answer = ToolMessage("Specialists say yes", tool_call_id="call-0")
        return Command(graph=Command.PARENT, update={"messages": [answer]})

    inner = StateGraph(MessagesState)
    inner.add_node("specialist", specialist)
    inner.add_edge(START, "specialist")
    specialists = inner.compile()

    @tool
    def consult(question: str) -> str:
        """Ask the specialists."""
        specialists.invoke({"messages": [("user", question)]})
        return "unreachable"

    steps: list[Step] = [Call("consult", {"question": "refund?"}), Say("done")]
    model = FakeChat(messages=iter([response(s, i) for i, s in enumerate(steps)]))
    agent = create_agent(model, tools=[consult], middleware=[HaltwatchMiddleware()])
    output = agent.invoke({"messages": [("user", "hi")]})
    assert output["messages"][-1].content == "done"
    spans = flushed(nr)
    [root] = roots(spans)
    assert len(nr.bodies("/v1/runs")) == 1
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    assert all(m["trace_id"] == root["trace_id"] for m in models)
    assert all(m["parent_span_id"] == root["span_id"] for m in models)
    assert "error.type" not in root["attributes"]


def asking_agent(steps: Sequence[Step] | None = None, *, repeat: bool = False) -> Any:
    """An agent whose ask_human tool interrupts, on a checkpointer, and its middleware."""
    script = [response(s, i) for i, s in enumerate(steps or ASK)]
    messages = itertools.cycle(script) if repeat else iter(script)
    middleware = HaltwatchMiddleware()
    agent = create_agent(
        FakeChat(messages=messages),
        tools=[ask_human],
        middleware=[middleware],
        checkpointer=InMemorySaver(),
    )
    return agent, middleware


def thread(name: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": name}}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(adapter, "_now", lambda: now[0])
    return now


def evict_an_idle_run(nr: FakeServer, clock: list[float], steps: Sequence[Step]) -> Any:
    """Thread A interrupts, an hour passes, thread B starts: A's run is evicted."""
    agent, _ = asking_agent(steps)
    assert "__interrupt__" in agent.invoke({"messages": [("user", "hi")]}, config=thread("A"))
    assert "/v1/control/release" not in nr.paths()  # the interrupted run holds its lease
    clock[0] += adapter.IDLE_LIMIT_S + 1
    agent.invoke({"messages": [("user", "hello")]}, config=thread("B"))
    return agent


def test_an_idle_interrupted_run_is_evicted_and_closed(nr: FakeServer, clock: list[float]) -> None:
    evict_an_idle_run(nr, clock, ASK)
    spans = flushed(nr)
    first = nr.bodies("/v1/runs")[0]["trace_id"]
    [evicted] = [r for r in roots(spans) if r["trace_id"] == first]
    assert evicted["attributes"]["error.type"] == "RunEvicted"
    assert "/v1/control/release" in nr.paths()


def test_resuming_an_evicted_run_opens_a_fresh_run(nr: FakeServer, clock: list[float]) -> None:
    steps: list[Step] = [Call("ask_human", {"question": "ok?"}), Say("hello"), Say("done")]
    agent = evict_an_idle_run(nr, clock, steps)
    output = agent.invoke(Command(resume="yes"), config=thread("A"))
    assert output["messages"][-1].content == "done"
    spans = flushed(nr)
    first = nr.bodies("/v1/runs")[0]["trace_id"]
    [resumed] = [r for r in roots(spans) if r["attributes"].get("haltwatch.run.resumed")]
    assert resumed["attributes"]["haltwatch.run.resumed"] is True
    assert resumed["trace_id"] != first
    assert "error.type" not in resumed["attributes"]
    [last_model] = [m for m in named(spans, "chat gpt-4o") if m["trace_id"] == resumed["trace_id"]]
    assert last_model["parent_span_id"] == resumed["span_id"]
    [rerun] = [
        t for t in named(spans, "execute_tool ask_human") if t["trace_id"] == resumed["trace_id"]
    ]
    assert rerun["parent_span_id"] == resumed["span_id"]


def test_runs_past_the_open_cap_are_closed_not_dropped(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter, "MAX_OPEN_RUNS", 2)
    agent, middleware = asking_agent([Call("ask_human", {"question": "ok?"})], repeat=True)
    for name in ("A", "B", "C"):
        agent.invoke({"messages": [("user", "hi")]}, config=thread(name))
    assert len(middleware._runs) == 2
    spans = flushed(nr)
    oldest = nr.bodies("/v1/runs")[0]["trace_id"]
    [evicted] = roots(spans)
    assert evicted["trace_id"] == oldest
    assert evicted["attributes"]["error.type"] == "RunEvicted"


def test_importing_without_langchain_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins
    import importlib
    import sys

    real_import = builtins.__import__

    def no_langchain(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith(("langchain", "langgraph")):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "haltwatch.adapters.langchain", raising=False)
    monkeypatch.setattr(builtins, "__import__", no_langchain)
    with pytest.raises(ImportError, match=r"haltwatch\[langchain\]"):
        importlib.import_module("haltwatch.adapters.langchain")
