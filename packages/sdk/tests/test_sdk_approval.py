import asyncio
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

import haltwatch
from haltwatch import api
from haltwatch.approval import RULES_UNKNOWN, TIMED_OUT, ApprovalFlow
from haltwatch.control import Controller, ControlState
from haltwatch.errors import AgentKilled, HaltwatchUnavailable, ToolDenied
from haltwatch.gate import SAFE_DENY, Gate
from haltwatch.transport import Reply
from sdk_fakes import FakeServer

TRACE = "b" * 32
RULE = {"pattern": "send_email", "action": "approve", "timeout_s": 600}


@pytest.fixture
def server() -> FakeServer:
    fake = FakeServer()
    fake.set(rules_version=1, rules=[RULE])
    return fake


@pytest.fixture
def controller(server: FakeServer) -> Iterator[Controller]:
    control = Controller(server, lambda: "agent-1", poll_interval=0.02, hold_poll_interval=0.01)
    control.start()
    assert control.wait_first_contact(2.0)
    yield control
    control.stop()


def gate(controller: Controller) -> Gate:
    return Gate(controller, first_contact_wait=1.0, approval_poll=0.01, approval_grace=0.1)


def verdict(g: Gate, tool: str = "send_email"):  # type: ignore[no-untyped-def]
    return g.tool_rule(tool, TRACE, "fp", lambda: {"to": "a@b.c"})


def test_no_rule_and_allow_run(server: FakeServer, controller: Controller) -> None:
    v = verdict(gate(controller), "read_file")
    assert v.error is None and v.attributes == {}


def test_deny_rule(server: FakeServer, controller: Controller) -> None:
    server.set(rules_version=2, rules=[{"pattern": "send_*", "action": "deny", "timeout_s": 600}])
    controller.poll_once()
    v = verdict(gate(controller))
    assert isinstance(v.error, ToolDenied)
    assert str(v.error) == "Blocked by Haltwatch: the rule 'send_*' denies send_email"
    assert v.attributes == {"haltwatch.rule.action": "deny", "haltwatch.rule.pattern": "send_*"}
    assert "/v1/control/approvals" not in server.paths()


def test_approved_after_polling(server: FakeServer, controller: Controller) -> None:
    server.set(
        approval_states=[
            server.approval("pending"),
            server.approval("approved", decided_by="bob@example.com", decided_via="telegram"),
        ]
    )
    v = verdict(gate(controller))
    assert v.error is None
    assert v.attributes["haltwatch.approval.status"] == "approved"
    assert v.attributes["haltwatch.approval.id"] == "req-1"
    [create] = server.bodies("/v1/control/approvals")
    assert create["tool_name"] == "send_email" and create["input_fp"] == "fp"
    assert create["preview"] == {"to": "a@b.c"} and create["trace_id"] == TRACE
    assert len(create["call_key"]) == 36


def test_denied_and_expired(server: FakeServer, controller: Controller) -> None:
    server.set(
        approval_states=[server.approval("denied", reason="Denied by bob@example.com on Telegram")]
    )
    v = verdict(gate(controller))
    assert (
        isinstance(v.error, ToolDenied) and str(v.error) == "Denied by bob@example.com on Telegram"
    )
    assert v.attributes["haltwatch.approval.status"] == "denied"
    server.set(
        approval_states=[
            server.approval("expired", reason="No answer within 10 min; denied by Haltwatch")
        ]
    )
    v = verdict(gate(controller))
    assert str(v.error) == "No answer within 10 min; denied by Haltwatch"


def test_a_final_create_reply_needs_no_poll(server: FakeServer, controller: Controller) -> None:
    server.set(approval_create=server.approval("approved", id=None, rules_version=7))
    v = verdict(gate(controller))
    assert v.error is None
    assert not [p for p in server.paths() if p.startswith("/v1/control/approvals/")]


def test_unreachable_create_denies_even_fail_open(
    server: FakeServer, controller: Controller
) -> None:
    server.set(approvals_down=True)
    v = verdict(gate(controller))
    assert isinstance(v.error, ToolDenied)
    assert str(v.error) == "Haltwatch can't be reached; tools that need approval are denied"
    assert v.attributes["haltwatch.approval.status"] == "unreachable"


def test_busy_create_retries_once(server: FakeServer, controller: Controller) -> None:
    server.set(approval_busy=503)
    v = verdict(gate(controller))
    assert isinstance(v.error, ToolDenied)
    assert server.paths().count("/v1/control/approvals") == 2
    first, retry = server.bodies("/v1/control/approvals")
    assert first["call_key"] == retry["call_key"]


def test_the_local_deadline_denies_when_every_poll_fails(
    server: FakeServer, controller: Controller
) -> None:
    server.set(approval_create=server.approval("pending", expires_in_s=0))
    started = time.monotonic()

    def fail_polls() -> None:
        time.sleep(0.02)
        server.set(approvals_down=True)

    threading.Thread(target=fail_polls).start()
    v = verdict(gate(controller))
    assert str(v.error) == "No answer from Haltwatch before the approval timed out; denied"
    assert time.monotonic() - started < 2.0


def test_kill_while_waiting(server: FakeServer, controller: Controller) -> None:
    threading.Timer(0.05, lambda: server.set(status="killed")).start()
    v = verdict(gate(controller))
    assert isinstance(v.error, AgentKilled)


def test_approved_while_paused_holds_until_resume(
    server: FakeServer, controller: Controller
) -> None:
    server.set(status="paused", approval_states=[server.approval("approved")])
    controller.poll_once()
    threading.Timer(0.2, lambda: server.set(status="active")).start()
    started = time.monotonic()
    v = verdict(gate(controller))
    assert v.error is None and time.monotonic() - started >= 0.15


def test_rules_not_loaded(server: FakeServer) -> None:
    server.set(down=True)
    for mode, expect_error in (("fail_open", False), ("fail_closed", True)):
        control = Controller(server, lambda: "agent-1", poll_interval=5.0, failure_mode=mode)
        g = Gate(control, first_contact_wait=0.05)
        v = g.tool_rule("send_email", TRACE, "fp", dict)
        assert (v.error is not None) is expect_error
        if v.error is not None:
            assert isinstance(v.error, HaltwatchUnavailable)


def test_a_newer_rules_version_asks_for_a_refresh(
    server: FakeServer, controller: Controller
) -> None:
    server.set(
        approval_create=server.approval("approved", id=None, rules_version=9), rules_version=9
    )
    verdict(gate(controller))
    for _ in range(200):
        if controller.rules is not None and controller.rules.version == 9:
            break
        time.sleep(0.01)
    assert controller.rules is not None and controller.rules.version == 9


def test_async_wait_does_not_block_the_loop(server: FakeServer, controller: Controller) -> None:
    server.set(approval_states=[server.approval("pending")] * 5 + [server.approval("approved")])
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.005)

    async def main() -> None:
        task = asyncio.create_task(ticker())
        v = await gate(controller).atool_rule("send_email", TRACE, "fp", lambda: {})
        task.cancel()
        assert v.error is None

    asyncio.run(main())
    assert ticks >= 5


def test_a_stale_cache_follows_the_servers_answer(
    server: FakeServer, controller: Controller
) -> None:
    # The owner switched send_email to deny; the cache still says approve. The server's answer
    # decides this call even though the refresh it triggers brings back the old version.
    server.set(
        approval_create=server.approval(
            "denied",
            id=None,
            reason="Blocked by Haltwatch: the rule 'send_email' denies send_email",
            rules_version=9,
        )
    )
    v = verdict(gate(controller))
    assert str(v.error) == "Blocked by Haltwatch: the rule 'send_email' denies send_email"
    assert "haltwatch.approval.id" not in v.attributes
    assert not [p for p in server.paths() if p.startswith("/v1/control/approvals/")]


def test_a_busy_poll_waits_and_asks_again(server: FakeServer, controller: Controller) -> None:
    server.set(approval_states=[server.approval("approved")])
    g = gate(controller)
    real_call = controller.call
    answers = iter([503, 429])

    def flaky(path: str, payload: dict[str, object]):  # type: ignore[no-untyped-def]
        status = next(answers, None) if path.startswith("/v1/control/approvals/") else None
        if status is not None:
            return Reply(status, {"Retry-After": "0"}, b"{}")
        return real_call(path, payload)

    controller.call = flaky  # type: ignore[method-assign]
    v = verdict(g)
    assert v.error is None and v.attributes["haltwatch.approval.status"] == "approved"


def test_a_pending_reply_without_an_id_is_unusable(
    server: FakeServer, controller: Controller
) -> None:
    server.set(approval_create=server.approval("pending", id=None))
    v = verdict(gate(controller))
    assert str(v.error) == "Haltwatch can't be reached; tools that need approval are denied"


def test_a_401_while_waiting_ends_the_wait(server: FakeServer, controller: Controller) -> None:
    threading.Timer(0.05, lambda: server.set(unauthorized=True)).start()
    started = time.monotonic()
    v = verdict(gate(controller))
    assert isinstance(v.error, ToolDenied) and time.monotonic() - started < 1.0
    assert v.attributes["haltwatch.approval.status"] == "unreachable"


def test_async_kill_while_waiting(server: FakeServer, controller: Controller) -> None:
    threading.Timer(0.05, lambda: server.set(status="killed")).start()

    async def main() -> None:
        v = await gate(controller).atool_rule("send_email", TRACE, "fp", lambda: {})
        assert isinstance(v.error, AgentKilled)

    asyncio.run(main())


@pytest.fixture
def agent(server: FakeServer) -> Iterator[FakeServer]:
    haltwatch.init("mailer", api_key="hwk_test", transport=server, pause_timeout=1.0)
    api._gate = Gate(api._controller, approval_poll=0.01, approval_grace=0.1)  # type: ignore[arg-type]
    yield server
    haltwatch.shutdown(timeout=1.0)


def test_a_denied_tool_never_runs_and_leaves_an_error_span(agent: FakeServer) -> None:
    agent.set(
        approval_states=[agent.approval("denied", reason="Denied by bob@example.com on Telegram")]
    )
    ran = []

    @haltwatch.tool
    def send_email(to: str, api_key: str) -> None:
        ran.append(to)

    with haltwatch.run(), pytest.raises(ToolDenied, match="Denied by bob"):
        send_email("a@b.c", api_key="sk-1")
    assert ran == []
    haltwatch.flush(timeout=2.0)
    span = next(s for s in agent.spans() if s["name"] == "execute_tool send_email")
    assert span["attributes"]["haltwatch.approval.status"] == "denied"
    assert span["attributes"]["error.type"] == "ToolDenied"
    [create] = agent.bodies("/v1/control/approvals")
    assert create["preview"] == {"to": "a@b.c", "api_key": "••••••"}


def test_an_approved_tool_runs(agent: FakeServer) -> None:
    agent.set(approval_states=[agent.approval("approved")])

    @haltwatch.tool
    async def send_email(to: str) -> str:
        return f"sent to {to}"

    async def main() -> str:
        async with haltwatch.run():
            return await send_email("a@b.c")

    assert asyncio.run(main()) == "sent to a@b.c"


def test_a_server_side_kill_raises_agent_killed(server: FakeServer, controller: Controller) -> None:
    server.set(approval_states=[server.approval("denied", reason="Denied: the agent was killed")])
    v = verdict(gate(controller))
    assert isinstance(v.error, AgentKilled)
    assert str(v.error) == "Killed by Haltwatch while waiting for approval"
    assert v.attributes["haltwatch.approval.status"] == "denied"


def test_arguments_without_a_fingerprint_never_share_a_request(agent: FakeServer) -> None:
    agent.set(approval_states=[agent.approval("approved")])

    class Loud:
        def __repr__(self) -> str:
            raise RuntimeError("no repr")

    @haltwatch.tool
    def send_email(to: object) -> None:
        pass

    with haltwatch.run():
        send_email(Loud())
        send_email(Loud())
    first, second = agent.bodies("/v1/control/approvals")
    assert first["input_fp"] != second["input_fp"]
    assert "none" not in (first["input_fp"], second["input_fp"])
    assert len(first["input_fp"]) == 32


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ScriptedController:
    """Just enough of a Controller for ApprovalFlow; waiting advances the fake clock."""

    def __init__(self, clock: FakeClock, create_takes: float, poll_reply: Reply) -> None:
        self.clock = clock
        self.create_takes = create_takes
        self.poll_reply = poll_reply
        self.polls: list[float] = []
        self.rules = None
        self.disabled = False
        self.state = ControlState()

    def agent_id(self) -> str:
        return "agent-1"

    def request_rules_refresh(self) -> None:
        pass

    def wait_for_change(self, timeout: float) -> None:
        self.clock.now += timeout

    def call(self, path: str, payload: dict[str, object]) -> Reply:
        if path == "/v1/control/approvals":
            self.clock.now += self.create_takes
            body = {"id": "req-1", "status": "pending", "expires_in_s": 60, "rules_version": 1}
            return Reply(200, {}, json.dumps(body).encode())
        self.polls.append(self.clock.now)
        if len(self.polls) > 1000:
            raise RuntimeError("hot poll loop")
        return self.poll_reply


PENDING = Reply(200, {}, json.dumps({"id": "req-1", "status": "pending"}).encode())


def test_the_deadline_starts_at_the_create_reply() -> None:
    clock = FakeClock()
    control = ScriptedController(clock, create_takes=30.0, poll_reply=PENDING)
    flow = ApprovalFlow(control, poll=2.0, grace=10.0, clock=clock)  # type: ignore[arg-type]
    started = clock.now
    outcome = flow.run({"tool_name": "send_email"})
    assert outcome.status == "unreachable" and outcome.reason == TIMED_OUT
    # 30 s creating, then the full 60 s + 10 s grace from the reply
    assert clock.now - started == pytest.approx(100.0)
    assert outcome.wait_ms == 100_000


@pytest.mark.parametrize("retry_after", ["0", "nan", "inf", "-5"])
def test_a_busy_poll_never_polls_faster_than_the_floor(retry_after: str) -> None:
    clock = FakeClock()
    busy = Reply(429, {"Retry-After": retry_after}, b"{}")
    control = ScriptedController(clock, create_takes=0.0, poll_reply=busy)
    flow = ApprovalFlow(control, poll=2.0, grace=10.0, clock=clock)  # type: ignore[arg-type]
    outcome = flow.run({"tool_name": "send_email"})
    assert outcome.reason == TIMED_OUT
    gaps = [b - a for a, b in zip(control.polls, control.polls[1:], strict=False)]
    assert gaps and min(gaps) >= 0.5


def test_async_deadline_and_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    busy = Reply(503, {"Retry-After": "0"}, b"{}")
    control = ScriptedController(clock, create_takes=30.0, poll_reply=busy)
    flow = ApprovalFlow(control, poll=2.0, grace=10.0, clock=clock)  # type: ignore[arg-type]

    async def no_sleep(seconds: float) -> None:
        clock.now += seconds

    started = clock.now
    monkeypatch.setattr("haltwatch.approval.asyncio.sleep", no_sleep)
    outcome = asyncio.run(flow.arun({"tool_name": "send_email"}))
    assert outcome.reason == TIMED_OUT
    assert clock.now - started == pytest.approx(100.0)
    gaps = [b - a for a, b in zip(control.polls, control.polls[1:], strict=False)]
    assert min(gaps) >= 0.5


# --- the local failure-mode hint: assumed until the first successful poll -------------


def start_hinted(server: FakeServer, failure_mode: Any = None) -> None:
    haltwatch.init("mailer", api_key="hwk_test", transport=server, failure_mode=failure_mode)
    assert api._controller is not None
    api._gate = Gate(api._controller, first_contact_wait=0.05, approval_poll=0.01)


def send_email_tool(ran: list[str]):  # type: ignore[no-untyped-def]
    @haltwatch.tool
    def send_email(to: str) -> None:
        ran.append(to)

    return send_email


def test_a_fail_closed_hint_refuses_tools_while_haltwatch_is_down(server: FakeServer) -> None:
    server.set(down=True)
    start_hinted(server, "fail_closed")
    ran: list[str] = []
    try:
        with haltwatch.run(), pytest.raises(HaltwatchUnavailable, match=RULES_UNKNOWN):
            send_email_tool(ran)("a@b.c")
    finally:
        haltwatch.shutdown(timeout=0.1)  # Haltwatch is down: don't wait
    assert ran == []


def test_a_fail_closed_hint_refuses_an_async_tool_before_rules_load(server: FakeServer) -> None:
    server.set(down=True)
    start_hinted(server, "fail_closed")
    ran: list[str] = []

    @haltwatch.tool
    async def send_email(to: str) -> None:
        ran.append(to)

    async def main() -> None:
        with haltwatch.run():
            await send_email("a@b.c")

    try:
        with pytest.raises(HaltwatchUnavailable, match=RULES_UNKNOWN):
            asyncio.run(main())
    finally:
        haltwatch.shutdown(timeout=0.1)  # Haltwatch is down: don't wait
    assert ran == []


def test_the_hint_can_come_from_the_environment(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HALTWATCH_FAILURE_MODE", " Fail_Closed ")
    server.set(down=True)
    start_hinted(server)
    ran: list[str] = []
    try:
        with haltwatch.run(), pytest.raises(HaltwatchUnavailable, match=RULES_UNKNOWN):
            send_email_tool(ran)("a@b.c")
    finally:
        haltwatch.shutdown(timeout=0.1)  # Haltwatch is down: don't wait
    assert ran == []


@pytest.mark.parametrize("hint", [None, "fail_open", "sometimes"])
def test_without_a_fail_closed_hint_tools_run_while_haltwatch_is_down(
    server: FakeServer, hint: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    server.set(down=True)
    start_hinted(server, hint)
    ran: list[str] = []
    try:
        with haltwatch.run():
            send_email_tool(ran)("a@b.c")
    finally:
        haltwatch.shutdown(timeout=0.1)  # Haltwatch is down: don't wait
    assert ran == ["a@b.c"]
    warned = "failure_mode must be 'fail_open' or 'fail_closed'" in caplog.text
    assert warned is (hint == "sometimes")


def test_the_dashboard_wins_over_a_fail_closed_hint(server: FakeServer) -> None:
    start_hinted(server, "fail_closed")  # the server says fail_open
    ran: list[str] = []
    try:
        assert api._controller is not None and api._controller.wait_first_contact(2.0)
        assert api._controller.state.failure_mode == "fail_open"

        @haltwatch.tool
        def read_file(path: str) -> None:  # no rule matches
            ran.append(path)

        with haltwatch.run():
            read_file("notes.txt")
    finally:
        haltwatch.shutdown(timeout=1.0)
    assert ran == ["notes.txt"]


def test_the_dashboard_wins_over_a_fail_open_hint(server: FakeServer) -> None:
    now = [0.0]
    server.set(failure_mode="fail_closed")
    control = Controller(server, lambda: "agent-1", clock=lambda: now[0], failure_mode="fail_open")
    control.poll_once()
    assert control.state.failure_mode == "fail_closed"
    now[0] = 16.0  # contact is stale: the dashboard's fail-closed refuses
    with pytest.raises(HaltwatchUnavailable):
        Gate(control, first_contact_wait=0.0, clock=lambda: now[0]).check("tool")


def test_a_fail_closed_hint_leaves_runs_and_model_calls_alone(server: FakeServer) -> None:
    server.set(down=True)
    control = Controller(server, lambda: "agent-1", failure_mode="fail_closed")
    g = Gate(control, first_contact_wait=0.05)
    assert g.check("run") is None
    assert g.check("model", TRACE, "gpt-4o") is None  # as without tool rules: carries on unleased
    assert g.check("tool") is None  # kill and pause know nothing yet
    v = g.tool_rule("read_file", TRACE, "fp", dict)  # only the rules step refuses
    assert isinstance(v.error, HaltwatchUnavailable) and str(v.error) == RULES_UNKNOWN


def boom(*args: object, **kwargs: object) -> None:
    raise RuntimeError("bug in the approval flow")


def test_an_internal_error_after_an_approve_rule_denies(
    server: FakeServer, controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = gate(controller)
    monkeypatch.setattr(g._approvals, "run", boom)
    v = verdict(g)
    assert isinstance(v.error, ToolDenied) and str(v.error) == SAFE_DENY
    assert v.attributes == {
        "haltwatch.rule.action": "approve",
        "haltwatch.rule.pattern": "send_email",
    }


def test_a_raising_preview_denies(server: FakeServer, controller: Controller) -> None:
    def preview() -> dict[str, object]:
        raise RuntimeError("bad preview")

    v = gate(controller).tool_rule("send_email", TRACE, "fp", preview)
    assert isinstance(v.error, ToolDenied) and str(v.error) == SAFE_DENY


def test_an_internal_error_in_the_check_after_approval_denies(
    server: FakeServer, controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.set(approval_states=[server.approval("approved")])
    g = gate(controller)
    monkeypatch.setattr(g, "check", boom)
    v = verdict(g)
    assert isinstance(v.error, ToolDenied) and str(v.error) == SAFE_DENY


def test_async_internal_error_after_a_rule_denies(
    server: FakeServer, controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    g = gate(controller)

    async def aboom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(g._approvals, "arun", aboom)
    v = asyncio.run(g.atool_rule("send_email", TRACE, "fp", lambda: {}))
    assert isinstance(v.error, ToolDenied) and str(v.error) == SAFE_DENY


def test_a_plain_tool_is_denied_not_run_after_an_internal_error(
    agent: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    @haltwatch.tool
    def send_email(to: str) -> None:
        ran.append(to)

    monkeypatch.setattr(api._gate._approvals, "run", boom)  # type: ignore[union-attr]
    before = haltwatch.stats()["internal_errors"]
    with haltwatch.run(), pytest.raises(ToolDenied, match="denied to be safe"):
        send_email("a@b.c")
    assert ran == []
    assert haltwatch.stats()["internal_errors"] > before


def test_an_error_before_a_rule_matched_still_lets_the_tool_run(
    agent: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    @haltwatch.tool
    def send_email(to: str) -> None:
        ran.append(to)

    monkeypatch.setattr(api._gate, "_rule_step", boom)
    with haltwatch.run():
        send_email("a@b.c")
    assert ran == ["a@b.c"]


# --- an error escaping the rule check follows the failure mode -----------------


def _break(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    async def abroken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(api._gate, name, abroken if name.startswith("a") else broken)


def test_a_broken_gate_denies_tools_when_fail_closed(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.set(failure_mode="fail_closed")
    haltwatch.init("mailer", api_key="hwk_test", transport=server)
    assert api._controller is not None and api._controller.wait_first_contact(2.0)
    _break(monkeypatch, "tool_rule")
    ran: list[str] = []
    before = haltwatch.stats()["internal_errors"]
    try:
        with haltwatch.run(), pytest.raises(ToolDenied) as denied:
            send_email_tool(ran)("a@b.c")
    finally:
        haltwatch.shutdown(timeout=1.0)
    assert str(denied.value) == SAFE_DENY
    assert ran == []
    assert haltwatch.stats()["internal_errors"] == before + 1


def test_a_broken_async_gate_denies_tools_when_fail_closed(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.set(failure_mode="fail_closed")
    haltwatch.init("mailer", api_key="hwk_test", transport=server)
    assert api._controller is not None and api._controller.wait_first_contact(2.0)
    _break(monkeypatch, "atool_rule")
    ran: list[str] = []
    before = haltwatch.stats()["internal_errors"]

    @haltwatch.tool
    async def send_email(to: str) -> None:
        ran.append(to)

    async def main() -> None:
        async with haltwatch.run():
            await send_email("a@b.c")

    try:
        with pytest.raises(ToolDenied, match=SAFE_DENY):
            asyncio.run(main())
    finally:
        haltwatch.shutdown(timeout=1.0)
    assert ran == []
    assert haltwatch.stats()["internal_errors"] == before + 1


def test_a_broken_gate_denies_tools_under_a_fail_closed_hint(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.set(down=True)
    start_hinted(server, "fail_closed")
    _break(monkeypatch, "tool_rule")
    ran: list[str] = []
    try:
        with haltwatch.run(), pytest.raises(ToolDenied, match=SAFE_DENY):
            send_email_tool(ran)("a@b.c")
    finally:
        haltwatch.shutdown(timeout=0.1)  # Haltwatch is down: don't wait
    assert ran == []
