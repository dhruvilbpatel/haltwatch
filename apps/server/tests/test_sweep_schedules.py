from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Incident, IncidentEvent, Job
from haltwatch_server.detection.settings import count_due, next_due
from haltwatch_server.detection.sweep import REPEAT_EVENT_EVERY, check_schedules, resolve_schedules
from haltwatch_server.worker.jobs.detection import health_sweep
from haltwatch_server.worker.main import build_registry
from helpers import make_agent, make_run

HOURLY = "0 * * * *"


async def _missed(db: AsyncSession, agent: Agent) -> list[Incident]:
    return list(
        await db.scalars(
            select(Incident)
            .where(Incident.agent_id == agent.id, Incident.type == "schedule_missed")
            .order_by(Incident.id)
        )
    )


async def _scheduled(
    db: AsyncSession, make_org: MakeOrg, due_ago_min: int, **fields: object
) -> Agent:
    org = await make_org()
    now = utcnow()
    fields.setdefault("schedule", HOURLY)
    return await make_agent(
        db,
        org.workspace_id,
        connection="sdk",
        lifecycle="scheduled",
        last_seen_at=now,
        health="healthy",
        next_due_at=now - timedelta(minutes=due_ago_min),
        **fields,
    )


async def test_an_on_time_run_meets_the_slot(db: AsyncSession, make_org: MakeOrg) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10)
    due = agent.next_due_at
    assert due is not None
    await make_run(db, agent, started_at=due + timedelta(minutes=1))
    now = utcnow()
    assert agent.id not in await check_schedules(db, now)
    await db.refresh(agent)
    assert agent.next_due_at == next_due(HOURLY, now)
    assert await _missed(db, agent) == []


async def test_a_missed_slot_opens_an_incident_and_moves_on(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10)
    due = agent.next_due_at
    assert due is not None
    now = utcnow()
    assert agent.id in await check_schedules(db, now)
    [incident] = await _missed(db, agent)
    assert incident.severity == "warning"
    assert incident.summary == f"{agent.name}: scheduled run didn't start"
    assert incident.details == {
        "due_at": due.isoformat(),
        "grace_min": 5,
        "missed_count": 1,
        "last_due_at": due.isoformat(),
    }
    await db.refresh(agent)
    assert agent.next_due_at is not None and agent.next_due_at > now


async def test_inside_the_grace_period_nothing_happens(db: AsyncSession, make_org: MakeOrg) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=3)
    assert agent.id not in await check_schedules(db, utcnow())
    assert await _missed(db, agent) == []


async def test_a_long_outage_opens_one_incident_with_the_count(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=5 * 60 + 10)
    due = agent.next_due_at
    assert due is not None
    now = utcnow()
    await check_schedules(db, now)
    [incident] = await _missed(db, agent)
    expected = count_due(HOURLY, due, now - timedelta(minutes=5))
    assert expected >= 5
    assert incident.details["missed_count"] == expected
    assert incident.summary.endswith(f"({expected} runs missed)")
    await db.refresh(agent)
    assert agent.next_due_at is not None and agent.next_due_at > now
    assert agent.id not in await check_schedules(db, now + timedelta(seconds=30))


async def test_a_run_starting_resolves_the_incident(db: AsyncSession, make_org: MakeOrg) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10)
    now = utcnow()
    await check_schedules(db, now)
    await make_run(db, agent, started_at=now + timedelta(seconds=5))
    await resolve_schedules(db, now + timedelta(seconds=30))
    [incident] = await _missed(db, agent)
    assert (incident.status, incident.resolution) == ("resolved", "auto")


async def test_skipped_agents(db: AsyncSession, make_org: MakeOrg) -> None:
    now = utcnow()
    paused = await _scheduled(db, make_org, due_ago_min=30, status="paused")
    unreadable = await _scheduled(db, make_org, due_ago_min=30, schedule="nonsense")
    before = unreadable.next_due_at
    flagged = await check_schedules(db, now)
    assert paused.id not in flagged and unreadable.id not in flagged
    assert await _missed(db, paused) == [] and await _missed(db, unreadable) == []
    await db.refresh(unreadable)
    assert unreadable.next_due_at == before


async def test_the_sweep_job_is_registered_and_runs(db: AsyncSession, make_org: MakeOrg) -> None:
    spec = next(s for s in build_registry().recurring() if s.kind == "health.sweep")
    assert spec.next_run is not None
    now = utcnow()
    assert spec.next_run(now) == now + timedelta(seconds=30)
    agent = await _scheduled(db, make_org, due_ago_min=10)
    await health_sweep(db, Job(kind="health.sweep", payload={}))
    assert len(await _missed(db, agent)) == 1


async def test_a_recent_run_meets_every_stale_slot_in_one_pass(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=5 * 60, schedule="*/5 * * * *")
    await make_run(db, agent, started_at=utcnow() - timedelta(minutes=2))
    now = utcnow()
    assert agent.id not in await check_schedules(db, now)
    await db.refresh(agent)
    assert agent.next_due_at is not None and agent.next_due_at > now
    assert await _missed(db, agent) == []


EVERY_MINUTE = "* * * * *"


async def _events(db: AsyncSession, incident: Incident) -> list[IncidentEvent]:
    return list(
        await db.scalars(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == incident.id)
            .order_by(IncidentEvent.at, IncidentEvent.id)
        )
    )


async def _advance(db: AsyncSession, agent: Agent, minutes: int) -> None:
    """Make the agent's next slot look `minutes` overdue again, as the next pass would see it."""
    await db.refresh(agent)
    agent.next_due_at = utcnow() - timedelta(minutes=minutes)
    await db.flush()


async def test_a_still_broken_agent_keeps_one_incident(db: AsyncSession, make_org: MakeOrg) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10, schedule=EVERY_MINUTE)
    first_due = agent.next_due_at
    assert first_due is not None
    now = utcnow()
    assert agent.id in await check_schedules(db, now)
    for _ in range(3):
        await _advance(db, agent, minutes=10)
        assert agent.id not in await check_schedules(db, utcnow())
    [incident] = await _missed(db, agent)
    await db.refresh(incident)
    assert incident.status == "open"
    assert incident.details["due_at"] == first_due.isoformat()
    assert incident.details["missed_count"] >= 4
    assert "last_due_at" in incident.details


async def test_repeat_events_are_throttled(db: AsyncSession, make_org: MakeOrg) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10, schedule=EVERY_MINUTE)
    t0 = utcnow()
    await check_schedules(db, t0)
    [incident] = await _missed(db, agent)
    # The first repeat writes an event; the next ones inside 15 minutes don't.
    for offset in (1, 2, 3):
        await _advance(db, agent, minutes=10)
        await check_schedules(db, t0 + timedelta(minutes=offset))
    repeats = [e for e in await _events(db, incident) if e.message.startswith("Missed again")]
    assert len(repeats) == 1
    await _advance(db, agent, minutes=10)
    await check_schedules(db, t0 + REPEAT_EVENT_EVERY + timedelta(minutes=2))
    repeats = [e for e in await _events(db, incident) if e.message.startswith("Missed again")]
    assert len(repeats) == 2
    await db.refresh(incident)
    assert f"({incident.details['missed_count']} missed)" in repeats[-1].message


async def test_auto_resolve_still_works_after_folding(db: AsyncSession, make_org: MakeOrg) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10, schedule=EVERY_MINUTE)
    now = utcnow()
    await check_schedules(db, now)
    await _advance(db, agent, minutes=10)
    await check_schedules(db, now + timedelta(minutes=1))
    await make_run(db, agent, started_at=now + timedelta(minutes=2))
    await resolve_schedules(db, now + timedelta(minutes=3))
    [incident] = await _missed(db, agent)
    assert (incident.status, incident.resolution) == ("resolved", "auto")


async def test_a_miss_after_a_manual_resolve_opens_a_new_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _scheduled(db, make_org, due_ago_min=10, schedule=EVERY_MINUTE)
    now = utcnow()
    await check_schedules(db, now)
    [first] = await _missed(db, agent)
    first.status = "resolved"
    first.resolution = "manual"
    first.resolved_at = now
    await db.flush()
    await _advance(db, agent, minutes=10)
    assert agent.id in await check_schedules(db, now + timedelta(minutes=1))
    assert len(await _missed(db, agent)) == 2
