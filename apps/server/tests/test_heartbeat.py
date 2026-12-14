from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Incident, IncidentEvent, Workspace
from haltwatch_server.detection.heartbeat import record_heartbeat
from haltwatch_server.policy.incidents import open_incident
from helpers import make_agent


async def _setup(db: AsyncSession, make_org: MakeOrg, **fields: object) -> tuple[Agent, Workspace]:
    org = await make_org()
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    await db.refresh(workspace)
    agent = await make_agent(
        db, org.workspace_id, connection="sdk", lifecycle="always_on", **fields
    )
    return agent, workspace


async def test_a_check_in_marks_an_unknown_agent_healthy(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent, workspace = await _setup(db, make_org)
    now = utcnow()
    await record_heartbeat(db, agent, workspace, shutdown=False, now=now)
    assert (agent.last_seen_at, agent.health) == (now, "healthy")


async def test_a_clean_shutdown_is_stopped_then_a_check_in_is_healthy(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    agent, workspace = await _setup(db, make_org, health="healthy", last_seen_at=utcnow())
    now = utcnow()
    await record_heartbeat(db, agent, workspace, shutdown=True, now=now)
    assert (agent.stopped_at, agent.health) == (now, "stopped")
    incident_id = await db.scalar(select(Incident.id).where(Incident.agent_id == agent.id))
    assert incident_id is None  # no incident for a clean exit
    later = now + timedelta(seconds=30)
    await record_heartbeat(db, agent, workspace, shutdown=False, now=later)
    assert (agent.stopped_at, agent.health, agent.last_seen_at) == (None, "healthy", later)


async def test_a_check_in_resolves_the_dead_incident(db: AsyncSession, make_org: MakeOrg) -> None:
    now = utcnow()
    agent, workspace = await _setup(
        db, make_org, health="dead", last_seen_at=now - timedelta(minutes=10)
    )
    incident, _ = await open_incident(
        db,
        workspace_id=workspace.id,
        type="agent_dead",
        severity="critical",
        summary="gone",
        details={},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"dead:{agent.id}:x",
    )
    await record_heartbeat(db, agent, workspace, shutdown=False, now=now)
    await db.refresh(incident)
    assert (incident.status, incident.resolution) == ("resolved", "auto")
    assert agent.health == "healthy"
    last = await db.scalar(
        select(IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.at.desc(), IncidentEvent.id.desc())
        .limit(1)
    )
    assert last == "Check-ins resumed"


async def test_a_shutdown_after_a_dead_mark_resolves_it_too(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    now = utcnow()
    agent, workspace = await _setup(
        db, make_org, health="dead", last_seen_at=now - timedelta(minutes=10)
    )
    incident, _ = await open_incident(
        db,
        workspace_id=workspace.id,
        type="agent_dead",
        severity="critical",
        summary="gone",
        details={},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"dead:{agent.id}:x",
    )
    await record_heartbeat(db, agent, workspace, shutdown=True, now=now)
    await db.refresh(incident)
    assert incident.status == "resolved"
    assert agent.health == "stopped"
    last = await db.scalar(
        select(IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.at.desc(), IncidentEvent.id.desc())
        .limit(1)
    )
    assert last == "Agent shut down cleanly"


async def test_the_poll_endpoint_records_the_heartbeat_and_shutdown(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent = await make_agent(db, org.workspace_id, connection="sdk", lifecycle="always_on")
    headers = {"Authorization": f"Bearer {key}"}
    response = await client.post("/v1/control", json={"agent_id": str(agent.id)}, headers=headers)
    assert response.status_code == 200, response.text
    await db.refresh(agent)
    assert agent.health == "healthy" and agent.last_seen_at is not None
    response = await client.post(
        "/v1/control", json={"agent_id": str(agent.id), "shutdown": True}, headers=headers
    )
    assert response.status_code == 200, response.text
    await db.refresh(agent)
    assert agent.health == "stopped" and agent.stopped_at is not None
