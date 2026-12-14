"""The adapter contract. Every adapter must pass these tests through the
real framework package and its fake model. A test module defines a `driver` fixture and
imports this suite with `from contract import *`.

A driver runs one agent invocation per call: each step is one fake model response, `Call`
asks for a tool and `Say` ends the run. Every fake response reports model gpt-4o, provider
openai, 1,000 input and 100 output tokens."""

import asyncio
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import pytest

import haltwatch
from haltwatch import api
from haltwatch.adapters._kit import DEGRADED
from haltwatch.approval import RULES_UNKNOWN
from haltwatch.exporter import set_framework
from haltwatch.fingerprint import fingerprint
from haltwatch.gate import SAFE_DENY, Gate
from sdk_fakes import FakeServer

__all__ = [
    "APPROVE",
    "BUDGET",
    "Call",
    "DENY",
    "Driver",
    "EMAIL",
    "LOOKUP",
    "Result",
    "Say",
    "flushed",
    "load_rules",
    "named",
    "nr",
    "roots",
    "test_01_a_run_reports_model_and_tool_calls",
    "test_02_an_outer_run_is_joined",
    "test_03_a_budget_refusal_stops_before_the_model",
    "test_04_a_kill_stops_the_run",
    "test_05_a_pause_holds_until_resume",
    "test_06_a_deny_rule_tells_the_model_and_the_run_carries_on",
    "test_07_an_approved_tool_runs_and_uses_the_summary",
    "test_08_a_denied_approval_tells_the_model",
    "test_09_an_expired_approval_tells_the_model",
    "test_10_the_default_preview_masks_secrets_and_false_sends_none",
    "test_11_the_same_arguments_give_the_same_fingerprint",
    "test_12_rules_not_loaded_on_a_fail_closed_agent_stop_the_run",
    "test_13_an_internal_error_never_crashes_the_agent",
    "test_14_the_sub_agent_name_is_on_spans",
    "test_15_the_async_entry_point",
    "test_16_concurrent_invocations_get_separate_runs",
    "test_17_without_an_api_key_everything_runs",
    "test_18_a_degraded_adapter_passes_through_or_refuses",
    "test_19_a_tools_own_error_is_not_a_stop",
    "test_20_budget_cap_form",
    "test_21_a_broken_gate_denies_when_fail_closed",
]


@dataclass(frozen=True)
class Call:
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Say:
    text: str


Step = Call | Say


@dataclass
class Result:
    answer: str | None = None
    error: BaseException | None = None
    tool_results: list[str] = field(default_factory=list)


class Driver(Protocol):
    framework: str
    model_calls: int
    # Optional, read as getattr(driver, "blocks_model_calls", True). False means the framework
    # can only refuse at a turn boundary, so a model call already in flight may still be made.
    blocks_model_calls: bool
    ran: list[tuple[str, dict[str, Any]]]

    def run(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result: ...

    async def arun(
        self,
        steps: Sequence[Step],
        *,
        summaries: Mapping[str, Any] | None = None,
        agent: str = "support",
    ) -> Result: ...

    def run_concurrently(self, step_lists: Sequence[Sequence[Step]]) -> list[Result]: ...

    def break_hooks(self, monkeypatch: pytest.MonkeyPatch) -> None: ...

    # Optional; only drivers with blocks_model_calls False implement it. Runs the steps with
    # the framework's own budget cap reached, and returns the stopped result.
    def run_with_cap(self, steps: Sequence[Step]) -> Result: ...


LOOKUP: list[Step] = [Call("lookup_order", {"order_id": "A1"}), Say("Order A1 has shipped.")]
EMAIL_ARGS = {"to": "a@b.c", "subject": "Invoice overdue", "api_key": "sk-live-1"}
EMAIL: list[Step] = [Call("send_email", EMAIL_ARGS), Say("Done.")]
DENY = {"pattern": "send_email", "action": "deny", "timeout_s": 600}
APPROVE = {"pattern": "send_email", "action": "approve", "timeout_s": 600}
BUDGET = {
    "reason": "budget_exceeded",
    "budget": {"period": "run", "limit": "1.00", "spent": "1.20", "currency": "INR"},
}
DENY_TEXT = "Blocked by Haltwatch: the rule 'send_email' denies send_email"


def blocks_model_calls(driver: Driver) -> bool:
    return bool(getattr(driver, "blocks_model_calls", True))


def at_most_in_flight(driver: Driver, count: int) -> bool:
    """Blocking frameworks refuse before the model call (exactly `count`); the others refuse
    at the next turn boundary, so the turn already in flight may be counted (`count + 1`)."""
    if blocks_model_calls(driver):
        return driver.model_calls == count
    return driver.model_calls <= count + 1


@pytest.fixture
def nr() -> Iterator[FakeServer]:
    fake = FakeServer()
    haltwatch.init("support-bot", api_key="hwk_test", transport=fake, pause_timeout=1.0)
    api._gate = Gate(  # fast approval polls for tests
        api._controller,  # type: ignore[arg-type]
        pause_timeout=1.0,
        approval_poll=0.01,
        approval_grace=0.1,
    )
    yield fake
    haltwatch.shutdown(timeout=1.0)
    set_framework("python", None)


def load_rules(fake: FakeServer, *rules: dict[str, Any]) -> None:
    fake.set(rules_version=fake.rules_version + 1, rules=list(rules))
    controller = api._controller
    assert controller is not None
    controller.poll_once()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        loaded = controller.rules
        if loaded is not None and loaded.version == fake.rules_version:
            return
        time.sleep(0.01)
    raise AssertionError("rules never loaded")


def flushed(fake: FakeServer) -> list[dict[str, Any]]:
    haltwatch.flush(timeout=2.0)
    return fake.spans()


def roots(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        s for s in spans if s["parent_span_id"] is None and s["name"].startswith("invoke_agent")
    ]


def named(spans: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [s for s in spans if s["name"] == name]


def test_01_a_run_reports_model_and_tool_calls(driver: Driver, nr: FakeServer) -> None:
    result = driver.run(LOOKUP)
    assert result.error is None and result.answer == "Order A1 has shipped."
    assert result.tool_results == ["shipped"]
    assert driver.ran == [("lookup_order", {"order_id": "A1"})]
    assert driver.model_calls == 2
    spans = flushed(nr)
    [root] = roots(spans)
    assert root["attributes"]["haltwatch.run.trigger"] == driver.framework
    models = named(spans, "chat gpt-4o")
    assert len(models) == 2
    for model in models:
        assert model["parent_span_id"] == root["span_id"]
        assert model["attributes"]["gen_ai.usage.input_tokens"] == "1000"
        assert model["attributes"]["gen_ai.usage.output_tokens"] == "100"
        assert model["attributes"]["gen_ai.provider.name"] == "openai"
        assert str(model["attributes"]["haltwatch.lease.id"]).startswith("lease-")
    [tool] = named(spans, "execute_tool lookup_order")
    assert tool["attributes"]["haltwatch.tool.input_fp"] == fingerprint({"order_id": "A1"})
    assert {s["trace_id"] for s in spans} == {root["trace_id"]}
    [start] = nr.bodies("/v1/runs")
    assert start["trigger"] == driver.framework
    registration = nr.bodies("/v1/agents")[-1]
    assert registration["framework"] == driver.framework
    assert registration["framework_version"]


def test_02_an_outer_run_is_joined(driver: Driver, nr: FakeServer) -> None:
    with haltwatch.run(trigger="cron"):
        assert driver.run(LOOKUP).error is None
        assert driver.run(LOOKUP).error is None
    spans = flushed(nr)
    assert [b["trigger"] for b in nr.bodies("/v1/runs")] == ["cron"]
    assert len({s["trace_id"] for s in spans}) == 1
    assert len(roots(spans)) == 1
    assert len(named(spans, "chat gpt-4o")) == 4


def test_03_a_budget_refusal_stops_before_the_model(driver: Driver, nr: FakeServer) -> None:
    nr.set(deny=BUDGET)
    result = driver.run(LOOKUP)
    assert isinstance(haltwatch.stopped_by(result.error), haltwatch.BudgetExceeded)
    assert at_most_in_flight(driver, 0) and driver.ran == []
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"
    assert "run budget exhausted" in root["attributes"]["haltwatch.run.stop_reason"]


def test_04_a_kill_stops_the_run(driver: Driver, nr: FakeServer) -> None:
    nr.set(status="killed")
    api._controller.poll_once()  # type: ignore[union-attr]
    result = driver.run(LOOKUP)
    assert isinstance(haltwatch.stopped_by(result.error), haltwatch.AgentKilled)
    assert at_most_in_flight(driver, 0) and driver.ran == []


def test_05_a_pause_holds_until_resume(driver: Driver, nr: FakeServer) -> None:
    nr.set(status="paused")
    api._controller.poll_once()  # type: ignore[union-attr]

    def resume() -> None:
        nr.set(status="active")
        api._controller.poll_once()  # type: ignore[union-attr]

    threading.Timer(0.3, resume).start()
    started = time.monotonic()
    result = driver.run(LOOKUP)
    assert result.error is None
    assert time.monotonic() - started >= 0.25
    assert driver.ran == [("lookup_order", {"order_id": "A1"})]


def test_06_a_deny_rule_tells_the_model_and_the_run_carries_on(
    driver: Driver, nr: FakeServer
) -> None:
    load_rules(nr, DENY)
    result = driver.run(EMAIL)
    assert result.error is None and result.answer == "Done."
    assert driver.ran == []
    assert result.tool_results == [DENY_TEXT]
    spans = flushed(nr)
    [tool] = named(spans, "execute_tool send_email")
    assert tool["attributes"]["error.type"] == "ToolDenied"
    assert tool["attributes"]["haltwatch.rule.action"] == "deny"
    [root] = roots(spans)
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_07_an_approved_tool_runs_and_uses_the_summary(driver: Driver, nr: FakeServer) -> None:
    load_rules(nr, APPROVE)
    nr.set(approval_states=[nr.approval("approved")])
    result = driver.run(
        EMAIL, summaries={"send_email": lambda to, subject, **_: f"Email to {to}: {subject}"}
    )
    assert result.error is None
    assert driver.ran == [("send_email", EMAIL_ARGS)]
    assert result.tool_results == ["sent to a@b.c"]
    [create] = nr.bodies("/v1/control/approvals")
    assert create["tool_name"] == "send_email"
    assert create["preview"] == {"summary": "Email to a@b.c: Invoice overdue"}
    assert create["input_fp"] == fingerprint(EMAIL_ARGS)


def test_08_a_denied_approval_tells_the_model(driver: Driver, nr: FakeServer) -> None:
    load_rules(nr, APPROVE)
    reason = "Denied by bob@example.com on Telegram"
    nr.set(approval_states=[nr.approval("denied", reason=reason)])
    result = driver.run(EMAIL)
    assert result.error is None and driver.ran == []
    assert result.tool_results == [reason]


def test_09_an_expired_approval_tells_the_model(driver: Driver, nr: FakeServer) -> None:
    load_rules(nr, APPROVE)
    nr.set(approval_states=[nr.approval("expired")])
    result = driver.run(EMAIL)
    assert result.error is None and driver.ran == []
    assert result.tool_results == ["No answer in time; denied by Haltwatch"]


def test_10_the_default_preview_masks_secrets_and_false_sends_none(
    driver: Driver, nr: FakeServer
) -> None:
    load_rules(nr, APPROVE)
    nr.set(approval_states=[nr.approval("approved")])
    assert driver.run(EMAIL).error is None
    assert driver.run(EMAIL, summaries={"send_email": False}).error is None
    first, second = nr.bodies("/v1/control/approvals")
    assert first["preview"] == {"to": "a@b.c", "subject": "Invoice overdue", "api_key": "••••••"}
    assert second["preview"] == {}


def test_11_the_same_arguments_give_the_same_fingerprint(driver: Driver, nr: FakeServer) -> None:
    steps: list[Step] = [
        Call("lookup_order", {"order_id": "A1"}),
        Call("lookup_order", {"order_id": "A1"}),
        Call("lookup_order", {"order_id": "B2"}),
        Say("Done."),
    ]
    assert driver.run(steps).error is None
    fps = [
        s["attributes"]["haltwatch.tool.input_fp"]
        for s in named(flushed(nr), "execute_tool lookup_order")
    ]
    assert len(fps) == 3
    assert fps[0] == fps[1] != fps[2]


def test_12_rules_not_loaded_on_a_fail_closed_agent_stop_the_run(
    driver: Driver, nr: FakeServer
) -> None:
    haltwatch.shutdown(timeout=1.0)
    down = FakeServer()
    down.set(down=True)
    haltwatch.init("support-bot", api_key="hwk_test", transport=down, failure_mode="fail_closed")
    api._gate = Gate(api._controller, first_contact_wait=0.1)  # type: ignore[arg-type]
    try:
        result = driver.run(EMAIL)
    finally:
        haltwatch.shutdown(timeout=0.1)
    stop = haltwatch.stopped_by(result.error)
    assert isinstance(stop, haltwatch.HaltwatchUnavailable) and str(stop) == RULES_UNKNOWN
    assert driver.ran == []


def test_13_an_internal_error_never_crashes_the_agent(
    driver: Driver, nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug in the gate")

    async def abroken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug in the gate")

    monkeypatch.setattr(api._gate, "check", broken)
    monkeypatch.setattr(api._gate, "acheck", abroken)
    before = haltwatch.stats()["internal_errors"]
    result = driver.run(LOOKUP)
    assert result.error is None and driver.ran == [("lookup_order", {"order_id": "A1"})]
    assert haltwatch.stats()["internal_errors"] > before


def test_14_the_sub_agent_name_is_on_spans(driver: Driver, nr: FakeServer) -> None:
    assert driver.run(LOOKUP, agent="billing").error is None
    spans = flushed(nr)
    for span in named(spans, "chat gpt-4o") + named(spans, "execute_tool lookup_order"):
        assert span["attributes"]["gen_ai.agent.name"] == "billing"


def test_15_the_async_entry_point(driver: Driver, nr: FakeServer) -> None:
    result = asyncio.run(driver.arun(LOOKUP))
    assert result.error is None and result.answer == "Order A1 has shipped."
    assert driver.ran == [("lookup_order", {"order_id": "A1"})]
    spans = flushed(nr)
    assert len(roots(spans)) == 1 and len(named(spans, "chat gpt-4o")) == 2


def test_16_concurrent_invocations_get_separate_runs(driver: Driver, nr: FakeServer) -> None:
    results = driver.run_concurrently([LOOKUP, LOOKUP])
    assert [r.error for r in results] == [None, None]
    spans = flushed(nr)
    traces = [b["trace_id"] for b in nr.bodies("/v1/runs")]
    assert len(traces) == 2 and len(set(traces)) == 2
    assert len(roots(spans)) == 2
    for trace_id in traces:
        assert len([s for s in named(spans, "chat gpt-4o") if s["trace_id"] == trace_id]) == 2


def test_17_without_an_api_key_everything_runs(
    driver: Driver, nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    haltwatch.shutdown(timeout=1.0)
    monkeypatch.delenv("HALTWATCH_API_KEY", raising=False)
    haltwatch.init("support-bot")  # no key: Haltwatch is off
    sent = len(nr.requests)
    result = driver.run(EMAIL)
    assert result.error is None and driver.ran == [("send_email", EMAIL_ARGS)]
    assert len(nr.requests) == sent


def test_18_a_degraded_adapter_passes_through_or_refuses(
    driver: Driver,
    nr: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver.break_hooks(monkeypatch)
    load_rules(nr, DENY)
    result = driver.run(EMAIL)
    assert result.error is None and driver.ran == [("send_email", EMAIL_ARGS)]  # not gated
    assert "isn't supported by haltwatch" in caplog.text
    nr.set(failure_mode="fail_closed")
    api._controller.poll_once()  # type: ignore[union-attr]
    refused = driver.run(LOOKUP)
    stop = haltwatch.stopped_by(refused.error)
    assert isinstance(stop, haltwatch.HaltwatchUnavailable) and str(stop) == DEGRADED


def test_19_a_tools_own_error_is_not_a_stop(driver: Driver, nr: FakeServer) -> None:
    result = driver.run([Call("fail_order", {"order_id": "A1"}), Say("Sorry.")])
    assert haltwatch.stopped_by(result.error) is None
    assert ("fail_order", {"order_id": "A1"}) in driver.ran
    # the tool's own error is either swallowed by the framework or reachable on the chain
    chain: list[BaseException] = []
    exc = result.error
    while exc is not None and exc not in chain:
        chain.append(exc)
        exc = exc.__cause__ or exc.__context__
    assert result.error is None or any(
        isinstance(e, ValueError) and "no such order" in str(e) for e in chain
    )
    [root] = roots(flushed(nr))
    assert "haltwatch.run.outcome" not in root["attributes"]


def test_20_budget_cap_form(driver: Driver, nr: FakeServer) -> None:
    if blocks_model_calls(driver):
        pytest.skip("this framework blocks model calls; the cap form is for turn-boundary ones")
    result = driver.run_with_cap(LOOKUP)
    assert isinstance(haltwatch.stopped_by(result.error), haltwatch.BudgetExceeded)
    [root] = roots(flushed(nr))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"


def test_21_a_broken_gate_denies_when_fail_closed(
    driver: Driver, nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug in the rule check")

    async def abroken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug in the rule check")

    nr.set(failure_mode="fail_closed")
    assert api._controller is not None
    api._controller.poll_once()
    monkeypatch.setattr(api._gate, "tool_rule", broken)
    monkeypatch.setattr(api._gate, "atool_rule", abroken)
    result = driver.run(LOOKUP)
    assert driver.ran == []
    assert result.error is None and result.tool_results == [SAFE_DENY]
