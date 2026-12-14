"""F7: budgets per run, day and month; when a call would exceed one, the call is blocked and
the agent is paused; the owner is told why.

A run budget stops only the run, and the agent stays active (a deliberate decision; the
controller's ruling on this row): its message offers Pause rather than Resume and Kill.

One new agent per period, each with its budget made first in the dashboard API, runs the
LangGraph sample's `budget` scenario (it keeps calling the model until it is stopped). The
three run side by side. Each period gets two rows: the stop and the incident, then the
agent's status and the fake Telegram message.
"""

import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest

from conftest import Dashboard, FakeTelegram, Rows, RunSample, buttons, wait_for

pytestmark = pytest.mark.acceptance
ID = "F7"
LIMIT = "1.00"  # in the workspace's currency; LangGraph's fake calls cost about 0.29 INR each
ACTION = {"run": "stop_run", "day": "pause", "month": "pause"}  # run allows stop_run or alert
# What each period does once exhausted: the agent's status, and the buttons its message offers.
# A run budget stops only the run; the agent stays active (by design), so its message
# offers Pause. Day and month budgets here pause the agent: Resume and Kill.
AGENT_AFTER = {"run": "active", "day": "paused", "month": "paused"}
BUTTONS = {"run": {"Pause"}, "day": {"Resume", "Kill"}, "month": {"Resume", "Kill"}}
SPENT = re.compile(r"Spent ([\d.,]+) of ([\d.,]+) ([A-Z]{3})")


@dataclass
class Outcome:
    agent: str
    budget: dict[str, Any]
    code: int
    stopped: str
    incident: dict[str, Any]
    detail: dict[str, Any]
    status: dict[str, Any]
    run: dict[str, Any]
    message: dict[str, Any] | None


def run_period(
    period: str, suffix: str, dash: Dashboard, tg: FakeTelegram, run_sample: RunSample
) -> Outcome:
    agent = f"f7-{period}-{suffix}"
    agent_id = dash.register(agent)
    body = {"agent_id": agent_id, "period": period, "limit": LIMIT}
    budget = dash.post("/budgets", body | {"action_on_exceed": ACTION[period]})
    done = run_sample(
        "langgraph", "--", "--scenario", "budget", "--agent", agent, "--pause-timeout", "5",
        timeout=240,
    )  # fmt: skip
    stopped = next((s for s in done.stdout.splitlines() if s.startswith("stopped:")), "")
    incident = wait_for(
        lambda: dash.incidents(agent_id, "budget_exceeded"), 30, 0.5, f"{agent}'s incident"
    )[0]
    detail = dash.incident(incident["id"])

    def offers(message: dict[str, Any]) -> bool:
        return BUTTONS[period] <= set(buttons(message))

    message: dict[str, Any] | None
    try:
        message = tg.wait_message(incident["id"], 30, offers)
    except TimeoutError:
        message = tg.find(incident["id"])  # recorded as it is: the row says what's missing
    return Outcome(
        agent, budget, done.returncode, stopped, incident, detail, dash.agent_by_id(agent_id),
        dash.runs(agent_id)[0], message,
    )  # fmt: skip


def test_f7_run_day_and_month_budgets_block_the_call_pause_and_tell_the_owner(
    dashboard: Dashboard, fake_tg: FakeTelegram, run_sample: RunSample, rows: Rows
) -> None:
    suffix = secrets.token_hex(2)
    periods = ("run", "day", "month")
    with ThreadPoolExecutor(max_workers=len(periods)) as pool:
        futures = {
            p: pool.submit(run_period, p, suffix, dashboard, fake_tg, run_sample) for p in periods
        }
    for period in periods:
        how = (
            f"{period} budget ({LIMIT} INR, {ACTION[period]}): the blocked call raises the "
            "budget stop in the agent, and the incident says which budget"
        )
        with rows.row(ID, how) as c:
            out = futures[period].result()
            budget, detail = out.budget, out.detail
            assert out.code == 3, f"exit {out.code}"
            assert "budget" in out.stopped.lower(), f"stop line {out.stopped!r}"
            assert detail["budget"] is not None and detail["budget"]["id"] == budget["id"]
            assert detail["budget"]["period"] == period
            assert out.incident["severity"] == "critical", out.incident["severity"]
            c.evidence = (
                f"{out.agent}: exit 3, {out.stopped!r}; incident {out.incident['id']} "
                f"{out.incident['summary']!r}, budget {budget['id']} ({period}, "
                f"{budget['limit']} {budget['currency']}), action {out.incident['action_taken']!r}"
            )

        if period == "run":
            how = (
                "run budget: stops the run only (by design): the run is stopped, the "
                "agent stays active, and the fake Telegram message has the spend, the budget, "
                "and the Pause button"
            )
        else:
            how = (
                f"{period} budget: the agent's status is paused, and the fake Telegram message "
                "has the spend, the budget, and the Resume and Kill buttons"
            )
        with rows.row(ID, how) as c:
            out = futures[period].result()
            text = out.message["text"] if out.message else ""
            labels = sorted(buttons(out.message)) if out.message else []
            spent = SPENT.search(text)
            c.evidence = (
                f"{out.agent}: run {out.run['id']} {out.run['status']} "
                f"({out.run['error_summary']!r}); agent {out.status['status']} "
                f"(cause {out.status['status_cause']}); "
                f"Telegram message {out.message['message_id'] if out.message else None}: "
                f"{spent.group(0) if spent else 'no spend line'!r}, buttons {labels}"
            )
            assert out.message is not None, "no Telegram message names the incident"
            assert spent is not None, f"no 'Spent X of Y' line in {text!r}"
            assert Decimal(spent.group(1).replace(",", "")) > 0, "the spend is zero"
            assert Decimal(spent.group(2).replace(",", "")) == Decimal(LIMIT)
            assert out.status["status"] == AGENT_AFTER[period], f"the agent is {out.status}"
            assert BUTTONS[period] <= set(labels), f"buttons {labels}"
            if period == "run":
                assert out.run["status"] == "stopped", f"the run is {out.run['status']}"
    rows.assert_all_passed()
