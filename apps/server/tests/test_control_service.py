from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, BudgetLease, Command, IncidentEvent, Run, User
from haltwatch_server.errors import ConflictError
from haltwatch_server.policy.control import (
    acknowledge_commands,
    control_state,
    issue_command,
)
from haltwatch_server.policy.incidents import open_incident
from haltwatch_server.policy.leases import Granted, grant_lease
from helpers import make_budget, make_world


async def _owner(db: AsyncSession, owner_id: object) -> User:
    user = await db.get(User, owner_id)
    assert user is not None
    return user


async def _commands(db: AsyncSession, agent_id: object) -> int:
    return int(
        await db.scalar(
            select(func.count()).select_from(Command).where(Command.agent_id == agent_id)
        )
        or 0
    )


async def test_pause_by_owner(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    w = await make_world(db, org)
    owner = await _owner(db, org.owner_id)
    result = await issue_command(
        db,
        w.agent,
        "pause",
        source="dashboard",
        issued_by=owner,
        reason="checking",
        idempotency_key="k1",
        now=utcnow(),
    )
    assert result.changed and result.command is not None
    assert (w.agent.status, w.agent.status_cause) == ("paused", "manual")
    state = await control_state(db, w.agent)
    assert (state.status, state.cause, state.reason) == ("paused", "manual", "checking")
    assert state.latest_command_id == result.command.id
    assert state.as_dict()["poll_s"] == 5
    assert state.as_dict()["rules_version"] == 0
    actions = list(
        await db.scalars(select(AuditLog.action).where(AuditLog.target_id == str(w.agent.id)))
    )
    assert actions == ["agent.paused"]


async def test_repeats_and_odd_orders_are_no_ops(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    w = await make_world(db, org)
    owner = await _owner(db, org.owner_id)

    async def send(kind: str) -> bool:
        result = await issue_command(
            db,
            w.agent,
            kind,
            source="dashboard",
            issued_by=owner,
            reason=None,  # type: ignore[arg-type]
            idempotency_key=None,
            now=utcnow(),
        )
        return result.changed

    assert await send("pause")
    assert not await send("pause")  # already paused
    assert await send("kill")
    assert not await send("pause")  # pause never downgrades a kill
    assert w.agent.status == "killed"
    assert await send("resume")  # resume revives a killed agent
    assert not await send("resume")  # already active
    assert await _commands(db, w.agent.id) == 3


async def test_idempotency_key_returns_the_first_command(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    w = await make_world(db, org)
    other = await make_world(db, org)
    owner = await _owner(db, org.owner_id)
    first = await issue_command(
        db,
        w.agent,
        "pause",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="same",
        now=utcnow(),
    )
    again = await issue_command(
        db,
        w.agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="same",
        now=utcnow(),
    )
    assert again.command is not None and first.command is not None
    assert again.command.id == first.command.id and not again.changed
    assert w.agent.status == "paused"
    with pytest.raises(ConflictError):
        await issue_command(
            db,
            other.agent,
            "pause",
            source="dashboard",
            issued_by=owner,
            reason=None,
            idempotency_key="same",
            now=utcnow(),
        )


async def test_idempotency_race_fallback_rejects_another_agents_key(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await make_org()
    w = await make_world(db, org)
    other = await make_world(db, org)
    owner = await _owner(db, org.owner_id)
    await issue_command(
        db,
        other.agent,
        "pause",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="raced",
        now=utcnow(),
    )
    real_scalar = db.scalar
    calls: list[int] = []

    async def blind_first_lookup(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return None if len(calls) == 1 else await real_scalar(*args, **kwargs)

    monkeypatch.setattr(
        db, "scalar", blind_first_lookup
    )  # the key looks free, then the insert loses
    with pytest.raises(ConflictError):
        await issue_command(
            db,
            w.agent,
            "pause",
            source="dashboard",
            issued_by=owner,
            reason=None,
            idempotency_key="raced",
            now=utcnow(),
        )
    assert calls


async def test_kill_stops_running_runs_and_releases_their_leases(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    w = await make_world(db, org)
    await make_budget(db, w.workspace.id)
    granted = await grant_lease(
        db, workspace=w.workspace, agent=w.agent, run_id=w.run.id, rate=w.rate, now=utcnow()
    )
    assert isinstance(granted, Granted)
    result = await issue_command(
        db,
        w.agent,
        "kill",
        source="dashboard",
        issued_by=await _owner(db, org.owner_id),
        reason=None,
        idempotency_key=None,
        now=utcnow(),
    )
    assert result.stopped_runs == [w.run.id]
    run = await db.get(Run, w.run.id, populate_existing=True)
    assert run is not None and (run.status, run.error_summary) == ("stopped", "Killed by owner")
    lease = await db.get(BudgetLease, granted.lease.id, populate_existing=True)
    assert lease is not None and lease.released_at is not None


async def test_otel_and_archived_agents_cannot_be_controlled(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    owner = await _owner(db, org.owner_id)
    otel = await make_world(db, org, connection="otel")
    with pytest.raises(ConflictError, match="OpenTelemetry"):
        await issue_command(
            db,
            otel.agent,
            "pause",
            source="dashboard",
            issued_by=owner,
            reason=None,
            idempotency_key=None,
            now=utcnow(),
        )
    archived = await make_world(db, org)
    archived.agent.status = "archived"
    await db.flush()
    with pytest.raises(ConflictError, match="Archived"):
        await issue_command(
            db,
            archived.agent,
            "kill",
            source="dashboard",
            issued_by=owner,
            reason=None,
            idempotency_key=None,
            now=utcnow(),
        )


async def test_acknowledge_marks_earlier_commands_and_notes_the_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    w = await make_world(db, org)
    incident, _ = await open_incident(
        db,
        workspace_id=w.workspace.id,
        type="budget_exceeded",
        severity="critical",
        summary="Daily budget exhausted",
        details={},
        now=utcnow(),
    )
    paused = await issue_command(
        db,
        w.agent,
        "pause",
        source="system",
        issued_by=None,
        reason="budget",
        idempotency_key=None,
        now=utcnow(),
        incident_id=incident.id,
        cause="budget",
    )
    killed = await issue_command(
        db,
        w.agent,
        "kill",
        source="dashboard",
        issued_by=await _owner(db, org.owner_id),
        reason=None,
        idempotency_key=None,
        now=utcnow(),
    )
    assert paused.command is not None and killed.command is not None
    assert await acknowledge_commands(db, w.agent, killed.command.id, utcnow()) == 2
    acked = list(
        await db.scalars(select(Command.acknowledged_at).where(Command.agent_id == w.agent.id))
    )
    assert all(a is not None for a in acked)
    messages = list(
        await db.scalars(
            select(IncidentEvent.message).where(IncidentEvent.incident_id == incident.id)
        )
    )
    assert "Agent confirmed" in messages


async def test_resume_of_a_budget_pause_notes_the_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    w = await make_world(db, org)
    owner = await _owner(db, org.owner_id)
    incident, _ = await open_incident(
        db,
        workspace_id=w.workspace.id,
        type="budget_exceeded",
        severity="critical",
        summary="s",
        details={},
        now=utcnow(),
    )
    await issue_command(
        db,
        w.agent,
        "pause",
        source="system",
        issued_by=None,
        reason="s",
        idempotency_key=None,
        now=utcnow(),
        incident_id=incident.id,
        cause="budget",
    )
    assert w.agent.status_incident_id == incident.id
    await issue_command(
        db,
        w.agent,
        "resume",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key=None,
        now=utcnow(),
    )
    assert w.agent.status_incident_id is None
    messages = list(
        await db.scalars(
            select(IncidentEvent.message).where(IncidentEvent.incident_id == incident.id)
        )
    )
    assert f"Resumed by {owner.email} from the dashboard" in messages
