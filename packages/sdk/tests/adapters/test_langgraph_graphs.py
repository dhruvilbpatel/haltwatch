"""Hand-built LangGraph graphs: the callback handler, and the ToolNode wrappers."""

# ruff: noqa: F811 - tests take the imported nr fixture as a parameter

import asyncio
import itertools
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any

import pytest

pytest.importorskip("langgraph")

from contract import (  # noqa: E402
    APPROVE,
    BUDGET,
    DENY,
    EMAIL,
    EMAIL_ARGS,
    LOOKUP,
    Call,
    Say,
    Step,
    flushed,
    load_rules,
    named,
    nr,  # noqa: F401 - the fixture
    roots,
)
from langchain_core.messages import ToolMessage  # noqa: E402
from langchain_core.tools import InjectedToolCallId, tool  # noqa: E402
from langgraph.checkpoint.memory import InMemorySaver  # noqa: E402
from langgraph.graph import START, MessagesState, StateGraph  # noqa: E402
from langgraph.prebuilt import ToolNode, tools_condition  # noqa: E402
from langgraph.types import Command, interrupt  # noqa: E402
from test_langchain import FakeChat, response  # noqa: E402

import haltwatch  # noqa: E402
from haltwatch.adapters import _kit as kit  # noqa: E402
from haltwatch.adapters import langchain as adapter  # noqa: E402
from haltwatch.adapters.langchain import (  # noqa: E402
    HaltwatchCallbackHandler,
    haltwatch_atool_wrapper,
    haltwatch_tool_wrapper,
)
from sdk_fakes import FakeServer  # noqa: E402

ran: list[tuple[str, dict[str, Any]]] = []


@tool
def lookup_order(order_id: str) -> str:
    """Look up an order."""
    ran.append(("lookup_order", {"order_id": order_id}))
    return "shipped"


@tool
def send_email(to: str, subject: str = "", api_key: str = "") -> str:
    """Send an email."""
    ran.append(("send_email", {"to": to, "subject": subject, "api_key": api_key}))
    return f"sent to {to}"


@pytest.fixture(autouse=True)
def clear() -> None:
    ran.clear()


@tool
def ask_human(question: str) -> str:
    """Ask a person."""
    return str(interrupt(question))


@tool
def fail_order(order_id: str) -> str:
    """Always fails."""
    raise ValueError("no such order")


def graph(steps: list[Step], *, wrapped: bool, checkpointer: Any = None, model: Any = None) -> Any:
    model = model or FakeChat(messages=iter([response(s, i) for i, s in enumerate(steps)]))
    tools = [lookup_order, send_email, ask_human, fail_order]
    node = (
        ToolNode(
            tools,
            wrap_tool_call=haltwatch_tool_wrapper(),
            awrap_tool_call=haltwatch_atool_wrapper(),
        )
        if wrapped
        else ToolNode(tools)
    )
    g = StateGraph(MessagesState)
    g.add_node("agent", lambda state: {"messages": [model.invoke(state["messages"])]})
    g.add_node("tools", node)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", tools_condition)
    g.add_edge("tools", "agent")
    return g.compile(name="hand-built", checkpointer=checkpointer)


def invoke(steps: list[Step], *, wrapped: bool = False) -> Any:
    handler = HaltwatchCallbackHandler()
    return graph(steps, wrapped=wrapped).invoke(
        {"messages": [("user", "hi")]}, config={"callbacks": [handler]}
    )


def test_runs_model_and_tool_calls_are_reported(nr: FakeServer) -> None:
    invoke(LOOKUP)
    spans = flushed(nr)
    [root] = roots(spans)
    assert root["attributes"]["haltwatch.run.trigger"] == "langgraph"
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    assert all(m["attributes"]["gen_ai.usage.input_tokens"] == "1000" for m in models)
    [tool_span] = named(spans, "execute_tool lookup_order")
    assert tool_span["trace_id"] == root["trace_id"]
    assert tool_span["attributes"]["gen_ai.agent.name"] == "hand-built"


def test_a_budget_refusal_stops_the_graph(nr: FakeServer) -> None:
    nr.set(deny=BUDGET)
    with pytest.raises(haltwatch.BudgetExceeded):
        invoke(LOOKUP)
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"


def test_with_only_the_handler_a_denied_tool_stops_the_run(nr: FakeServer) -> None:
    load_rules(nr, DENY)
    with pytest.raises(haltwatch.ToolDenied, match="denies send_email"):
        invoke(EMAIL)
    assert ran == []
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"


def test_with_the_toolnode_wrapper_a_denied_tool_lets_the_run_carry_on(nr: FakeServer) -> None:
    load_rules(nr, DENY)
    output = invoke(EMAIL, wrapped=True)
    assert ran == []
    [message] = [m for m in output["messages"] if isinstance(m, ToolMessage)]
    assert message.content == "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    spans = flushed(nr)
    assert len(named(spans, "execute_tool send_email")) == 1  # gated once, not twice
    [root] = roots(spans)
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_the_wrapper_and_handler_ask_for_approval_once(nr: FakeServer) -> None:
    load_rules(nr, APPROVE)
    nr.set(approval_states=[nr.approval("approved")])
    invoke(EMAIL, wrapped=True)
    assert ran == [("send_email", EMAIL_ARGS)]
    assert len(nr.bodies("/v1/control/approvals")) == 1


def test_an_async_graph(nr: FakeServer) -> None:
    async def main() -> Any:
        return await graph(LOOKUP, wrapped=True).ainvoke(
            {"messages": [("user", "hi")]}, config={"callbacks": [HaltwatchCallbackHandler()]}
        )

    asyncio.run(main())
    spans = flushed(nr)
    assert len(roots(spans)) == 1 and len(named(spans, "execute_tool lookup_order")) == 1


def test_the_wrapper_alone_still_gates(nr: FakeServer) -> None:
    load_rules(nr, DENY)
    output = graph(EMAIL, wrapped=True).invoke({"messages": [("user", "hi")]})
    assert ran == []
    assert any(
        isinstance(m, ToolMessage) and "denies send_email" in str(m.content)
        for m in output["messages"]
    )


def test_an_interrupt_is_not_recorded_as_a_failure(nr: FakeServer) -> None:
    steps: list[Step] = [Call("ask_human", {"question": "ok?"}), Say("done")]
    app = graph(steps, wrapped=True, checkpointer=InMemorySaver())
    config: Any = {"configurable": {"thread_id": "T"}, "callbacks": [HaltwatchCallbackHandler()]}
    app.invoke({"messages": [("user", "hi")]}, config=config)
    app.invoke(Command(resume="yes"), config=config)
    spans = flushed(nr)
    # With callbacks alone a resume starts a new root chain, so a run of its own; neither fails.
    assert len(roots(spans)) == 2
    assert len(named(spans, "execute_tool ask_human")) == 2
    assert all("error.type" not in s["attributes"] for s in spans)


def test_an_internal_error_in_a_callback_is_counted(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug in the kit")

    monkeypatch.setattr(kit, "before_model", broken)
    before = haltwatch.stats()["internal_errors"]
    output = invoke(LOOKUP)
    assert output["messages"][-1].content == "Order A1 has shipped."
    assert ran == [("lookup_order", {"order_id": "A1"})]
    assert haltwatch.stats()["internal_errors"] == before + 2  # one per model call


def test_nested_chains_and_subgraphs_share_the_roots_run(nr: FakeServer) -> None:
    outer = StateGraph(MessagesState)
    outer.add_node("inner", graph(LOOKUP, wrapped=True))
    outer.add_edge(START, "inner")
    outer.compile(name="outer").invoke(
        {"messages": [("user", "hi")]}, config={"callbacks": [HaltwatchCallbackHandler()]}
    )
    spans = flushed(nr)
    [root] = roots(spans)
    assert len(nr.bodies("/v1/runs")) == 1
    assert {s["trace_id"] for s in spans} == {root["trace_id"]}
    calls = named(spans, "chat gpt-4o") + named(spans, "execute_tool lookup_order")
    assert len(calls) == 3
    assert all(c["parent_span_id"] == root["span_id"] for c in calls)


def test_concurrent_graphs_on_one_handler_keep_their_runs_apart(nr: FakeServer) -> None:
    barrier = threading.Barrier(2, timeout=5)

    class MeetingChat(FakeChat):
        def _generate(self, *args: Any, **kwargs: Any) -> Any:
            barrier.wait()  # both runs are open before either model call finishes
            return super()._generate(*args, **kwargs)

    model = MeetingChat(messages=itertools.cycle([response(Say("hi"), 0)]))
    app = graph([], wrapped=True, model=model)
    handler = HaltwatchCallbackHandler()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(app.invoke, {"messages": [("user", "hi")]}, {"callbacks": [handler]})
            for _ in range(2)
        ]
        for future in futures:
            future.result(timeout=10)
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2 and {m["trace_id"] for m in models} == set(traces)
    for span in models:
        assert span["parent_span_id"] == root_of[span["trace_id"]]


def test_the_async_wrapper_denies_and_carries_on(nr: FakeServer) -> None:
    load_rules(nr, DENY)

    async def main() -> Any:
        return await graph(EMAIL, wrapped=True).ainvoke(
            {"messages": [("user", "hi")]}, config={"callbacks": [HaltwatchCallbackHandler()]}
        )

    output = asyncio.run(main())
    assert ran == []
    [message] = [m for m in output["messages"] if isinstance(m, ToolMessage)]
    assert message.content == "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    assert output["messages"][-1].content == "Done."
    spans = flushed(nr)
    [root] = roots(spans)
    assert "haltwatch.run.outcome" not in root["attributes"]
    assert len(named(spans, "execute_tool send_email")) == 1


def test_tool_and_model_errors_finish_their_spans(nr: FakeServer) -> None:
    with pytest.raises(ValueError, match="no such order"):
        invoke([Call("fail_order", {"order_id": "A1"}), Say("never")])

    class DownChat(FakeChat):
        def _generate(self, *args: Any, **kwargs: Any) -> Any:
            raise ConnectionError("model is down")

    with pytest.raises(ConnectionError):
        graph([], wrapped=False, model=DownChat(messages=iter([]))).invoke(
            {"messages": [("user", "hi")]}, config={"callbacks": [HaltwatchCallbackHandler()]}
        )
    spans = flushed(nr)
    [tool_span] = named(spans, "execute_tool fail_order")
    assert tool_span["attributes"]["error.type"] == "ValueError"
    failed = [m for m in named(spans, "chat gpt-4o") if "error.type" in m["attributes"]]
    assert [m["attributes"]["error.type"] for m in failed] == ["ConnectionError"]


def test_graph_context_counts_real_errors(nr: FakeServer, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> Any:
        raise RuntimeError("bug reading the config")

    monkeypatch.setattr(adapter, "get_config", broken)
    before = haltwatch.stats()["internal_errors"]
    graph(LOOKUP, wrapped=True).invoke({"messages": [("user", "hi")]})
    assert ran == [("lookup_order", {"order_id": "A1"})]
    assert haltwatch.stats()["internal_errors"] == before + 1


def test_outside_a_graph_the_wrapper_counts_nothing(nr: FakeServer) -> None:
    before = haltwatch.stats()["internal_errors"]
    assert all(part is None for part in adapter._graph_context())
    assert haltwatch.stats()["internal_errors"] == before


def test_a_toolnode_handoff_is_recorded_and_the_handlers_run_carries_on(nr: FakeServer) -> None:
    @tool
    def transfer_to_billing(tool_call_id: Annotated[str, InjectedToolCallId]) -> Command[Any]:
        """Hand the customer to billing."""
        done = ToolMessage("Transferred to billing", tool_call_id=tool_call_id)
        return Command(graph=Command.PARENT, goto="billing", update={"messages": [done]})

    model = FakeChat(messages=iter([response(Call("transfer_to_billing", {}), 0)]))
    support = StateGraph(MessagesState)
    support.add_node("agent", lambda state: {"messages": [model.invoke(state["messages"])]})
    support.add_node(
        "tools", ToolNode([transfer_to_billing], wrap_tool_call=haltwatch_tool_wrapper())
    )
    support.add_edge(START, "agent")
    support.add_conditional_edges("agent", tools_condition)
    parent = StateGraph(MessagesState)
    parent.add_node("support", support.compile(), destinations=("billing",))
    billing_model = FakeChat(messages=iter([response(Say("Billing here."), 1)]))
    parent.add_node(
        "billing", lambda state: {"messages": [billing_model.invoke(state["messages"])]}
    )
    parent.add_edge(START, "support")
    output = parent.compile().invoke(
        {"messages": [("user", "refund please")]},
        config={"callbacks": [HaltwatchCallbackHandler()]},
    )
    assert output["messages"][-1].content == "Billing here."
    spans = flushed(nr)
    # The outer graph carries on into billing under the same root: one run, closed at its end.
    [root] = roots(spans)
    assert len(nr.bodies("/v1/runs")) == 1
    assert root["attributes"]["haltwatch.handoff.to"] == "billing"
    assert "error.type" not in root["attributes"]
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2  # support's, then billing's after the handoff
    assert all(m["trace_id"] == root["trace_id"] for m in models)
    assert all(m["parent_span_id"] == root["span_id"] for m in models)


def test_the_handler_closes_a_root_left_idle(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr(adapter, "_now", lambda: now[0])
    handler = HaltwatchCallbackHandler()
    first, child = uuid.uuid4(), uuid.uuid4()
    handler.on_chain_start({}, {}, run_id=first)
    handler.on_chain_start({}, {}, run_id=child, parent_run_id=first)
    now[0] += adapter.IDLE_LIMIT_S + 1
    handler.on_chain_start({}, {}, run_id=uuid.uuid4())  # its end never came: evicted
    assert handler.run_for(child) is None and first not in handler._roots
    spans = flushed(nr)
    [evicted] = roots(spans)
    assert evicted["trace_id"] == nr.bodies("/v1/runs")[0]["trace_id"]
    assert evicted["attributes"]["error.type"] == "RunEvicted"
