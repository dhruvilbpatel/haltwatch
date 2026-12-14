"""F9: the same tool called with the same input 5 times in one run (configurable) raises an
incident and pauses the agent.

- The demo's `looper` (threshold 5, the default; `--sleep 7` between calls): the incident
  opens after the 5th identical call, the agent is paused, and the 6th call is held: the run
  has 5 tool spans and the looper's log has no "call 6 done".
- A new agent with its loop threshold set to 3 in the dashboard API runs the same script with
  `--sleep 6`: it pauses after its 3rd call, holds the 4th until its pause timeout, and exits.

A pause takes effect at the SDK's next control poll (every 5 s), so the sleeps are longer
than that, by design. The new agent starts first, so its wait overlaps the looper's check.
"""

import secrets
import time
from typing import Any

import pytest

from conftest import Dashboard, LiveSample, Rows, StartSample, at, wait_for
from stack import Stack

pytestmark = pytest.mark.acceptance
ID = "F9"
LOOPER = "plain_python:looper"
SETTLE_S = 15  # after the incident: longer than the sleep between calls plus a control poll
HOLD_S = 30  # the threshold-3 agent's pause timeout


def tool_spans(dash: Dashboard, run_id: str) -> list[dict[str, Any]]:
    return [s for s in dash.run(run_id)["spans"] if s["kind"] == "tool"]


def settle(incident: dict[str, Any]) -> None:
    """Wait until SETTLE_S has passed since the incident opened (server time)."""
    age = time.time() - at(incident["opened_at"]).timestamp()
    if age < SETTLE_S:
        time.sleep(SETTLE_S - age)


def test_f9_identical_calls_raise_a_loop_incident_and_pause_the_agent(
    stack: Stack, dashboard: Dashboard, start_sample: StartSample, rows: Rows
) -> None:
    name = f"f9-loop3-{secrets.token_hex(2)}"
    agent3 = dashboard.register(name)
    dashboard.patch(f"/agents/{agent3}/health", {"loop_threshold": 3})
    live: LiveSample = start_sample(
        LOOPER, "--", "--agent", name, "--sleep", "6", "--calls", "10",
        "--pause-timeout", str(HOLD_S),
    )  # fmt: skip

    how = (
        "looper (threshold 5): the loop incident opens after the 5th identical call, the "
        "agent is paused, and the 6th call is held"
    )
    with rows.row(ID, how) as c:
        looper = wait_for(lambda: dashboard.agent("looper"), 60, 1, "the looper agent")
        incident = wait_for(
            lambda: dashboard.incidents(looper["id"], "loop_detected"), 180, 1, "the incident"
        )[-1]
        details = dashboard.incident(incident["id"])["details"]
        settle(incident)
        looper = dashboard.agent_by_id(looper["id"])
        spans = tool_spans(dashboard, details["run_id"])
        log = stack.run_compose("logs", "--no-color", "looper", timeout=60).stdout
        calls = [line for line in log.splitlines() if " done" in line and "call " in line]
        last = calls[-1].split("|")[-1].strip() if calls else "none"
        held = next((ln for ln in log.splitlines() if "pause_timeout" in ln), None)
        c.evidence = (
            f"incident {incident['id']} {incident['summary']!r} (count {details['count']}, "
            f"threshold {details['threshold']}), opened {at(incident['opened_at']):%H:%M:%S} "
            f"UTC; looper {looper['status']} (cause {looper['status_cause']}); its run "
            f"{details['run_id']} has {len(spans)} tool spans {SETTLE_S}+ s later; last log "
            f"line of a call: {last!r}; "
            + ("still holding the 6th call" if held is None else "held until its pause timeout")
        )
        assert details["count"] == 5 and details["threshold"] == 5, details
        assert looper["status"] == "paused" and looper["status_cause"] == "loop", looper
        assert len(spans) == 5, f"{len(spans)} tool spans"
        assert any("call 5 done" in line for line in calls), "no 5th call in the log"
        assert not any("call 6 done" in line for line in calls), "the 6th call ran"

    how = (
        "A new agent with loop_threshold 3 (set in the dashboard API) and --sleep 6 pauses "
        "after its 3rd identical call; its 4th call is held"
    )
    with rows.row(ID, how) as c:
        incident = wait_for(
            lambda: dashboard.incidents(agent3, "loop_detected"), 90, 1, f"{name}'s incident"
        )[-1]
        details = dashboard.incident(incident["id"])["details"]
        status = dashboard.agent_by_id(agent3)
        code = live.wait(HOLD_S + 60)
        spans = tool_spans(dashboard, details["run_id"])
        stopped = live.line("stopped:")
        c.evidence = (
            f"{name}: incident {incident['id']} (count {details['count']}, threshold "
            f"{details['threshold']}); agent {status['status']} (cause {status['status_cause']}); "
            f"{len(spans)} tool spans; output: {live.output(6)!r}; exit {code}"
        )
        assert details["count"] == 3 and details["threshold"] == 3, details
        assert status["status"] == "paused" and status["status_cause"] == "loop", status
        assert len(spans) == 3, f"{len(spans)} tool spans"
        assert live.line("call 3 done") is not None, "no 3rd call"
        assert live.line("call 4 done") is None, "the 4th call ran"
        assert code == 3 and stopped is not None and "pause_timeout" in stopped.text, code

    rows.assert_all_passed()
