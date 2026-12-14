from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Incident, IncidentEvent, Workspace
from haltwatch_server.detection.recompute import derive_health, recompute_health
from haltwatch_server.detection.settings import effective
from haltwatch_server.policy.incidents import open_incident, resolve_open_incidents
from helpers import make_agent, make_run


async def _workspace(db: AsyncSession, org_workspace_id: object) -> Workspace:
    workspace = await db.get(Workspace, org_workspace_id)
    assert workspace is not None
    await db.refresh(workspace)
    return workspace


async def test_health_order(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    workspace = await _workspace(db, org.workspace_id)
    now = utcnow()
    agent = await make_agent(db, org.workspace_id, connection="sdk", lifecycle="always_on")
    settings = effective(agent, workspace)

    agent.last_seen_at = None
    assert await derive_health(db, agent, settings, now) == "unknown"

    agent.last_seen_at = now - timedelta(seconds=5)
    assert await derive_health(db, agent, settings, now) == "healthy"

    agent.last_seen_at = now - timedelta(seconds=121)
    assert await derive_health(db, agent, settings, now) == "dead"
    agent.status = "paused"  # a paused agent's silence isn't flagged
    assert await derive_health(db, agent, settings, now) == "healthy"
    agent.status = "active"

    agent.stopped_at = now - timedelta(seconds=200)
    assert await derive_health(db, agent, settings, now) == "stopped"
    agent.stopped_at = None

    agent.lifecycle = "short_lived"  # short-lived agents are never dead
    assert await derive_health(db, agent, settings, now) == "healthy"

    run = await make_run(db, agent, status="running", started_at=now)
    await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="run_stuck",
        severity="warning",
        summary="stuck",
        details={},
        now=now,
        agent_id=agent.id,
        run_id=run.id,
        dedupe_key=f"stuck:{run.id}:x",
    )
    assert await derive_health(db, agent, settings, now) == "stuck"


async def test_an_open_dead_incident_keeps_the_agent_dead(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    workspace = await _workspace(db, org.workspace_id)
    now = utcnow()
    agent = await make_agent(
        db, org.workspace_id, lifecycle="always_on", last_seen_at=now, health="dead"
    )
    await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="agent_dead",
        severity="critical",
        summary="dead",
        details={},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"dead:{agent.id}:x",
    )
    assert not await recompute_health(db, agent, effective(agent, workspace), now)
    assert agent.health == "dead"


async def test_resolve_open_incidents_resolves_auto_with_a_message(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    now = utcnow()
    agent = await make_agent(db, org.workspace_id, lifecycle="always_on")
    other = await make_agent(db, org.workspace_id, lifecycle="always_on")
    mine, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="agent_dead",
        severity="critical",
        summary="dead",
        details={},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"dead:{agent.id}:1",
    )
    theirs, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="agent_dead",
        severity="critical",
        summary="dead",
        details={},
        now=now,
        agent_id=other.id,
        dedupe_key=f"dead:{other.id}:1",
    )
    resolved = await resolve_open_incidents(
        db, type="agent_dead", agent_id=agent.id, message="Check-ins resumed", now=now
    )
    assert resolved == [mine.id]
    await db.refresh(mine)
    await db.refresh(theirs)
    assert (mine.status, mine.resolution) == ("resolved", "auto")
    assert theirs.status == "open"
    messages = list(
        await db.scalars(
            select(IncidentEvent.message)
            .where(IncidentEvent.incident_id == mine.id)
            .order_by(IncidentEvent.at, IncidentEvent.id)
        )
    )
    assert messages[-1] == "Check-ins resumed"
    assert (
        await resolve_open_incidents(
            db, type="agent_dead", agent_id=agent.id, message="again", now=now
        )
        == []
    )
    assert (await db.get(Incident, mine.id)) is not None


async def test_resolve_open_incidents_needs_an_agent_or_a_run(db: AsyncSession) -> None:
    with pytest.raises(ValueError):
        await resolve_open_incidents(db, type="agent_dead", message="all", now=utcnow())
