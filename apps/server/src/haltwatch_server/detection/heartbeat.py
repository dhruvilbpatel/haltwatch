"""The control poll is the heartbeat."""

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent, Workspace
from haltwatch_server.detection.recompute import recompute_health
from haltwatch_server.detection.settings import effective
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.incidents import resolve_open_incidents

# Healthy and stuck agents stay as they are on a check-in; these may change.
RECOVERING = frozenset({"dead", "stopped", "unknown"})


async def record_heartbeat(
    db: AsyncSession, agent: Agent, workspace: Workspace, *, shutdown: bool, now: datetime
) -> None:
    """Record a check-in from the agent. The caller holds the agent's row lock."""
    previous = agent.health
    agent.last_seen_at = now
    if shutdown:
        agent.stopped_at = now
    elif agent.stopped_at is not None:
        agent.stopped_at = None
    if not shutdown and previous not in RECOVERING:
        return  # the common case: one UPDATE, nothing else
    resolved: list[uuid.UUID] = []
    if previous == "dead":
        resolved = await resolve_open_incidents(
            db,
            type="agent_dead",
            agent_id=agent.id,
            message="Agent shut down cleanly" if shutdown else "Check-ins resumed",
            now=now,
        )
    changed = await recompute_health(db, agent, effective(agent, workspace), now)
    if changed or resolved:
        await notify_changes(db, agent.workspace_id, [agent.id], [], incident_ids=resolved)
