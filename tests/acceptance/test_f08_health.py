"""F8: heartbeats, a missed-schedule check for scheduled agents, and a stuck-run check; each
raises an incident within 2 minutes.

The demo's own agents, started by `./demo.sh up`:
- `heartbeat-dead`: always-on with `dead_after_s` 60, it only checks in (the SDK's control
  poll, every 5 s) and is killed by the runner after 60 s. Measured from its last check-in
  (the incident's `last_seen_at`, which the poll sets) to the incident's `opened_at`; at most
  `dead_after_s` + 120 s. Recorded against both readings of the target too.
- `stuck`: one call, then silence, with `stuck_after_min` 2. From reaching the threshold
  (last activity + 2 min) to the incident; at most 120 s.
- `nightly-report`: scheduled, never runs. The acceptance overlay's seed gives it `* * * * *`
  with 1 min grace. From slot + grace to the incident; at most 120 s.

All times are the server's own timestamps. The checks wait for an incident that hasn't
opened yet (on a stack only a few minutes old, the dead one may still be coming).
"""

from datetime import timedelta
from typing import Any

import pytest

from conftest import Dashboard, Rows, at, wait_for

pytestmark = pytest.mark.acceptance
ID = "F8"
WITHIN_S = 120
CONTROL_POLL_S = 5  # the SDK's control poll is its heartbeat
WAIT_S = 420  # long enough for each first incident on a stack started moments ago


def first_incident(dash: Dashboard, name: str, kind: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The demo agent's first incident of this type (waiting for it), and the agent as it
    is once the incident is open."""
    found = wait_for(lambda: dash.agent(name), 60, 1, f"agent {name}")
    incidents = wait_for(lambda: dash.incidents(found["id"], kind), WAIT_S, 2, f"{name}'s {kind}")
    return dash.incident(incidents[-1]["id"]), dash.agent_by_id(found["id"])


def test_f8_dead_stuck_and_missed_schedule_incidents_within_two_minutes(
    dashboard: Dashboard, rows: Rows
) -> None:
    how = (
        "heartbeat-dead (dead_after_s 60, killed after 60 s): from its last check-in to the "
        f"agent_dead incident's opened_at, at most dead_after_s + {WITHIN_S} s"
    )
    dead_s: float | None = None
    dead_after_s = 60
    with rows.row(ID, how) as c:
        detail, agent = first_incident(dashboard, "heartbeat-dead", "agent_dead")
        incident, details = detail["incident"], detail["details"]
        dead_after_s = int(details["dead_after_s"])
        last_seen = at(details["last_seen_at"])
        dead_s = (at(incident["opened_at"]) - last_seen).total_seconds()
        c.evidence = (
            f"incident {incident['id']}: last check-in {last_seen:%H:%M:%S.%f} UTC, opened "
            f"{at(incident['opened_at']):%H:%M:%S.%f} UTC: {dead_s:.1f} s (limit "
            f"{dead_after_s} + {WITHIN_S} = {dead_after_s + WITHIN_S} s; dead_after_s alone "
            f"is {dead_after_s} s); the agent's health is now {agent['health']}"
        )
        assert dead_s <= dead_after_s + WITHIN_S, f"{dead_s:.1f} s"

    how = (
        "Dead-agent detection against both readings of the target '2× the heartbeat "
        f"interval + 15 s' (the heartbeat is the {CONTROL_POLL_S} s control poll) and "
        "'dead_after_s + 45 s'"
    )
    with rows.row(ID, how) as c:
        c.result = "measured"
        assert dead_s is not None, "no dead time was measured"
        doc08 = 2 * CONTROL_POLL_S + 15
        reworded = dead_after_s + 45
        c.evidence = (
            f"measured {dead_s:.1f} s from the last check-in to the incident. The target "
            f"(2 × {CONTROL_POLL_S} + 15 = {doc08} s): {'met' if dead_s <= doc08 else 'not met'}"
            f". dead_after_s + 45 = {reworded} s: {'met' if dead_s <= reworded else 'not met'}. "
            f"The readings {'agree' if (dead_s <= doc08) == (dead_s <= reworded) else 'disagree'}"
        )

    how = (
        "stuck (stuck_after_min 2): from reaching the threshold (last activity + 2 min) to "
        f"the run_stuck incident's opened_at, at most {WITHIN_S} s"
    )
    with rows.row(ID, how) as c:
        detail, _ = first_incident(dashboard, "stuck", "run_stuck")
        incident, details = detail["incident"], detail["details"]
        limit_min = int(details["stuck_after_min"])
        reached = at(details["last_activity_at"]) + timedelta(minutes=limit_min)
        late = (at(incident["opened_at"]) - reached).total_seconds()
        c.evidence = (
            f"incident {incident['id']} for run {details['run_id']}: last activity "
            f"{at(details['last_activity_at']):%H:%M:%S} UTC + {limit_min} min = "
            f"{reached:%H:%M:%S} UTC; opened {at(incident['opened_at']):%H:%M:%S} UTC: "
            f"{late:.1f} s after the threshold (limit {WITHIN_S} s)"
        )
        assert 0 <= late <= WITHIN_S, f"{late:.1f} s"

    how = (
        "nightly-report (the overlay's `* * * * *`, 1 min grace): from slot + grace to the "
        f"schedule_missed incident's opened_at, at most {WITHIN_S} s"
    )
    with rows.row(ID, how) as c:
        detail, agent = first_incident(dashboard, "nightly-report", "schedule_missed")
        incident, details = detail["incident"], detail["details"]
        settings = agent["health_settings"]
        grace = int(settings["schedule_grace_min"])
        assert settings["schedule"] == "* * * * *", f"schedule {settings['schedule']!r}"
        missed_at = at(details["due_at"]) + timedelta(minutes=grace)
        late = (at(incident["opened_at"]) - missed_at).total_seconds()
        c.evidence = (
            f"incident {incident['id']}: slot {at(details['due_at']):%H:%M:%S} UTC + {grace} min "
            f"grace = {missed_at:%H:%M:%S} UTC; opened {at(incident['opened_at']):%H:%M:%S} UTC: "
            f"{late:.1f} s later (limit {WITHIN_S} s); schedule {settings['schedule']!r}"
        )
        assert 0 <= late <= WITHIN_S, f"{late:.1f} s"

    rows.assert_all_passed()
