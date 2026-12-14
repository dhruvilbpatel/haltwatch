import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import BudgetUsage, Notification, Workspace
from haltwatch_server.notify.render import (
    RESUME_WARNING,
    AgentState,
    IncidentView,
    actions_for,
    content_hash,
    draft_incident,
    load_view,
    resume_needs_confirm,
    with_tokens,
)
from haltwatch_server.policy.incidents import open_incident
from helpers import make_agent, make_budget, make_channel

NOW = datetime(2026, 10, 11, 8, 30, tzinfo=UTC)  # 14:00 in Asia/Kolkata


def view(**changes: Any) -> IncidentView:
    base = IncidentView(
        incident_id=uuid.UUID(int=1),
        workspace_id=uuid.UUID(int=2),
        type="budget_exceeded",
        severity="critical",
        status="open",
        summary="Daily agent budget ₹200.00 exhausted",
        details={
            "limit": "200.00",
            "spent": "201.40",
            "currency": "INR",
            "rate_per_usd": "83.20",
            "rate_source": "ecb",
            "period_end": "2026-10-11T18:30:00+00:00",
        },
        dedupe_key="budget:x:1",
        workspace_name="Production",
        time_zone="Asia/Kolkata",
        currency="INR",
        agent=AgentState(uuid.UUID(int=3), "spender", "paused", "budget", "sdk"),
        acknowledged_by=None,
        resolved_message=None,
        last_person_action=None,
        pending_confirm=None,
        public_url=None,
    )
    return replace(base, **changes)


def agent(status: str, connection: str = "sdk", cause: str | None = None) -> AgentState:
    return AgentState(uuid.UUID(int=3), "spender", status, cause, connection)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, [["resume", "kill"]]),
        ({"agent": agent("killed")}, []),
        ({"agent": agent("active")}, [["pause"]]),
        ({"severity": "warning", "agent": agent("active")}, [["pause", "acknowledge"]]),
        ({"severity": "warning", "agent": agent("paused")}, [["resume", "acknowledge"]]),
        (
            {"severity": "info", "dedupe_key": "budget_soft:x", "agent": agent("active")},
            [["pause", "acknowledge"]],
        ),
        ({"type": "loop_detected", "agent": agent("paused", cause="loop")}, [["resume", "kill"]]),
        ({"type": "loop_detected", "agent": agent("active")}, [["kill"]]),
        (
            {"type": "run_stuck", "severity": "warning", "agent": agent("active")},
            [["kill", "acknowledge"]],
        ),
        ({"type": "run_stuck", "agent": agent("killed")}, [["acknowledge"]]),
        ({"type": "agent_dead"}, [["acknowledge"]]),
        ({"type": "schedule_missed", "severity": "warning"}, [["acknowledge"]]),
        ({"type": "other"}, [["acknowledge"]]),
        ({"type": "loop_detected", "agent": agent("paused", "otel")}, [["acknowledge"]]),
        ({"type": "loop_detected", "agent": agent("archived")}, [["acknowledge"]]),
        ({"agent": None}, [["acknowledge"]]),  # a workspace budget incident
        ({"status": "acknowledged", "type": "agent_dead"}, []),
        ({"status": "resolved"}, []),
        ({"pending_confirm": "kill"}, [["kill_confirm", "cancel"]]),
        ({"pending_confirm": "resume"}, [["resume_confirm", "cancel"]]),
    ],
)
def test_button_matrix(changes: dict[str, Any], expected: list[list[str]]) -> None:
    assert actions_for(view(**changes)) == expected


def test_budget_message() -> None:
    msg = draft_incident(view(), NOW)
    assert (msg.severity, msg.title) == ("critical", "Budget exceeded")
    assert msg.lines[0] == "spender · Production"
    assert "Daily agent budget ₹200.00 exhausted" in msg.lines
    assert "Spent 201.40 of 200.00 INR" in msg.lines
    assert "Rate 1 USD = 83.20 INR (ecb)" in msg.lines
    assert "Resets at 00:00 IST" in msg.lines
    assert "Agent paused by Haltwatch" in msg.lines
    assert (
        msg.path
        == "/w/00000000-0000-0000-0000-000000000002/incidents/00000000-0000-0000-0000-000000000001"
    )
    assert [[a.label for a in row] for row in msg.actions] == [["Resume", "Kill"]]


def test_public_url_becomes_a_link() -> None:
    msg = draft_incident(view(public_url="https://haltwatch.example/"), NOW)
    assert msg.link is not None
    assert msg.link.url.startswith("https://haltwatch.example/w/")
    assert msg.path is None


def test_type_facts_and_status_lines() -> None:
    dead = draft_incident(
        view(
            type="agent_dead",
            details={"last_seen_at": "2026-10-11T08:27:00+00:00", "dead_after_s": 120},
        ),
        NOW,
    )
    assert "Last check-in 13:57 IST (3 min ago)" in dead.lines
    missed = draft_incident(
        view(
            type="schedule_missed",
            severity="warning",
            details={
                "due_at": "2026-10-11T03:30:00+00:00",
                "missed_count": 37,
                "last_due_at": "2026-10-11T08:25:00+00:00",
            },
        ),
        NOW,
    )
    assert "Missed 37 times since 09:00 IST; last due 13:55 IST" in missed.lines
    loop = draft_incident(
        view(
            type="loop_detected",
            details={
                "tool_name": "search_web",
                "count": 6,
                "threshold": 5,
                "run_id": str(uuid.UUID(int=9)),
            },
        ),
        NOW,
    )
    assert "search_web called 6 times with the same input (threshold 5)" in loop.lines
    resolved = draft_incident(
        view(
            status="resolved",
            resolved_message="Check-ins resumed",
            last_person_action=("Resumed by bob@example.com from Telegram", NOW),
        ),
        NOW,
    )
    assert "Resumed by bob@example.com from Telegram, 14:00 IST" in resolved.lines
    assert "Resolved: Check-ins resumed" in resolved.lines
    assert resolved.actions == ()
    acked = draft_incident(view(status="acknowledged", acknowledged_by="bob@example.com"), NOW)
    assert "Acknowledged by bob@example.com" in acked.lines
    confirm = draft_incident(view(pending_confirm="resume"), NOW)
    assert RESUME_WARNING in confirm.lines


def test_hash_ignores_tokens_but_not_buttons() -> None:
    a = draft_incident(view(), NOW)
    b = draft_incident(view(), NOW)
    assert content_hash(a) == content_hash(b)
    c = draft_incident(view(agent=agent("active")), NOW)
    assert content_hash(a) != content_hash(c)


async def test_load_view_and_tokens(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    spender = await make_agent(
        db, org.workspace_id, "spender", connection="sdk", status="paused", status_cause="budget"
    )
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="budget_exceeded",
        severity="critical",
        summary="Daily budget exhausted",
        details={},
        now=utcnow(),
        agent_id=spender.id,
    )
    # open_incident already queued the alert for the linked channel
    note = await db.scalar(
        select(Notification).where(
            Notification.incident_id == incident.id, Notification.channel_id == channel.id
        )
    )
    assert note is not None
    now = utcnow()
    loaded = await load_view(db, note, public_url=None, now=now)
    assert loaded.agent is not None and loaded.agent.status == "paused"
    assert loaded.workspace_name == "Main"
    msg = await with_tokens(db, draft_incident(loaded, now), note.id, loaded, now)
    assert all(a.data.startswith("a:") and len(a.data) == 24 for row in msg.actions for a in row)


async def test_resume_needs_confirm_when_a_blocking_budget_is_exhausted(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    spender = await make_agent(db, org.workspace_id, connection="sdk")
    now = utcnow()
    assert not await resume_needs_confirm(db, spender, workspace, now)
    budget = await make_budget(db, org.workspace_id, agent_id=spender.id, limit="10")
    from haltwatch_server.policy.periods import period_bounds

    start, _ = period_bounds("day", workspace.time_zone, now)
    db.add(BudgetUsage(budget_id=budget.id, period_start=start, spent=10, reserved=0))
    await db.flush()
    assert await resume_needs_confirm(db, spender, workspace, now)
    alert_only = await make_agent(db, org.workspace_id, connection="otel")
    assert not await resume_needs_confirm(db, alert_only, workspace, now)


def test_budget_soft_alerts_and_plain_budget_facts() -> None:
    soft = draft_incident(
        view(
            severity="info",
            dedupe_key="budget_soft:x:1",
            details={
                "limit": "500.000000",
                "spent": "201.4000",
                "currency": "USD",
                "rate_per_usd": None,
                "rate_source": None,
            },
        ),
        NOW,
    )
    assert soft.title == "Budget alert"
    assert "Spent 201.40 of 500.00 USD" in soft.lines
    assert not any(line.startswith("Rate ") for line in soft.lines)
    identity = draft_incident(
        view(details={"limit": "5", "spent": "6", "currency": "USD", "rate_per_usd": "1"}), NOW
    )
    assert identity.title == "Budget exceeded"
    assert "Spent 6.00 of 5.00 USD" in identity.lines
    assert not any(line.startswith("Rate ") for line in identity.lines)


def test_a_schedule_summary_does_not_repeat_a_stale_count() -> None:
    missed = draft_incident(
        view(
            type="schedule_missed",
            severity="warning",
            summary="spender: scheduled run didn't start (3 runs missed)",
            details={
                "due_at": "2026-10-11T03:30:00+00:00",
                "missed_count": 37,
                "last_due_at": "2026-10-11T08:25:00+00:00",
            },
        ),
        NOW,
    )
    assert "spender: scheduled run didn't start" in missed.lines
    assert not any("3 runs missed" in line for line in missed.lines)
    assert "Missed 37 times since 09:00 IST; last due 13:55 IST" in missed.lines
