import json
import threading
from pathlib import Path

import pytest

from haltwatch.control import Controller
from haltwatch.rules import Rule, Rules, match_rule, parse_rules
from sdk_fakes import FakeServer

HERE = Path(__file__).resolve().parent
CASES_FILE = HERE / "data" / "tool_rule_cases.json"
SERVER_CASES_FILE = HERE.parents[2] / "apps" / "server" / "tests" / "data" / "tool_rule_cases.json"
CASES = json.loads(CASES_FILE.read_text())


def test_the_case_table_matches_the_servers_copy() -> None:
    assert CASES_FILE.read_bytes() == SERVER_CASES_FILE.read_bytes()


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_match_rule_cases(case: dict[str, object]) -> None:
    assert match_rule(case["tool"], case["patterns"]) == case["expect"]  # type: ignore[arg-type]


def test_parse_rules() -> None:
    rules = parse_rules(
        {"version": 3, "rules": [{"pattern": "send_*", "action": "approve", "timeout_s": 120}]}
    )
    assert rules == Rules(3, (Rule("send_*", "approve", 120),))
    assert rules is not None and rules.match("send_sms") == Rule("send_*", "approve", 120)
    assert rules.match("read") is None
    for bad in (
        None,
        [],
        {"version": "x", "rules": []},
        {"version": 1, "rules": [{"pattern": 1}]},
        {"version": 1, "rules": [{"pattern": "a", "action": "maybe", "timeout_s": 60}]},
    ):
        assert parse_rules(bad) is None


def _controller(server: FakeServer) -> Controller:
    return Controller(server, lambda: "agent-1", poll_interval=0.02, hold_poll_interval=0.01)


def test_rules_load_with_the_first_contact() -> None:
    server = FakeServer()
    server.set(
        rules_version=2, rules=[{"pattern": "send_email", "action": "deny", "timeout_s": 600}]
    )
    control = _controller(server)
    control.start()
    try:
        assert control.wait_first_contact(2.0)
        assert control.rules == Rules(2, (Rule("send_email", "deny", 600),))
    finally:
        control.stop()


def test_version_zero_means_loaded_with_no_rules() -> None:
    server = FakeServer()
    control = _controller(server)
    assert control.rules is None
    control.poll_once()
    assert control.rules == Rules(0, ())
    assert "/v1/control/rules" not in server.paths()


def test_a_new_version_is_fetched_once() -> None:
    server = FakeServer()
    control = _controller(server)
    control.poll_once()
    server.set(rules_version=1, rules=[{"pattern": "*", "action": "deny", "timeout_s": 600}])
    control.poll_once()
    control.poll_once()
    assert server.paths().count("/v1/control/rules") == 1
    assert control.rules is not None and control.rules.version == 1


def test_a_failed_fetch_keeps_the_old_rules() -> None:
    server = FakeServer()
    control = _controller(server)
    control.poll_once()
    server.set(rules_version=5, rules=[{"pattern": 3}])  # malformed: parse fails
    control.poll_once()
    assert control.rules == Rules(0, ())


def test_call_does_not_back_off_the_control_thread() -> None:
    server = FakeServer()
    control = _controller(server)
    server.set(approval_busy=429)
    reply = control.call("/v1/control/approvals", {"agent_id": "agent-1"})
    assert reply is not None and reply.status == 429
    server.set(approval_busy=None)
    assert control.poll_once()  # not backing off


def test_refresh_request_wakes_the_loop() -> None:
    server = FakeServer()
    control = Controller(server, lambda: "agent-1", poll_interval=30.0)
    control.start()
    try:
        assert control.wait_first_contact(2.0)
        server.set(rules_version=1, rules=[])
        done = threading.Event()
        threading.Thread(target=lambda: (control.request_rules_refresh(), done.set())).start()
        assert done.wait(1.0)
        for _ in range(100):
            if control.rules is not None and control.rules.version == 1:
                break
            threading.Event().wait(0.01)
        assert control.rules is not None and control.rules.version == 1
    finally:
        control.stop()
