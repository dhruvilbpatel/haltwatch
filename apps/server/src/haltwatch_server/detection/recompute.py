"""The one place that derives `agents.health`."""

from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent, Incident
from haltwatch_server.detection.settings import HealthSettings


async def _has_open(db: AsyncSession, agent: Agent, type: str) -> bool:
    return bool(
        await db.scalar(
            select(
                exists().where(
                    Incident.agent_id == agent.id,
                    Incident.type == type,
                    Incident.status != "resolved",
                )
            )
        )
    )


def is_silent(agent: Agent, settings: HealthSettings, now: datetime) -> bool:
    """An active always-on agent that hasn't checked in for longer than dead-after."""
    return (
        agent.lifecycle == "always_on"
        and agent.status == "active"
        and agent.stopped_at is None
        and agent.last_seen_at is not None
        and agent.last_seen_at < now - timedelta(seconds=settings.dead_after_s)
    )


async def derive_health(
    db: AsyncSession, agent: Agent, settings: HealthSettings, now: datetime
) -> str:
    if agent.last_seen_at is None:
        return "unknown"
    if agent.stopped_at is not None:
        return "stopped"
    if agent.lifecycle == "always_on" and (
        is_silent(agent, settings, now) or await _has_open(db, agent, "agent_dead")
    ):
        return "dead"
    if await _has_open(db, agent, "run_stuck"):
        return "stuck"
    return "healthy"


async def recompute_health(
    db: AsyncSession, agent: Agent, settings: HealthSettings, now: datetime
) -> bool:
    """Write the agent's health. True if it changed; the caller notifies."""
    health = await derive_health(db, agent, settings, now)
    if health == agent.health:
        return False
    agent.health = health
    return True
