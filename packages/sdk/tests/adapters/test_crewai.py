"""The CrewAI adapter through a local fake LLM that answers in ReAct text and reports gpt-4o
usage."""

import os

import pytest

# CrewAI reads these when it is imported: no telemetry or tracing leaves the test process.
TELEMETRY = {
    "CREWAI_DISABLE_TELEMETRY": "true",
    "OTEL_SDK_DISABLED": "true",
    "CREWAI_TRACING_ENABLED": "false",
}
os.environ.update(TELEMETRY)

pytest.importorskip("crewai")

import itertools  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import threading  # noqa: E402
from collections.abc import Callable, Iterator, Mapping, Sequence  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402
from typing import Any  # noqa: E402

from contract import *  # noqa: E402, F403
from contract import (  # noqa: E402
    BUDGET,
    DENY,
    DENY_TEXT,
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
from crewai import Agent, Crew, Task  # noqa: E402
from crewai.events import (  # noqa: E402
    CrewKickoffCompletedEvent,
    CrewKickoffStartedEvent,
    crewai_event_bus,
)
from crewai.hooks import (  # noqa: E402
    HookAborted,
    get_after_llm_call_hooks,
    get_after_tool_call_hooks,
    get_before_llm_call_hooks,
    get_before_tool_call_hooks,
    register_after_llm_call_hook,
    register_after_tool_call_hook,
    register_before_llm_call_hook,
    register_before_tool_call_hook,
    unregister_after_llm_call_hook,
    unregister_after_tool_call_hook,
    unregister_before_llm_call_hook,
    unregister_before_tool_call_hook,
)
from crewai.llms.base_llm import BaseLLM  # noqa: E402
from crewai.tools import tool  # noqa: E402

import haltwatch  # noqa: E402
from haltwatch import api  # noqa: E402
from haltwatch.adapters import crewai as adapter  # noqa: E402
from sdk_fakes import FakeServer  # noqa: E402

# CrewAI 1.15 reads its own deprecated pydantic fields (`function_calling_llm`, and
# `allow_code_execution`, whose message is just "deprecated") while building every Agent.
pytestmark = [
    pytest.mark.filterwarnings("ignore:function_calling_llm is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:deprecated$:DeprecationWarning"),
]


class FakeCrewLLM(BaseLLM):
    """A fully local model: each call takes the next scripted step and answers in the ReAct
    text form CrewAI parses when the model has no native function calling."""

    model: str = "gpt-4o"
    steps: Any = None  # an iterator of Step
    driver: Any = None  # counts model calls and records their messages
    barrier: Any = None  # a threading.Barrier the calls wait on

    def call(
        self,
        messages: Any,
        tools: Any = None,
        callbacks: Any = None,
        available_functions: Any = None,
        from_task: Any = None,
        from_agent: Any = None,
        response_model: Any = None,
    ) -> str:
        if self.driver is not None:
            self.driver.count(messages)
        if self.barrier is not None:
            self.barrier.wait(timeout=5)  # both runs are open before either call finishes
        self._track_token_usage_internal(
            {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100}
        )
        step = next(self.steps, Say("(out of steps)"))
        if isinstance(step, Call):
            if self.driver is not None and self.driver.on_call is not None:
                self.driver.on_call()
            return f"Thought: I need {step.name}\nAction: {step.name}\nAction Input: " + (
                json.dumps(step.args)
            )
        return f"Thought: done\nFinal Answer: {step.text}"

    def supports_function_calling(self) -> bool:
        return False


def observations(messages: Any) -> list[str]:
    """The tool results the model was shown, in order."""
    found = []
    for message in messages if isinstance(messages, list) else []:
        content = str(message.get("content") or "")
        if message.get("role") == "assistant" and "\nObservation: " in content:
            found.append(content.split("\nObservation: ", 1)[1].strip())
    return found


class CrewDriver:
    framework = "crewai"

    def __init__(self) -> None:
        self.model_calls = 0
        self.ran: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[list[dict[str, Any]]] = []  # each model call's messages
        self.on_call: Callable[[], None] | None = None  # runs when the model asks for a tool
        self.lock = threading.Lock()

    def count(self, messages: Any) -> None:
        with self.lock:
            self.model_calls += 1
            self.calls.append([dict(m) for m in messages] if isinstance(messages, list) else [])

    def tools(self) -> list[Any]:
        ran = self.ran

        @tool("lookup_order")
        def lookup_order(order_id: str) -> str:
            """Look up an order."""
            ran.append(("lookup_order", {"order_id": order_id}))
            return "shipped"

        @tool("send_email")
        def send_email(to: str, subject: str = "", api_key: str = "") -> str:
            """Send an email."""
            ran.append(("send_email", {"to": to, "subject": subject, "api_key": api_key}))
            return f"sent to {to}"

        @tool("fail_order")
        def fail_order(order_id: str) -> str:
            """Fail an order."""
            ran.append(("fail_order", {"order_id": order_id}))
            raise ValueError("no such order")

        return [lookup_order, send_email, fail_order]

    def crew(
        self,
        steps: Sequence[Step] | Iterator[Step],
        agent: str = "support",
        barrier: threading.Barrier | None = None,
        counted: bool = True,
        llm_class: type[FakeCrewLLM] | None = None,
    ) -> Crew:
        llm = (llm_class or FakeCrewLLM)(
            model="gpt-4o", steps=iter(steps), driver=self if counted else None, barrier=barrier
        )
        member = Agent(
            role=agent,
            goal="Answer the customer",
            backstory="You help customers with their orders.",
            llm=llm,
            tools=self.tools(),
            allow_delegation=False,
            max_iter=10,
        )
        task = Task(description="Help the customer.", expected_output="An answer.", agent=member)
        return Crew(agents=[member], tasks=[task])

    def result(self, output: Any, error: BaseException | None) -> Result:
        crewai_event_bus.flush()
        with self.lock:
            last = self.calls[-1] if self.calls else []
        if error is not None:
            return Result(error=error, tool_results=observations(last))
        return Result(answer=str(output.raw), tool_results=observations(last))

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        adapter.install(summaries=summaries)
        crew = self.crew(steps, agent)
        try:
            output = crew.kickoff()
        except Exception as exc:
            return self.result(None, exc)
        return self.result(output, None)

    async def arun(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result:
        adapter.install(summaries=summaries)
        crew = self.crew(steps, agent)
        try:
            output = await crew.kickoff_async()
        except Exception as exc:
            return self.result(None, exc)
        return self.result(output, None)

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]:
        results: list[Result | None] = [None] * len(step_lists)
        crews = [self.crew(steps) for steps in step_lists]

        def one(index: int) -> None:
            try:
                results[index] = Result(answer=str(crews[index].kickoff().raw))
            except Exception as exc:
                results[index] = Result(error=exc)

        threads = [threading.Thread(target=one, args=(i,)) for i in range(len(crews))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        crewai_event_bus.flush()
        return [r if r is not None else Result(error=TimeoutError()) for r in results]

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(adapter, "HOOKS", (*adapter.HOOKS, "missing_hook"))
        adapter.uninstall()
        adapter.install()


@pytest.fixture(autouse=True)
def installed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in TELEMETRY.items():
        monkeypatch.setenv(name, value)
    adapter.install()
    yield
    crewai_event_bus.flush()
    adapter.uninstall()


@pytest.fixture
def driver() -> CrewDriver:
    return CrewDriver()


def ours() -> dict[str, int]:
    """How many of each of our hooks and handlers are registered."""
    handlers = crewai_event_bus._sync_handlers
    return {
        "before_llm": get_before_llm_call_hooks().count(adapter._before_llm),
        "after_llm": get_after_llm_call_hooks().count(adapter._after_llm),
        "before_tool": get_before_tool_call_hooks().count(adapter._before_tool),
        "after_tool": get_after_tool_call_hooks().count(adapter._after_tool),
        "started": int(adapter._on_started in handlers.get(CrewKickoffStartedEvent, ())),
        "completed": int(adapter._on_completed in handlers.get(CrewKickoffCompletedEvent, ())),
    }


def test_a_stop_leaves_kickoff_as_hook_aborted(driver: CrewDriver, nr: FakeServer) -> None:
    nr.set(deny=BUDGET)
    result = driver.run(LOOKUP)
    error = result.error
    assert isinstance(error, HookAborted)
    stop = haltwatch.stopped_by(error)
    assert isinstance(stop, haltwatch.BudgetExceeded)
    assert error.__cause__ is stop
    assert driver.model_calls == 0


def test_the_denial_text_reaches_the_model(driver: CrewDriver, nr: FakeServer) -> None:
    load_rules(nr, DENY)
    result = driver.run(EMAIL)
    assert result.error is None and result.answer == "Done."
    assert len(driver.calls) == 2
    second = " ".join(str(m.get("content")) for m in driver.calls[1])
    assert DENY_TEXT in second
    assert "Tool execution blocked by hook" not in second


def test_a_stop_at_a_tool_lands_at_the_next_model_call(driver: CrewDriver, nr: FakeServer) -> None:
    def kill() -> None:
        nr.set(status="killed")
        api._controller.poll_once()  # type: ignore[union-attr]

    driver.on_call = kill
    result = driver.run(LOOKUP)
    assert driver.ran == []  # the tool never ran
    assert driver.model_calls == 1  # the next model call was never made
    assert isinstance(result.error, HookAborted)
    assert isinstance(haltwatch.stopped_by(result.error), haltwatch.AgentKilled)
    spans = flushed(nr)
    [root] = roots(spans)
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"


def test_install_twice_is_a_no_op(driver: CrewDriver, nr: FakeServer) -> None:
    summary = lambda **_: "x"  # noqa: E731
    adapter.install()
    adapter.install(summaries={"send_email": summary})
    assert set(ours().values()) == {1}
    assert adapter._summaries == {"send_email": summary}
    assert driver.run(LOOKUP).error is None  # the run replaces the summaries with none
    assert adapter._summaries == {}
    spans = flushed(nr)
    assert len(roots(spans)) == 1
    assert len(named(spans, "chat gpt-4o")) == 2
    assert len(named(spans, "execute_tool lookup_order")) == 1


def test_uninstall_keeps_other_hooks(nr: FakeServer) -> None:
    def other(context: Any) -> None:
        return None

    def other_handler(source: Any, event: Any) -> None:
        return None

    registered = [
        (register_before_llm_call_hook, unregister_before_llm_call_hook, get_before_llm_call_hooks),
        (register_after_llm_call_hook, unregister_after_llm_call_hook, get_after_llm_call_hooks),
        (
            register_before_tool_call_hook,
            unregister_before_tool_call_hook,
            get_before_tool_call_hooks,
        ),
        (register_after_tool_call_hook, unregister_after_tool_call_hook, get_after_tool_call_hooks),
    ]
    for register, _, _ in registered:
        register(other)
    crewai_event_bus.register_handler(CrewKickoffStartedEvent, other_handler)
    try:
        adapter.uninstall()
        assert set(ours().values()) == {0}
        for _, _, get in registered:
            assert other in get()
        assert other_handler in crewai_event_bus._sync_handlers[CrewKickoffStartedEvent]
        adapter.uninstall()  # twice: still only ours
        for _, _, get in registered:
            assert other in get()
    finally:
        for _, unregister, _ in registered:
            unregister(other)
        crewai_event_bus.off(CrewKickoffStartedEvent, other_handler)


def test_kickoff_for_each_gives_one_run_per_input(driver: CrewDriver, nr: FakeServer) -> None:
    crew = driver.crew(itertools.repeat(Say("hi")))
    outputs = crew.kickoff_for_each(inputs=[{"n": "1"}, {"n": "2"}])
    crewai_event_bus.flush()
    assert len(outputs) == 2
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    models = named(spans, "chat gpt-4o")
    assert sorted(m["trace_id"] for m in models) == sorted(traces)
    for model in models:
        assert model["parent_span_id"] == root_of[model["trace_id"]]
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"


def test_two_crews_at_once_keep_their_runs_apart(driver: CrewDriver, nr: FakeServer) -> None:
    barrier = threading.Barrier(2)
    crews = [driver.crew(iter([Say("hi")]), barrier=barrier) for _ in range(2)]
    assert crews[0].agents[0].llm is not crews[1].agents[0].llm
    errors: list[BaseException] = []

    def kick(crew: Crew) -> None:
        try:
            crew.kickoff()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=kick, args=(c,)) for c in crews]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    crewai_event_bus.flush()
    assert errors == []
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    assert {m["trace_id"] for m in models} == set(traces)
    for model in models:
        assert model["parent_span_id"] == root_of[model["trace_id"]]
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
        assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"


def test_usage_is_the_difference_in_the_llms_totals(driver: CrewDriver, nr: FakeServer) -> None:
    crew = driver.crew(LOOKUP)
    llm = crew.agents[0].llm
    llm._token_usage["prompt_tokens"] = 5000  # an LLM that already served other calls
    llm._token_usage["cached_prompt_tokens"] = 70
    assert crew.kickoff().raw == "Order A1 has shipped."
    crewai_event_bus.flush()
    models = named(flushed(nr), "chat gpt-4o")
    assert len(models) == 2
    for model in models:
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
        assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"
        assert model["attributes"]["gen_ai.usage.cache_read.input_tokens"] == "0"


def test_a_failed_model_call_is_finished_at_the_retry(driver: CrewDriver, nr: FakeServer) -> None:
    class FlakyLLM(FakeCrewLLM):
        failed: bool = False

        def call(self, messages: Any, *args: Any, **kwargs: Any) -> str:
            if not self.failed:
                self.failed = True
                raise ConnectionError("model down")
            return super().call(messages, *args, **kwargs)

    crew = driver.crew(LOOKUP, llm_class=FlakyLLM)
    assert crew.kickoff().raw == "Order A1 has shipped."  # CrewAI retried the failed call
    crewai_event_bus.flush()
    spans = flushed(nr)
    models = named(spans, "chat gpt-4o")
    assert len(models) == 3
    failed = [m for m in models if m["attributes"].get("error.type") == "ModelCallFailed"]
    assert len(failed) == 1
    assert "gen_ai.usage.input_tokens" not in failed[0]["attributes"]
    assert len(roots(spans)) == 1
    assert adapter._crews == {}


def test_a_stop_outside_a_crew_does_not_stick(driver: CrewDriver, nr: FakeServer) -> None:
    llm = FakeCrewLLM(model="gpt-4o", steps=itertools.repeat(Say("hi")), driver=driver)
    member = Agent(
        role="support",
        goal="Answer the customer",
        backstory="You help customers with their orders.",
        llm=llm,
        allow_delegation=False,
    )
    nr.set(deny=BUDGET)
    with pytest.raises(HookAborted) as refused:
        member.kickoff("Where is order A1?")
    assert isinstance(haltwatch.stopped_by(refused.value), haltwatch.BudgetExceeded)
    assert driver.model_calls == 0
    nr.set(deny=None)  # the budget was raised
    assert str(member.kickoff("Where is order A1?").raw) == "hi"
    assert driver.model_calls == 1


def test_overlapping_agents_in_one_crew_keep_their_model_calls_apart(
    driver: CrewDriver, nr: FakeServer
) -> None:
    barrier = threading.Barrier(2)

    def member(role: str, overlap: bool) -> Agent:
        llm = FakeCrewLLM(
            model="gpt-4o",
            steps=iter([Say(f"{role} done")]),
            barrier=barrier if overlap else None,
        )
        return Agent(
            role=role,
            goal="Answer the customer",
            backstory="You help customers with their orders.",
            llm=llm,
            allow_delegation=False,
        )

    first, second, last = member("orders", True), member("billing", True), member("lead", False)
    tasks = [
        Task(
            description="Orders.", expected_output="An answer.", agent=first, async_execution=True
        ),
        Task(
            description="Billing.", expected_output="An answer.", agent=second, async_execution=True
        ),
        Task(description="Sum up.", expected_output="An answer.", agent=last),
    ]
    crew = Crew(agents=[first, second, last], tasks=tasks)
    assert str(crew.kickoff().raw) == "lead done"  # the barrier passed: the calls overlapped
    crewai_event_bus.flush()
    spans = flushed(nr)
    [root] = roots(spans)
    models = named(spans, "chat gpt-4o")
    assert sorted(m["attributes"]["gen_ai.agent.name"] for m in models) == [
        "billing",
        "lead",
        "orders",
    ]
    for model in models:
        assert model["parent_span_id"] == root["span_id"]
        assert "error.type" not in model["attributes"]
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
        assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"


def test_the_run_map_is_empty_after_kickoffs(driver: CrewDriver, nr: FakeServer) -> None:
    assert driver.run(LOOKUP).error is None
    nr.set(deny=BUDGET)
    assert driver.run(LOOKUP).error is not None
    assert adapter._crews == {}


# --- runs whose end never comes ------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(adapter, "_now", lambda: now[0])
    return now


def abandon(driver: CrewDriver) -> Crew:
    """A kickoff that started and never ended: its completed event never arrives."""
    crew = driver.crew([Say("hi")], counted=False)
    crewai_event_bus.emit(crew, CrewKickoffStartedEvent(crew_name=crew.name, inputs=None))
    crewai_event_bus.flush()
    return crew


def test_an_abandoned_run_is_evicted_and_closed(
    driver: CrewDriver, nr: FakeServer, clock: list[float]
) -> None:
    abandoned = abandon(driver)
    assert list(adapter._crews) == [str(abandoned.id)]
    clock[0] += adapter.IDLE_LIMIT_S + 1
    result = driver.run(LOOKUP)
    assert result.error is None and result.answer == "Order A1 has shipped."
    spans = flushed(nr)
    first = nr.bodies("/v1/runs")[0]["trace_id"]
    [evicted] = [r for r in roots(spans) if r["trace_id"] == first]
    assert evicted["attributes"]["error.type"] == "RunEvicted"
    [later] = [r for r in roots(spans) if r["trace_id"] != first]
    assert "error.type" not in later["attributes"]
    assert adapter._crews == {}


def test_an_active_run_is_not_evicted(
    driver: CrewDriver, nr: FakeServer, clock: list[float]
) -> None:
    abandoned = abandon(driver)
    clock[0] += adapter.IDLE_LIMIT_S - 1
    with adapter._lock:
        adapter._seen(str(abandoned.id))  # activity, as a hook would mark it
    clock[0] += 2
    assert driver.run(LOOKUP).error is None
    assert list(adapter._crews) == [str(abandoned.id)]
    spans = flushed(nr)
    assert not [r for r in roots(spans) if "error.type" in r["attributes"]]


def test_runs_past_the_open_cap_are_closed_not_dropped(
    driver: CrewDriver, nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter, "MAX_OPEN_RUNS", 2)
    crews = [abandon(driver) for _ in range(3)]
    assert list(adapter._crews) == [str(c.id) for c in crews[1:]]
    spans = flushed(nr)
    oldest = nr.bodies("/v1/runs")[0]["trace_id"]
    [evicted] = roots(spans)
    assert evicted["trace_id"] == oldest
    assert evicted["attributes"]["error.type"] == "RunEvicted"


# --- one crew kicked off again before its last completed event is handled (final review F3) --


def test_a_late_completed_event_does_not_close_the_next_kickoff(
    driver: CrewDriver, nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    second_call = threading.Event()  # kickoff 2's model call is in flight
    first_closed = threading.Event()  # the late completed event of kickoff 1 was handled
    real = adapter._on_completed
    handled = itertools.count()

    def late_completed(source: Any, event: Any) -> None:
        if next(handled) == 0:  # kickoff 1's: handled only once kickoff 2 is mid-call
            second_call.wait(timeout=5)
            real(source, event)
            first_closed.set()
        else:
            real(source, event)

    class WaitingLLM(FakeCrewLLM):
        def call(self, messages: Any, *args: Any, **kwargs: Any) -> str:
            if driver.model_calls == 1:  # kickoff 2's first call
                second_call.set()
                first_closed.wait(timeout=5)
            return super().call(messages, *args, **kwargs)

    adapter.uninstall()
    monkeypatch.setattr(adapter, "_on_completed", late_completed)
    adapter.install()
    crew = driver.crew([Say("one"), Say("two")], llm_class=WaitingLLM)
    assert str(crew.kickoff().raw) == "one"
    assert str(crew.kickoff().raw) == "two"
    crewai_event_bus.flush()
    assert second_call.is_set() and first_closed.is_set()
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    root_of = {r["trace_id"]: r["span_id"] for r in roots(spans)}
    assert set(root_of) == set(traces)
    assert not [r for r in roots(spans) if "error.type" in r["attributes"]]
    models = named(spans, "chat gpt-4o")
    assert sorted(m["trace_id"] for m in models) == sorted(traces)
    for model in models:
        assert model["parent_span_id"] == root_of[model["trace_id"]]
        assert "error.type" not in model["attributes"]
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
        assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"
    assert adapter._crews == {}


# --- late kickoff events ordered by their timestamps -------------------------


class _Source:
    def __init__(self, kickoff: str) -> None:
        self.id = "crew-1"
        self._kickoff_event_id = kickoff


T0 = datetime(2026, 10, 17, 12, 0, tzinfo=UTC)


class _Event:
    """A stub kickoff event: CrewAI stamps each event when it is created (just before it is
    emitted); `emission_sequence` restarts at every top-level kickoff and in every thread."""

    def __init__(
        self, at: float | None, started: str | None = None, error: str = "", seq: int = 1
    ) -> None:
        self.timestamp = T0 + timedelta(seconds=at) if at is not None else None
        self.emission_sequence = seq
        self.started_event_id = started
        self.error = error


def _late_failure_flow(
    stamps: tuple[float | None, float | None, float | None], failed_seq: int = 200
) -> None:
    """Kickoff 1 starts, kickoff 2 starts, then kickoff 1's failed event arrives late with a
    task's started_event_id (CrewAI's innermost open scope after a failure)."""
    first, second, failed = stamps
    adapter._on_started(_Source("kick-1"), _Event(first))
    adapter._on_started(_Source("kick-2"), _Event(second))  # its counter restarted at 1
    adapter._on_failed(_Source("kick-2"), _Event(failed, "task-scope-id", "boom", failed_seq))


def test_a_late_failure_with_a_task_scope_id_leaves_the_next_kickoff_open(
    nr: FakeServer,
) -> None:
    _late_failure_flow((10, 20, 15))  # the failure was created before kickoff 2 started
    assert "crew-1" in adapter._crews  # kickoff 2's run is still open
    adapter._on_completed(_Source("kick-2"), _Event(30, "kick-2"))
    assert adapter._crews == {}
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(set(traces)) == 2
    assert not [r for r in roots(spans) if "error.type" in r["attributes"]]


def test_real_crewai_events_carry_an_aware_timestamp() -> None:
    from crewai.events.base_events import BaseEvent

    event = BaseEvent(type="probe")
    assert isinstance(event.timestamp, datetime) and event.timestamp.tzinfo is not None


def test_events_without_a_timestamp_keep_todays_behaviour(nr: FakeServer) -> None:
    before = haltwatch.stats()["internal_errors"]
    _late_failure_flow((None, None, None))
    assert adapter._crews == {}  # today: an unknown id ends the crew's open run
    [failed] = [r for r in roots(flushed(nr)) if "error.type" in r["attributes"]]
    assert failed["trace_id"] == nr.bodies("/v1/runs")[1]["trace_id"]
    adapter._on_started(_Source("kick-3"), _Event(None))
    adapter._on_completed(_Source("kick-3"), _Event(None, "kick-1"))  # a retired kickoff's
    assert "crew-1" in adapter._crews  # ignored
    adapter._on_completed(_Source("kick-3"), _Event(None, "kick-3"))
    assert adapter._crews == {}
    assert haltwatch.stats()["internal_errors"] == before


# --- install() with part of the hook API missing (final review F5) ------------------------


def test_install_without_an_unregister_function_is_degraded_not_a_crash(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter.uninstall()
    monkeypatch.delattr(adapter.crewai_hooks, "unregister_before_llm_call_hook")
    with caplog.at_level(logging.ERROR, logger="haltwatch"):
        adapter.install()
    assert "unregister_before_llm_call_hook" in caplog.text
    assert adapter._installed == []
    assert get_before_llm_call_hooks().count(adapter._before_llm) == 0
    assert get_before_llm_call_hooks().count(adapter._refuse_degraded) == 0
