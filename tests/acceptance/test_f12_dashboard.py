"""F12: agent list with live status, run timeline, cost views and incidents; one command
starts Haltwatch plus demo agents, including one that loops on purpose.

The "one command": fresh_install.py ran `./demo.sh up --build --all --yes` (its exit
code and time are in the report's header); here the stack it started is checked. The rest is
the Playwright spec apps/dashboard/e2e-demo/demo.spec.ts, run with playwright.demo.config.ts
against the stack's URL, signed in with the login file: one row per test.
"""

import json
from typing import Any

import pytest

from conftest import Dashboard, Rows, RunPlaywright
from stack import Stack

pytestmark = pytest.mark.acceptance
ID = "F12"
SPEC = "e2e-demo/demo.spec.ts"
# The demo's services (deploy/demo/compose.yaml with --all) that keep running.
LONG_RUNNING = (
    "postgres", "api", "worker", "support-langgraph", "support-pydantic", "support-claude",
    "support-crewai", "mailer-openai", "budget-adk",
)  # fmt: skip
ROWS = {
    "the agent list shows the demo agents, and a status change arrives live": (
        "Agents page (Playwright): the demo agents are listed with the Live stream on; "
        "pausing support-pydantic through page.request shows Paused in its row "
        "without a reload (the list doesn't poll), and the resume clears it"
    ),
    "a run timeline shows a demo run's spans": (
        "Run page (Playwright): a support-langgraph run's span timeline shows its model "
        "(chat …) and tool (execute_tool …) spans"
    ),
    "the cost view shows the demo agents' costs": (
        "Costs page (Playwright): the agent table has support-langgraph and dollar amounts"
    ),
    "the incidents page shows the looper's loop incident": (
        "Incidents page (Playwright): the looper's 'Loop: search called N times' incident is "
        "listed and opens with its Repeated calls table"
    ),
}


def test_f12_one_command_and_the_dashboard(
    stack: Stack,
    dashboard: Dashboard,
    rows: Rows,
    run_playwright: RunPlaywright,
) -> None:
    how = (
        "One command (./demo.sh up --build --all --yes) started Haltwatch and the demo "
        "agents, including the looper, which loops on purpose"
    )
    with rows.row(ID, how) as c:
        done = stack.run_compose("ps", "--format", "json", timeout=60)
        listed: list[dict[str, Any]] = [
            json.loads(line) for line in done.stdout.splitlines() if line.strip()
        ]
        running = {s["Service"] for s in listed if s.get("State") == "running"}
        missing = [s for s in LONG_RUNNING if s not in running]
        looper = dashboard.agent("looper")
        assert looper is not None, "no looper agent"
        loops = dashboard.incidents(looper["id"], "loop_detected")
        c.evidence = (
            f"{len(running)} services running ({', '.join(sorted(running))}); looper "
            f"{looper['status']} (cause {looper['status_cause']}) with {len(loops)} loop "
            "incident(s); demo.sh's exit code and time are in the header"
        )
        assert not missing, f"not running: {missing}"
        assert loops, "the looper has no loop incident"

    played = run_playwright(SPEC)
    for title, how in ROWS.items():
        with rows.row(ID, how) as c:
            test = played.test(title)
            assert test is not None, (
                f"Playwright didn't run {title!r} (exit {played.code}): {played.output}"
            )
            c.evidence = f"{SPEC}: {test.title!r} {test.status} in {test.duration_ms / 1000:.1f} s"
            assert test.status == "passed", test.error or test.status
    rows.assert_all_passed()
