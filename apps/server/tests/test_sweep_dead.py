import uuid
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Incident, User
from haltwatch_server.detection import sweep as sweep_module
from haltwatch_server.detection.sweep import check_dead, check_recovered, sweep
from haltwatch_server.policy.incidents import resolve_incident
from helpers import make_agent, sign_in


async def _dead_incidents(db: AsyncSession, agent: Agent) -> list[Incident]:
    return list(
        await db.scalars(
            select(Incident)
            .where(Incident.agent_id == agent.id, Incident.type == "agent_dead")
            .order_by(Incident.id)
        )
    )


async def _always_on(db: AsyncSession, make_org: MakeOrg, silent_s: int, **fields: object) -> Agent:
    org = await make_org()
    fields.setdefault("health", "healthy")
    connection = str(fields.pop("connection", "sdk"))
    return await make_agent(
        db,
        org.workspace_id,
        connection=connection,
        lifecycle="always_on",
        last_seen_at=utcnow() - timedelta(seconds=silent_s),
        **fields,
    )


async def test_a_silent_always_on_agent_is_marked_dead_once(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _always_on(db, make_org, silent_s=121)
    now = utcnow()
    assert agent.id in await check_dead(db, now)
    await db.refresh(agent)
    assert agent.health == "dead"
    [incident] = await _dead_incidents(db, agent)
    assert (incident.severity, incident.status) == ("critical", "open")
    assert incident.summary == f"{agent.name} stopped sending check-ins"
    assert incident.details["dead_after_s"] == 120
    assert agent.id not in await check_dead(db, now + timedelta(seconds=30))
    assert len(await _dead_incidents(db, agent)) == 1


async def test_agents_that_must_not_be_flagged(db: AsyncSession, make_org: MakeOrg) -> None:
    now = utcnow()
    fresh = await _always_on(db, make_org, silent_s=60)
    paused = await _always_on(db, make_org, silent_s=600, status="paused")
    killed = await _always_on(db, make_org, silent_s=600, status="killed")
    stopped = await _always_on(db, make_org, silent_s=600, stopped_at=now - timedelta(minutes=10))
    patient = await _always_on(db, make_org, silent_s=200, dead_after_s=300)
    org = await make_org()
    short = await make_agent(
        db, org.workspace_id, last_seen_at=now - timedelta(hours=2), health="healthy"
    )
    never = await make_agent(db, org.workspace_id, lifecycle="always_on")
    marked = await check_dead(db, now)
    for agent in (fresh, paused, killed, stopped, patient, short, never):
        assert agent.id not in marked
        assert await _dead_incidents(db, agent) == []


async def test_a_manual_resolve_while_still_silent_does_not_reopen(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _always_on(db, make_org, silent_s=300)
    now = utcnow()
    await check_dead(db, now)
    [incident] = await _dead_incidents(db, agent)
    owner = await db.scalar(select(User).limit(1))
    assert owner is not None
    await resolve_incident(db, incident, resolution="manual", now=now, user=owner)
    for step in range(1, 4):
        await check_dead(db, now + timedelta(seconds=30 * step))
        await check_recovered(db, now + timedelta(seconds=30 * step))
    await db.refresh(agent)
    assert agent.health == "dead"  # it is still silent
    assert len(await _dead_incidents(db, agent)) == 1


async def test_spans_arriving_again_recover_a_watch_only_agent(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _always_on(db, make_org, silent_s=300, connection="otel")
    now = utcnow()
    await check_dead(db, now)
    agent.last_seen_at = now + timedelta(seconds=10)  # ingest touched it
    await db.flush()
    assert agent.id in await check_recovered(db, now + timedelta(seconds=30))
    await db.refresh(agent)
    assert agent.health == "healthy"
    [incident] = await _dead_incidents(db, agent)
    assert (incident.status, incident.resolution) == ("resolved", "auto")


async def test_a_watch_only_agent_seen_for_the_first_time_becomes_healthy(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, last_seen_at=utcnow())  # health "unknown"
    assert agent.id in await check_recovered(db, utcnow())
    await db.refresh(agent)
    assert agent.health == "healthy"


async def test_check_recovered_ignores_agents_still_silent(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _always_on(db, make_org, silent_s=300)
    now = utcnow()
    await check_dead(db, now)
    assert agent.id not in await check_recovered(db, now)
    resolved = await db.scalar(
        select(func.count())
        .select_from(Incident)
        .where(Incident.agent_id == agent.id, Incident.status == "resolved")
    )
    assert resolved == 0


async def test_a_silent_unknown_always_on_agent_gets_its_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent = await _always_on(db, make_org, silent_s=300, health="unknown")
    now = utcnow()
    await check_recovered(db, now)
    await check_dead(db, now)
    await db.refresh(agent)
    assert agent.health == "dead"
    [incident] = await _dead_incidents(db, agent)
    assert incident.status == "open"


async def test_making_a_silent_agent_always_on_opens_its_dead_incident(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(
        db,
        org.workspace_id,
        connection="sdk",
        health="healthy",
        last_seen_at=utcnow() - timedelta(hours=1),
    )
    await sign_in(client, org.owner_email)
    response = await client.patch(
        f"/api/workspaces/{org.workspace_id}/agents/{agent.id}/health",
        json={"lifecycle": "always_on"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["health"] == "dead"  # recompute sees the silence at once
    await sweep(db, utcnow())
    await db.refresh(agent)
    assert agent.health == "dead"
    [incident] = await _dead_incidents(db, agent)
    assert incident.status == "open"
    await sweep(db, utcnow())
    assert len(await _dead_incidents(db, agent)) == 1


async def test_one_failing_agent_does_not_stop_the_check(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = sorted(
        [
            await _always_on(db, make_org, silent_s=300),
            await _always_on(db, make_org, silent_s=300),
        ],
        key=lambda agent: agent.id,
    )
    real = sweep_module._mark_dead

    async def flaky(db: AsyncSession, agent_id: uuid.UUID, now: datetime) -> bool:
        if agent_id == first.id:
            raise RuntimeError("bad row")
        return await real(db, agent_id, now)

    monkeypatch.setattr(sweep_module, "_mark_dead", flaky)
    assert await check_dead(db, utcnow()) == [second.id]
    assert await _dead_incidents(db, first) == []
    assert len(await _dead_incidents(db, second)) == 1
