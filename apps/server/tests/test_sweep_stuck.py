import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, ApprovalRequest, Incident, IncidentEvent, Run, User
from haltwatch_server.detection.sweep import check_stuck, resolve_stuck
from haltwatch_server.policy.approvals import CallIn, request_approval
from haltwatch_server.policy.incidents import resolve_incident
from helpers import make_agent, make_rule, make_run


async def _stuck(db: AsyncSession, run: Run) -> list[Incident]:
    return list(
        await db.scalars(
            select(Incident)
            .where(Incident.run_id == run.id, Incident.type == "run_stuck")
            .order_by(Incident.opened_at, Incident.id)
        )
    )


async def _agent_and_run(
    db: AsyncSession, make_org: MakeOrg, idle_min: int, **agent_fields: object
) -> tuple[Agent, Run]:
    org = await make_org()
    now = utcnow()
    agent_fields.setdefault("health", "healthy")
    agent = await make_agent(
        db, org.workspace_id, connection="sdk", last_seen_at=now, **agent_fields
    )
    run = await make_run(
        db,
        agent,
        status="running",
        started_at=now - timedelta(hours=1),
        last_activity_at=now - timedelta(minutes=idle_min),
    )
    return agent, run


async def test_a_run_with_no_progress_is_flagged_once(db: AsyncSession, make_org: MakeOrg) -> None:
    agent, run = await _agent_and_run(db, make_org, idle_min=11)
    now = utcnow()
    assert run.id in await check_stuck(db, now)
    [incident] = await _stuck(db, run)
    assert incident.summary == "Run made no progress for 10 min"
    assert (incident.severity, incident.agent_id) == ("warning", agent.id)
    await db.refresh(agent)
    assert agent.health == "stuck"
    assert run.id not in await check_stuck(db, now + timedelta(seconds=30))
    assert len(await _stuck(db, run)) == 1


async def test_runs_that_must_not_be_flagged(db: AsyncSession, make_org: MakeOrg) -> None:
    now = utcnow()
    _, fresh = await _agent_and_run(db, make_org, idle_min=5)
    _, paused = await _agent_and_run(db, make_org, idle_min=30, status="paused")
    _, dead = await _agent_and_run(db, make_org, idle_min=30, health="dead")
    _, patient = await _agent_and_run(db, make_org, idle_min=30, stuck_after_min=60)
    flagged = await check_stuck(db, now)
    for run in (fresh, paused, dead, patient):
        assert run.id not in flagged
        assert await _stuck(db, run) == []


async def test_progress_resolves_the_incident(db: AsyncSession, make_org: MakeOrg) -> None:
    agent, run = await _agent_and_run(db, make_org, idle_min=11)
    now = utcnow()
    await check_stuck(db, now)
    run.last_activity_at = now + timedelta(seconds=5)  # spans arrived
    await db.flush()
    [incident_id] = await resolve_stuck(db, now + timedelta(seconds=30))
    [incident] = await _stuck(db, run)
    assert incident.id == incident_id
    assert (incident.status, incident.resolution) == ("resolved", "auto")
    last = await db.scalar(
        select(IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.at.desc(), IncidentEvent.id.desc())
        .limit(1)
    )
    assert last == "Run moved again"
    await db.refresh(agent)
    assert agent.health == "healthy"


async def test_a_run_ending_resolves_the_incident(db: AsyncSession, make_org: MakeOrg) -> None:
    _, run = await _agent_and_run(db, make_org, idle_min=11)
    now = utcnow()
    await check_stuck(db, now)
    run.status = "abandoned"
    await db.flush()
    await resolve_stuck(db, now + timedelta(seconds=30))
    [incident] = await _stuck(db, run)
    assert incident.status == "resolved"
    last = await db.scalar(
        select(IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.at.desc(), IncidentEvent.id.desc())
        .limit(1)
    )
    assert last == "Run ended"


async def test_a_manual_resolve_holds_until_the_run_moves_and_stalls_again(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    _, run = await _agent_and_run(db, make_org, idle_min=11)
    now = utcnow()
    await check_stuck(db, now)
    [incident] = await _stuck(db, run)
    owner = await db.scalar(select(User).limit(1))
    assert owner is not None
    await resolve_incident(db, incident, resolution="manual", now=now, user=owner)
    for step in range(1, 4):
        later = now + timedelta(seconds=30 * step)
        await resolve_stuck(db, later)
        assert run.id not in await check_stuck(db, later)
    run.last_activity_at = now + timedelta(minutes=1)  # it moved, then stalled again
    await db.flush()
    assert run.id in await check_stuck(db, now + timedelta(minutes=12))
    assert len(await _stuck(db, run)) == 2


async def test_a_run_waiting_for_approval_is_not_stuck(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk", stuck_after_min=1)
    now = utcnow()
    run = await make_run(db, agent, status="running", started_at=now - timedelta(minutes=10))
    await make_rule(db, agent)
    await request_approval(
        db, agent, CallIn("send_email", "fp", {}, uuid.uuid4(), trace_id=run.trace_id), now
    )
    assert await check_stuck(db, now + timedelta(seconds=30)) == []
    # The SDK stopped polling a minute ago: the cover is gone.
    assert await check_stuck(db, now + timedelta(seconds=61)) == [run.id]


async def test_a_trace_only_request_also_covers_the_run(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk", stuck_after_min=1)
    now = utcnow()
    await make_rule(db, agent)
    # The request arrives before ingest wrote the run, so it has no run_id.
    trace = "c" * 32
    answer = await request_approval(
        db, agent, CallIn("send_email", "fp", {}, uuid.uuid4(), trace_id=trace), now
    )
    run = await make_run(db, agent, status="running", started_at=now - timedelta(minutes=10))
    run.trace_id = trace
    await db.flush()
    request = await db.get(ApprovalRequest, answer.id)
    assert request is not None and request.run_id is None
    assert await check_stuck(db, now + timedelta(seconds=30)) == []
