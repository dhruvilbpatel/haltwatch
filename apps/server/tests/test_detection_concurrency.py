"""Races between heartbeats, the sweep, loop pauses and kills, on really committed data."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Command, Incident, Workspace
from haltwatch_server.detection.heartbeat import record_heartbeat
from haltwatch_server.detection.loops import apply_loop
from haltwatch_server.detection.sweep import check_dead
from haltwatch_server.onboarding import CreatedOrg, create_org
from haltwatch_server.policy.control import issue_command, lock_agents
from haltwatch_server.policy.incidents import open_incident
from helpers import purge_org

Sessions = async_sessionmaker[AsyncSession]
AGENTS = 5


@pytest.fixture
async def org(committed_sessions: Sessions) -> AsyncIterator[CreatedOrg]:
    suffix = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        created = await create_org(
            db,
            name=f"Health race {suffix}",
            owner_email=f"health{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        await db.commit()
    yield created
    async with committed_sessions() as db:
        await purge_org(db, created)
        await db.commit()


async def _silent_agents(sessions: Sessions, org: CreatedOrg, count: int) -> list[uuid.UUID]:
    async with sessions() as db:
        agents = [
            Agent(
                workspace_id=org.workspace_id,
                name=f"always-{n}-{uuid.uuid4().hex[:6]}",
                connection="sdk",
                lifecycle="always_on",
                health="healthy",
                last_seen_at=utcnow() - timedelta(minutes=10),
            )
            for n in range(count)
        ]
        db.add_all(agents)
        await db.commit()
        return sorted(a.id for a in agents)


async def test_a_heartbeat_racing_the_sweep_ends_consistent(
    committed_sessions: Sessions, org: CreatedOrg
) -> None:
    for _ in range(10):
        [agent_id] = await _silent_agents(committed_sessions, org, 1)

        async def beat(agent_id: uuid.UUID = agent_id) -> None:
            async with committed_sessions() as db:
                [agent] = await lock_agents(db, [agent_id])
                workspace = await db.get(Workspace, agent.workspace_id)
                assert workspace is not None
                await record_heartbeat(db, agent, workspace, shutdown=False, now=utcnow())
                await db.commit()

        async def sweep() -> None:
            async with committed_sessions() as db:
                await check_dead(db, utcnow())
                await db.commit()

        await asyncio.gather(beat(), sweep())
        async with committed_sessions() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            open_dead = await db.scalar(
                select(func.count())
                .select_from(Incident)
                .where(
                    Incident.agent_id == agent_id,
                    Incident.type == "agent_dead",
                    Incident.status != "resolved",
                )
            )
            assert agent.last_seen_at is not None
            fresh = agent.last_seen_at > utcnow() - timedelta(minutes=1)
            assert fresh  # the heartbeat always lands
            # Either the sweep saw the agent first (dead, then the heartbeat recovered it)
            # or the heartbeat won (never dead). Both end healthy with nothing open.
            assert (agent.health, open_dead) == ("healthy", 0)


async def test_two_sweeps_at_once_open_one_incident_per_agent(
    committed_sessions: Sessions, org: CreatedOrg
) -> None:
    agent_ids = await _silent_agents(committed_sessions, org, AGENTS)

    async def sweep() -> None:
        async with committed_sessions() as db:
            await check_dead(db, utcnow())
            await db.commit()

    await asyncio.gather(sweep(), sweep(), sweep())
    async with committed_sessions() as db:
        counts = dict(
            (
                await db.execute(
                    select(Incident.agent_id, func.count())
                    .where(Incident.agent_id.in_(agent_ids), Incident.type == "agent_dead")
                    .group_by(Incident.agent_id)
                )
            ).all()
        )
        healths = set(await db.scalars(select(Agent.health).where(Agent.id.in_(agent_ids))))
    assert counts == {agent_id: 1 for agent_id in agent_ids}
    assert healths == {"dead"}


async def test_a_loop_pause_racing_a_kill_leaves_the_agent_killed(
    committed_sessions: Sessions, org: CreatedOrg
) -> None:
    for attempt in range(10):
        async with committed_sessions() as db:
            agent = Agent(
                workspace_id=org.workspace_id,
                name=f"looper-{attempt}-{uuid.uuid4().hex[:6]}",
                connection="sdk",
                lifecycle="short_lived",
            )
            db.add(agent)
            await db.flush()
            incident, _ = await open_incident(
                db,
                workspace_id=org.workspace_id,
                type="loop_detected",
                severity="critical",
                summary="Loop: search called 5 times with the same input",
                details={},
                now=utcnow(),
                agent_id=agent.id,
                dedupe_key=f"loop:race:{agent.id}",
            )
            await db.commit()
            agent_id, incident_id = agent.id, incident.id

        async def loop_pause(incident_id: uuid.UUID = incident_id) -> None:
            async with committed_sessions() as db:
                await apply_loop(db, incident_id, utcnow())
                await db.commit()

        async def kill(agent_id: uuid.UUID = agent_id) -> None:
            async with committed_sessions() as db:
                target = await db.get(Agent, agent_id)
                assert target is not None
                await issue_command(
                    db,
                    target,
                    "kill",
                    source="dashboard",
                    issued_by=None,
                    reason=None,
                    idempotency_key=f"kill-{agent_id}",
                    now=utcnow(),
                )
                await db.commit()

        await asyncio.gather(loop_pause(), kill())
        async with committed_sessions() as db:
            agent_row = await db.get(Agent, agent_id)
            assert agent_row is not None and agent_row.status == "killed"
            kills = await db.scalar(
                select(func.count())
                .select_from(Command)
                .where(Command.agent_id == agent_id, Command.type == "kill")
            )
            assert kills == 1
            incidents = await db.scalar(
                select(func.count()).select_from(Incident).where(Incident.agent_id == agent_id)
            )
            assert incidents == 1


async def test_the_sweep_skips_an_agent_another_transaction_holds(
    committed_sessions: Sessions, org: CreatedOrg
) -> None:
    [agent_id] = await _silent_agents(committed_sessions, org, 1)
    async with committed_sessions() as holder:
        await lock_agents(holder, [agent_id])  # held, uncommitted
        async with committed_sessions() as db:
            # Would hang until the timeout if the sweep blocked on the row lock.
            marked = await asyncio.wait_for(check_dead(db, utcnow()), timeout=10)
            await db.commit()
        assert marked == []
        await holder.rollback()
    async with committed_sessions() as db:
        agent = await db.get(Agent, agent_id)
        assert agent is not None and agent.health == "healthy"
        assert await check_dead(db, utcnow()) == [agent_id]  # the next sweep gets it
        await db.commit()
