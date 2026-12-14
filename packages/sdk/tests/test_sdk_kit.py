import asyncio
import subprocess
import sys
import threading
import time
from collections.abc import ItemsView, Iterator, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

import pytest

import haltwatch
from haltwatch import api
from haltwatch.adapters import _kit as kit
from haltwatch.approval import RULES_UNKNOWN
from haltwatch.errors import AgentKilled, BudgetExceeded, HaltwatchUnavailable
from haltwatch.exporter import set_framework
from haltwatch.fingerprint import fingerprint
from haltwatch.gate import SAFE_DENY, Gate
from haltwatch.otlp import SpanRecord
from sdk_fakes import FakeServer

BUDGET = {
    "reason": "budget_exceeded",
    "budget": {"period": "run", "limit": "1.00", "spent": "1.20", "currency": "INR"},
}


class RecordingSink:
    def __init__(self) -> None:
        self.runs: list[tuple[str, str | None, datetime]] = []
        self.spans: list[SpanRecord] = []

    def start_run(self, trace_id: str, trigger: str | None, started_at: datetime) -> None:
        self.runs.append((trace_id, trigger, started_at))

    def add_span(self, record: SpanRecord) -> None:
        self.spans.append(record)

    def named(self, name: str) -> SpanRecord:
        return next(s for s in self.spans if s.name == name)


@pytest.fixture
def sink() -> Iterator[RecordingSink]:
    recording = RecordingSink()
    api._set_sink(recording, "support-bot")
    yield recording
    api._set_sink(None)


@pytest.fixture
def nr() -> Iterator[FakeServer]:
    fake = FakeServer()
    haltwatch.init("support-bot", api_key="hwk_test", transport=fake, pause_timeout=1.0)
    yield fake
    haltwatch.shutdown(timeout=1.0)
    set_framework("python", None)


def test_open_run_starts_a_run_named_after_the_framework(sink: RecordingSink) -> None:
    run = kit.open_run("langgraph")
    assert run.trace_id is not None and not run.joined
    run.close()
    [(trace_id, trigger, _)] = sink.runs
    assert (trace_id, trigger) == (run.trace_id, "langgraph")
    root = sink.named("invoke_agent support-bot")
    assert root.parent_span_id is None and root.span_id == run.parent_span_id
    assert root.attributes["haltwatch.run.trigger"] == "langgraph"
    assert root.attributes["gen_ai.operation.name"] == "invoke_agent"


def test_an_outer_run_is_joined(sink: RecordingSink) -> None:
    with haltwatch.run(trigger="cron"):
        run = kit.open_run("langgraph")
        assert run.joined
        run.close()
    assert [trigger for _, trigger, _ in sink.runs] == ["cron"]
    assert [s.name for s in sink.spans] == ["invoke_agent support-bot"]


def test_model_handles_work_across_threads(sink: RecordingSink) -> None:
    run = kit.open_run("openai-agents")
    model = kit.before_model(run, provider="openai", model="gpt-4o", agent="billing")
    worker = threading.Thread(
        target=lambda: model.finish(
            input_tokens=10, output_tokens=2, cached_input_tokens=1, response_model="gpt-4o-x"
        )
    )
    worker.start()
    worker.join()
    run.close()
    span = sink.named("chat gpt-4o")
    assert (span.trace_id, span.parent_span_id) == (run.trace_id, run.parent_span_id)
    assert span.attributes["gen_ai.agent.name"] == "billing"
    assert span.attributes["gen_ai.usage.input_tokens"] == 10
    assert span.attributes["gen_ai.usage.output_tokens"] == 2
    assert span.attributes["gen_ai.usage.cache_read.input_tokens"] == 1
    assert span.attributes["gen_ai.response.model"] == "gpt-4o-x"


def test_the_agents_own_name_is_not_repeated(sink: RecordingSink) -> None:
    model = kit.before_model(kit.open_run("x"), provider="openai", model="m", agent="support-bot")
    model.finish()
    assert "gen_ai.agent.name" not in sink.named("chat m").attributes


def test_a_model_call_without_a_run_joins_the_current_span_or_stands_alone(
    sink: RecordingSink,
) -> None:
    kit.before_model(None, provider="openai", model="alone").finish()
    assert sink.named("chat alone").parent_span_id is None
    with haltwatch.run():
        kit.before_model(None, provider="openai", model="inside").finish()
    root = sink.named("invoke_agent support-bot")
    assert sink.named("chat inside").parent_span_id == root.span_id


def test_activate_nests_plain_sdk_calls(sink: RecordingSink) -> None:
    run = kit.open_run("pydantic-ai")
    with run.activate(), haltwatch.model_call("openai", "nested"):
        pass
    run.close()
    assert sink.named("chat nested").parent_span_id == run.parent_span_id
    assert len(sink.runs) == 1


def test_closing_with_a_wrapped_stop_marks_the_run_stopped(sink: RecordingSink) -> None:
    run = kit.open_run("openai-agents")
    error = RuntimeError("Error running tool send_email")
    error.__cause__ = BudgetExceeded(
        "Stopped by Haltwatch: run budget exhausted (1.20 of 1.00 INR)"
    )
    run.close(error)
    run.close()  # twice is harmless
    root = sink.named("invoke_agent support-bot")
    assert root.attributes["haltwatch.run.outcome"] == "stopped"
    assert "run budget exhausted" in str(root.attributes["haltwatch.run.stop_reason"])
    assert root.attributes["error.type"] == "RuntimeError"
    assert len(sink.spans) == 1


def test_everything_is_a_no_op_when_haltwatch_is_off() -> None:
    api._set_sink(None)
    run = kit.open_run("langgraph")
    assert (run.trace_id, run.joined) == (None, False)
    model = kit.before_model(run, provider="openai", model="m")
    model.finish(input_tokens=1)
    run.close()


def test_internal_errors_are_counted_not_raised(
    sink: RecordingSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(record: SpanRecord) -> None:
        raise RuntimeError("sink bug")

    monkeypatch.setattr(sink, "add_span", broken)
    before = haltwatch.stats()["internal_errors"]
    run = kit.open_run("langgraph")
    kit.before_model(run, provider="openai", model="m").finish()
    run.close()
    assert haltwatch.stats()["internal_errors"] >= before + 2


def test_a_budget_refusal_raises_before_the_model_and_records_it(nr: FakeServer) -> None:
    nr.set(deny=BUDGET)
    run = kit.open_run("langgraph")
    with pytest.raises(BudgetExceeded, match="run budget exhausted"):
        kit.before_model(run, provider="openai", model="gpt-4o")
    run.close(BudgetExceeded("Stopped by Haltwatch: run budget exhausted"))
    haltwatch.flush(timeout=2.0)
    model = next(s for s in nr.spans() if s["name"] == "chat gpt-4o")
    assert model["attributes"]["error.type"] == "BudgetExceeded"


def test_a_lease_is_stamped_spent_and_released(nr: FakeServer) -> None:
    run = kit.open_run("langgraph")
    model = kit.before_model(run, provider="openai", model="gpt-4o")
    model.finish(input_tokens=1000, output_tokens=100)
    run.close()
    haltwatch.flush(timeout=2.0)
    span = next(s for s in nr.spans() if s["name"] == "chat gpt-4o")
    assert span["attributes"]["haltwatch.lease.id"] == "lease-1"
    haltwatch.shutdown(timeout=1.0)  # sends the queued release
    assert nr.bodies("/v1/control/release")[0]["lease_id"] == "lease-1"


def test_async_model_gate(nr: FakeServer) -> None:
    nr.set(deny=BUDGET)

    async def main() -> None:
        with pytest.raises(BudgetExceeded):
            await kit.abefore_model(kit.open_run("pydantic-ai"), provider="openai", model="gpt-4o")

    asyncio.run(main())


def test_degraded_refuses_only_fail_closed_agents(nr: FakeServer) -> None:
    kit.open_run("langgraph", degraded=True).close()  # fail open: runs
    nr.set(failure_mode="fail_closed")
    api._controller.poll_once()  # type: ignore[union-attr]
    with pytest.raises(HaltwatchUnavailable, match="isn't supported"):
        kit.open_run("langgraph", degraded=True)


def test_register_framework_reregisters_a_running_agent(nr: FakeServer) -> None:
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    kit.register_framework("langgraph", "1.2.14")
    kit.register_framework("langgraph", "1.2.14")  # unchanged: no third registration
    haltwatch.flush(timeout=2.0)
    bodies = nr.bodies("/v1/agents")
    assert len(bodies) == 2 and bodies[-1]["framework"] == "langgraph"


def test_hook_checks() -> None:
    class Base:
        def wrap(self) -> None: ...

    assert kit.missing_hooks(Base, ["wrap", "unwrap"]) == ["unwrap"]
    assert kit.installed_version("httpx")
    assert kit.installed_version("no-such-distribution-here") is None


DENY = {"pattern": "send_email", "action": "deny", "timeout_s": 600}
APPROVE = {"pattern": "send_email", "action": "approve", "timeout_s": 600}


def load_rules(fake: FakeServer, *rules: dict[str, object]) -> None:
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


@pytest.fixture
def fast_approvals(nr: FakeServer) -> FakeServer:
    api._gate = Gate(api._controller, approval_poll=0.01, approval_grace=0.1)  # type: ignore[arg-type]
    return nr


def tool_span(fake: FakeServer, name: str = "send_email") -> dict[str, object]:
    haltwatch.flush(timeout=2.0)
    return next(s for s in fake.spans() if s["name"] == f"execute_tool {name}")


def test_an_allowed_tool_records_its_fingerprint(sink: RecordingSink) -> None:
    run = kit.open_run("langgraph")
    tool = kit.before_tool(run, "lookup_order", {"order_id": "A1"}, agent="billing")
    assert tool.denied is None
    tool.finish()
    run.close()
    span = sink.named("execute_tool lookup_order")
    assert span.attributes["haltwatch.tool.input_fp"] == fingerprint({"order_id": "A1"})
    assert span.attributes["gen_ai.agent.name"] == "billing"
    assert span.parent_span_id == run.parent_span_id


def test_non_mapping_arguments_become_an_input_field(sink: RecordingSink) -> None:
    kit.before_tool(None, "search", "plain text").finish()
    span = sink.named("execute_tool search")
    assert span.attributes["haltwatch.tool.input_fp"] == fingerprint({"input": "plain text"})


def test_a_deny_rule_returns_the_reason_and_records_the_span(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, DENY)
    tool = kit.before_tool(kit.open_run("langgraph"), "send_email", {"to": "a@b.c"})
    assert tool.denied == "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    tool.finish()  # harmless: the span is already closed
    span = tool_span(fast_approvals)
    assert span["attributes"]["error.type"] == "ToolDenied"
    assert span["attributes"]["haltwatch.rule.action"] == "deny"


def test_an_approved_tool_uses_the_summary(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(approval_states=[fast_approvals.approval("approved")])
    tool = kit.before_tool(
        kit.open_run("langgraph"),
        "send_email",
        {"to": "a@b.c", "subject": "Hi", "api_key": "sk-live-1"},
        summary=lambda to, subject, **_: f"Email to {to}: {subject}",
    )
    assert tool.denied is None
    tool.finish()
    [create] = fast_approvals.bodies("/v1/control/approvals")
    assert create["preview"] == {"summary": "Email to a@b.c: Hi"}
    assert create["input_fp"] == fingerprint(
        {"to": "a@b.c", "subject": "Hi", "api_key": "sk-live-1"}
    )
    assert tool_span(fast_approvals)["attributes"]["haltwatch.approval.status"] == "approved"


def test_the_default_preview_masks_secrets_and_false_sends_none(
    fast_approvals: FakeServer,
) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(approval_states=[fast_approvals.approval("approved")])
    run = kit.open_run("langgraph")
    kit.before_tool(run, "send_email", {"to": "a@b.c", "api_key": "sk-live-1"}).finish()
    kit.before_tool(run, "send_email", {"to": "x@y.z"}, summary=False).finish()
    first, second = fast_approvals.bodies("/v1/control/approvals")
    assert first["preview"] == {"to": "a@b.c", "api_key": "••••••"}
    assert second["preview"] == {}


def test_a_denied_approval_returns_its_reason(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(
        approval_states=[fast_approvals.approval("denied", reason="Denied by bob@example.com")]
    )
    tool = kit.before_tool(kit.open_run("langgraph"), "send_email", {"to": "a@b.c"})
    assert tool.denied == "Denied by bob@example.com"


def test_a_kill_raises(fast_approvals: FakeServer) -> None:
    fast_approvals.set(status="killed")
    api._controller.poll_once()  # type: ignore[union-attr]
    with pytest.raises(AgentKilled):
        kit.before_tool(kit.open_run("langgraph"), "lookup_order", {"order_id": "A1"})


def test_rules_not_loaded_on_a_fail_closed_agent_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeServer()
    fake.set(down=True)
    haltwatch.init("support-bot", api_key="hwk_test", transport=fake, failure_mode="fail_closed")
    api._gate = Gate(api._controller, first_contact_wait=0.1)  # type: ignore[arg-type]
    try:
        with pytest.raises(HaltwatchUnavailable, match=RULES_UNKNOWN):
            kit.before_tool(kit.open_run("langgraph"), "send_email", {"to": "a@b.c"})
    finally:
        haltwatch.shutdown(timeout=0.1)
        set_framework("python", None)


def test_async_tool_gate(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, DENY)

    async def main() -> str | None:
        tool = await kit.abefore_tool(kit.open_run("pydantic-ai"), "send_email", {"to": "a"})
        return tool.denied

    assert asyncio.run(main()) == "Blocked by Haltwatch: the rule 'send_email' denies send_email"


def test_a_broken_gate_lets_unruled_tools_run(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(api._gate, "tool_rule", broken)
    before = haltwatch.stats()["internal_errors"]
    tool = kit.before_tool(kit.open_run("langgraph"), "lookup_order", {"order_id": "A1"})
    assert tool.denied is None
    assert haltwatch.stats()["internal_errors"] > before


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeServer]:
    fake = FakeServer()
    fake.set(failure_mode="fail_closed")
    haltwatch.init("support-bot", api_key="hwk_test", transport=fake, pause_timeout=1.0)
    assert api._controller is not None and api._controller.wait_first_contact(2.0)
    yield fake
    haltwatch.shutdown(timeout=1.0)
    set_framework("python", None)


def test_kit_before_tool_denies_on_a_broken_gate_when_fail_closed(
    closed: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(api._gate, "tool_rule", broken)
    before = haltwatch.stats()["internal_errors"]
    tool = kit.before_tool(kit.open_run("langgraph"), "lookup_order", {"order_id": "A1"})
    assert tool.denied == SAFE_DENY
    assert haltwatch.stats()["internal_errors"] == before + 1


def test_kit_abefore_tool_denies_on_a_broken_gate_when_fail_closed(
    closed: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(api._gate, "atool_rule", broken)

    async def main() -> str | None:
        tool = await kit.abefore_tool(kit.open_run("pydantic-ai"), "lookup_order", {"id": "A1"})
        return tool.denied

    assert asyncio.run(main()) == SAFE_DENY


def test_tools_are_a_no_op_when_haltwatch_is_off() -> None:
    api._set_sink(None)
    tool = kit.before_tool(None, "send_email", {"to": "a"})
    assert tool.denied is None
    tool.finish(ValueError("x"))


def test_importing_the_sdk_and_the_kit_loads_no_framework() -> None:
    code = (
        "import sys, haltwatch, haltwatch.adapters, haltwatch.adapters._kit\n"
        "roots = {'langchain', 'langchain_core', 'langgraph', 'pydantic_ai', 'agents', 'openai'}\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in roots))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


class HostileArguments(Mapping[str, object]):
    def __getitem__(self, key: str) -> object:
        raise RuntimeError("hostile")

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError("hostile")

    def __len__(self) -> int:
        return 1

    def items(self) -> ItemsView[str, object]:
        raise RuntimeError("hostile")


def test_unreadable_arguments_still_hit_a_deny_rule(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, DENY)
    before = haltwatch.stats()["internal_errors"]
    tool = kit.before_tool(None, "send_email", HostileArguments())
    assert tool.denied == "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    assert haltwatch.stats()["internal_errors"] > before


def test_unreadable_arguments_with_no_rule_let_the_tool_run(nr: FakeServer) -> None:
    before = haltwatch.stats()["internal_errors"]
    tool = kit.before_tool(None, "lookup_order", HostileArguments())
    assert tool.denied is None
    tool.finish()
    assert haltwatch.stats()["internal_errors"] > before


def test_async_unreadable_arguments_still_hit_a_deny_rule(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, DENY)
    before = haltwatch.stats()["internal_errors"]

    async def main() -> tuple[str | None, str | None]:
        denied = await kit.abefore_tool(None, "send_email", HostileArguments())
        allowed = await kit.abefore_tool(None, "lookup_order", HostileArguments())
        return denied.denied, allowed.denied

    assert asyncio.run(main()) == (
        "Blocked by Haltwatch: the rule 'send_email' denies send_email",
        None,
    )
    assert haltwatch.stats()["internal_errors"] > before


def broken_sink(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(record: SpanRecord) -> None:
        raise RuntimeError("sink bug")

    monkeypatch.setattr(api._sink, "add_span", broken)


def test_a_sink_error_on_run_close_still_releases_the_lease(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = kit.open_run("langgraph")
    model = kit.before_model(run, provider="openai", model="gpt-4o")
    gate = api._gate
    assert gate is not None and run.trace_id in gate._leases
    broken_sink(monkeypatch)
    before = haltwatch.stats()["internal_errors"]
    model.finish(input_tokens=1000, output_tokens=100)
    run.close()
    assert run.trace_id not in gate._leases
    assert haltwatch.stats()["internal_errors"] >= before + 2
    haltwatch.shutdown(timeout=1.0)  # sends the queued release
    assert nr.bodies("/v1/control/release")[0]["lease_id"] == "lease-1"


def test_a_sink_error_on_model_finish_still_spends_and_releases(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = api._gate
    assert gate is not None
    spent: list[str] = []
    after_model = gate.after_model
    monkeypatch.setattr(
        gate,
        "after_model",
        lambda trace_id, *args, **kwargs: (
            spent.append(trace_id),
            after_model(trace_id, *args, **kwargs),
        ),
    )
    model = kit.before_model(None, provider="openai", model="gpt-4o")  # a run of its own
    assert model._span is not None
    trace_id = model._span.trace_id
    assert trace_id in gate._leases
    broken_sink(monkeypatch)
    before = haltwatch.stats()["internal_errors"]
    model.finish(input_tokens=1000, output_tokens=100)
    assert spent == [trace_id]
    assert trace_id not in gate._leases
    assert haltwatch.stats()["internal_errors"] > before


def test_a_sink_error_on_a_denied_tool_still_returns_the_denial(
    fast_approvals: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_rules(fast_approvals, DENY)
    broken_sink(monkeypatch)
    before = haltwatch.stats()["internal_errors"]
    tool = kit.before_tool(None, "send_email", {"to": "a@b.c"})
    assert tool.denied == "Blocked by Haltwatch: the rule 'send_email' denies send_email"

    async def main() -> str | None:
        return (await kit.abefore_tool(None, "send_email", {"to": "a@b.c"})).denied

    assert asyncio.run(main()) == tool.denied
    assert haltwatch.stats()["internal_errors"] >= before + 2


def test_a_sink_error_on_a_stop_from_the_rule_still_raises_the_stop(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def killed(*args: object, **kwargs: object) -> None:
        raise AgentKilled("Stopped by Haltwatch: the agent was killed")

    monkeypatch.setattr(api._gate, "tool_rule", killed)
    broken_sink(monkeypatch)
    with pytest.raises(AgentKilled):
        kit.before_tool(None, "send_email", {"to": "a@b.c"})


def test_two_threads_closing_a_run_send_one_root(sink: RecordingSink) -> None:
    run = kit.open_run("langgraph")
    barrier = threading.Barrier(8)

    def close() -> None:
        barrier.wait()
        run.close()

    threads = [threading.Thread(target=close) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    roots = [s for s in sink.spans if s.name == "invoke_agent support-bot"]
    assert len(roots) == 1


def approval_previews(fake: FakeServer) -> list[object]:
    return [body["preview"] for body in fake.bodies("/v1/control/approvals")]


def test_a_raising_or_non_text_summary_falls_back_to_the_default_preview(
    fast_approvals: FakeServer,
) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(approval_states=[fast_approvals.approval("approved")])

    def raising(**_: object) -> str:
        raise ValueError("bad summary")

    run = kit.open_run("langgraph")
    before = haltwatch.stats()["internal_errors"]
    kit.before_tool(run, "send_email", {"to": "a@b.c", "api_key": "sk-1"}, summary=raising).finish()
    assert haltwatch.stats()["internal_errors"] == before + 1
    kit.before_tool(
        run, "send_email", {"to": "x@y.z", "api_key": "sk-2"}, summary=lambda **_: 42
    ).finish()
    first, second = approval_previews(fast_approvals)
    assert first == {"to": "a@b.c", "api_key": "••••••"}
    assert second == {"to": "x@y.z", "api_key": "••••••"}


class NoRepr:
    def __repr__(self) -> str:
        raise RuntimeError("no repr")


def test_unfingerprintable_arguments_still_gate(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, DENY)
    before = haltwatch.stats()["internal_errors"]
    arguments = {"x": NoRepr()}
    tool = kit.before_tool(kit.open_run("langgraph"), "send_email", arguments)
    assert tool.denied == "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    assert haltwatch.stats()["internal_errors"] > before
    other = kit.before_tool(kit.open_run("langgraph"), "lookup_order", arguments)
    assert other.denied is None
    other.finish()
    span = tool_span(fast_approvals, "lookup_order")
    assert "haltwatch.tool.input_fp" not in span["attributes"]  # type: ignore[operator]


def test_non_text_keys_are_stringified_in_the_preview(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(approval_states=[fast_approvals.approval("approved")])
    kit.before_tool(None, "send_email", {1: "a"}).finish()
    assert approval_previews(fast_approvals) == [{"1": "a"}]


def test_async_approve_kill_and_pause(fast_approvals: FakeServer) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(approval_states=[fast_approvals.approval("approved")])
    controller = api._controller
    assert controller is not None

    async def approved() -> str | None:
        return (await kit.abefore_tool(None, "send_email", {"to": "a"})).denied

    assert asyncio.run(approved()) is None

    fast_approvals.set(status="paused")
    controller.poll_once()

    def resume() -> None:
        fast_approvals.set(status="active")
        controller.poll_once()

    threading.Timer(0.2, resume).start()
    assert asyncio.run(approved()) is None  # held, then resumed

    fast_approvals.set(status="killed")
    controller.poll_once()
    with pytest.raises(AgentKilled):
        asyncio.run(approved())


def test_a_pause_holds_before_the_tool_span_opens(
    nr: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = api._controller
    assert controller is not None
    nr.set(status="paused")
    controller.poll_once()
    opened: list[str] = []
    original = kit._tool_call

    def watching(*args: object, **kwargs: object) -> kit._ToolCall:
        opened.append("span")
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(kit, "_tool_call", watching)
    worker = threading.Thread(target=lambda: kit.before_tool(None, "lookup_order", {"id": 1}))
    worker.start()
    time.sleep(0.3)
    assert worker.is_alive() and opened == []
    nr.set(status="active")
    controller.poll_once()
    worker.join(timeout=3.0)
    assert not worker.is_alive() and opened == ["span"]


def test_an_acheck_failure_after_approval_denies(
    fast_approvals: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_rules(fast_approvals, APPROVE)
    fast_approvals.set(approval_states=[fast_approvals.approval("approved")])
    gate = api._gate
    assert gate is not None
    original = gate.acheck
    calls: list[str] = []

    async def flaky(kind: str, *args: object, **kwargs: object) -> str | None:
        calls.append(kind)
        if len(calls) > 1:  # the first is the kit's own check before the rule
            raise RuntimeError("bug")
        return await original(kind, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gate, "acheck", flaky)
    before = haltwatch.stats()["internal_errors"]

    async def main() -> str | None:
        return (await kit.abefore_tool(None, "send_email", {"to": "a"})).denied

    assert asyncio.run(main()) == "Haltwatch couldn't check this tool call; denied to be safe"
    assert haltwatch.stats()["internal_errors"] > before


# --- frameworks that report model calls afterwards --------------------------

HAIKU = "claude-haiku-5-5"
# 1,000 in (300 cached, 200 written) and 100 out on claude-haiku-5-5:
# 500 x 0.1 + 300 x 0.01 + 200 x 0.125 + 100 x 0.5, per million
HAIKU_COST = Decimal("0.000128")


def haiku_usage() -> dict[str, int]:
    return {
        "input_tokens": 1000,
        "output_tokens": 100,
        "cached_input_tokens": 300,
        "cache_write_tokens": 200,
    }


def chat_spans(server: FakeServer) -> list[dict[str, Any]]:
    haltwatch.flush(timeout=2.0)
    return [s for s in server.spans() if s["name"].startswith("chat ")]


def test_check_run_refuses_a_spent_budget(nr: FakeServer) -> None:
    nr.set(deny=BUDGET)
    run = kit.open_run("claude-agent")
    with pytest.raises(BudgetExceeded, match="run budget exhausted"):
        kit.check_run(run, provider="anthropic", model=HAIKU)
    run.close(BudgetExceeded("Stopped by Haltwatch: run budget exhausted"))
    assert chat_spans(nr) == []


def test_check_run_then_record_model_records_one_priced_span(nr: FakeServer) -> None:
    nr.set(lease_amount_usd="1")
    run = kit.open_run("claude-agent")
    handle = kit.check_run(run, provider="anthropic", model=HAIKU)
    assert handle.pending
    kit.record_model(handle, run, provider="anthropic", model=HAIKU, **haiku_usage())
    assert not handle.pending
    gate = api._gate
    assert gate is not None and run.trace_id is not None
    assert gate._leases[run.trace_id].consumed_usd == HAIKU_COST  # the cache-write rate
    run.close()
    [span] = chat_spans(nr)
    assert span["name"] == f"chat {HAIKU}"
    assert span["parent_span_id"] == run.parent_span_id
    attributes = span["attributes"]
    assert attributes["gen_ai.usage.cache_creation.input_tokens"] == "200"
    assert attributes["gen_ai.usage.cache_read.input_tokens"] == "300"
    assert attributes["haltwatch.lease.id"] == "lease-1"
    assert attributes["gen_ai.provider.name"] == "anthropic"
    haltwatch.shutdown(timeout=1.0)
    [release] = nr.bodies("/v1/control/release")
    assert Decimal(release["reported_consumed_usd"]) == HAIKU_COST


def test_a_pending_span_starts_when_check_run_returned(sink: RecordingSink) -> None:
    run = kit.open_run("claude-agent")
    before = time.time_ns()
    handle = kit.check_run(run, provider="anthropic", model=HAIKU)
    after = time.time_ns()
    time.sleep(0.01)
    kit.record_model(handle, run, provider="anthropic", model=HAIKU, **haiku_usage())
    span = sink.named(f"chat {HAIKU}")
    assert before <= span.start_ns <= after


def test_a_pending_handle_with_no_turn_records_nothing(nr: FakeServer) -> None:
    run = kit.open_run("claude-agent")
    handle = kit.check_run(run, provider="anthropic", model=HAIKU)
    handle.finish()
    handle.finish()  # twice is harmless
    gate = api._gate
    assert gate is not None and run.trace_id is not None
    assert gate._leases[run.trace_id].consumed_usd == 0
    kit.record_model(
        handle, run, provider="anthropic", model=HAIKU, input_tokens=10, output_tokens=1
    )
    run.close()
    assert [s["name"] for s in chat_spans(nr)] == [f"chat {HAIKU}"]  # only the fresh one


def test_a_pending_handle_of_its_own_releases_its_lease(nr: FakeServer) -> None:
    handle = kit.check_run(None, provider="anthropic", model=HAIKU)
    assert handle._span is not None
    trace_id = handle._span.trace_id
    gate = api._gate
    assert gate is not None and trace_id in gate._leases
    handle.finish()
    assert trace_id not in gate._leases
    assert chat_spans(nr) == []


def test_record_model_without_a_pending_handle_still_charges(nr: FakeServer) -> None:
    nr.set(lease_amount_usd="1")
    run = kit.open_run("claude-agent")
    handle = kit.check_run(run, provider="anthropic", model=HAIKU)
    kit.record_model(handle, run, provider="anthropic", model=HAIKU, **haiku_usage())
    # a second assistant message in the same turn: no pending handle
    kit.record_model(None, run, provider="anthropic", model=HAIKU, **haiku_usage())
    kit.record_model(handle, run, provider="anthropic", model=HAIKU, **haiku_usage())  # spent
    gate = api._gate
    assert gate is not None and run.trace_id is not None
    assert gate._leases[run.trace_id].consumed_usd == HAIKU_COST * 3
    run.close()
    spans = chat_spans(nr)
    assert len(spans) == 3
    assert all(s["parent_span_id"] == run.parent_span_id for s in spans)


def test_async_check_run(nr: FakeServer) -> None:
    async def main() -> kit.ModelHandle:
        return await kit.acheck_run(kit.open_run("claude-agent"), provider="anthropic", model=HAIKU)

    handle = asyncio.run(main())
    assert handle.pending and handle._span is not None
    assert handle._span.attributes["haltwatch.lease.id"] == "lease-1"
    nr.set(deny=BUDGET)

    async def refused() -> None:
        with pytest.raises(BudgetExceeded):
            await kit.acheck_run(kit.open_run("claude-agent"), provider="anthropic", model=HAIKU)

    asyncio.run(refused())


def test_record_model_never_raises(nr: FakeServer, monkeypatch: pytest.MonkeyPatch) -> None:
    run = kit.open_run("claude-agent")
    handle = kit.check_run(run, provider="anthropic", model=HAIKU)
    broken_sink(monkeypatch)
    gate = api._gate
    assert gate is not None

    def broken_after_model(*args: object, **kwargs: object) -> None:
        raise RuntimeError("gate bug")

    monkeypatch.setattr(gate, "after_model", broken_after_model)
    before = haltwatch.stats()["internal_errors"]
    kit.record_model(handle, run, provider="anthropic", model=HAIKU, **haiku_usage())
    kit.record_model(None, run, provider="anthropic", model=HAIKU, **haiku_usage())
    assert haltwatch.stats()["internal_errors"] >= before + 4

    def broken_place(*args: object) -> None:
        raise RuntimeError("kit bug")

    monkeypatch.setattr(kit, "_model_handle", broken_place)
    middle = haltwatch.stats()["internal_errors"]
    kit.record_model(None, run, provider="anthropic", model=HAIKU, input_tokens=1, output_tokens=1)
    assert haltwatch.stats()["internal_errors"] > middle


def test_remaining_budget_usd(nr: FakeServer) -> None:
    assert kit.remaining_budget_usd(None) is None
    nr.set(lease_remaining_usd="0.50", lease_amount_usd="1")
    run = kit.open_run("claude-agent")
    assert kit.remaining_budget_usd(run) is None  # no lease yet
    kit.check_run(run, provider="openai", model="gpt-4o")
    assert kit.remaining_budget_usd(run) == Decimal("0.50")
    kit.record_model(
        None, run, provider="openai", model="gpt-4o", input_tokens=40_000, output_tokens=0
    )
    assert kit.remaining_budget_usd(run) == Decimal("0.40")
    run.close()


def test_kit_calls_are_a_no_op_when_haltwatch_is_off() -> None:
    api._set_sink(None)
    run = kit.open_run("claude-agent")
    handle = kit.check_run(run, provider="anthropic", model=HAIKU)
    kit.record_model(
        handle, run, provider="anthropic", model=HAIKU, input_tokens=1, output_tokens=1
    )
    handle.finish()
    assert kit.remaining_budget_usd(run) is None


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openai/gpt-4o", ("openai", "gpt-4o")),
        ("a/b", ("a", "b")),
        ("gemini-2.0-flash", ("gcp.gemini", "gemini-2.0-flash")),
        ("claude-haiku-5-5", ("anthropic", "claude-haiku-5-5")),
        ("gpt-4o", ("openai", "gpt-4o")),
        ("chatgpt-4o-latest", ("openai", "chatgpt-4o-latest")),
        ("o1", ("openai", "o1")),
        ("o3-mini", ("openai", "o3-mini")),
        ("o4-mini", ("openai", "o4-mini")),
        ("ollama", ("unknown", "ollama")),
        ("mistral-large", ("unknown", "mistral-large")),
        ("", ("unknown", "")),
    ],
)
def test_provider_for(model: str, expected: tuple[str, str]) -> None:
    assert kit.provider_for(model) == expected
