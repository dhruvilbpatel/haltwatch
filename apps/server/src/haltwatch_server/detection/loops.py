"""Loop detection: the same tool called with the same input too often in one run.

Two phases, like budget exhaustion: the ingest writer calls find_loops inside its
transaction (it only inserts incidents, so it takes no lock the lock order constrains), and
the ingest endpoint calls apply_loop for each returned incident after committing.
"""

import uuid
from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent, Incident, Run, Span, Workspace
from haltwatch_server.detection.settings import effective
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.control import issue_command, lock_agents
from haltwatch_server.policy.incidents import add_event, open_incident

WATCH_ONLY_NOTE = "This agent connects through OpenTelemetry, so Haltwatch can't pause it."


async def find_loops(
    db: AsyncSession, workspace_id: uuid.UUID, run_ids: Iterable[uuid.UUID], now: datetime
) -> list[uuid.UUID]:
    ids = sorted(set(run_ids))
    if not ids:
        return []
    rows = (
        await db.execute(
            select(Run, Agent, Workspace)
            .join(Agent, Agent.id == Run.agent_id)
            .join(Workspace, Workspace.id == Agent.workspace_id)
            .where(Run.id.in_(ids), Run.workspace_id == workspace_id)
            .order_by(Run.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    matched: list[uuid.UUID] = []
    for run, agent, workspace in rows:
        threshold = effective(agent, workspace).loop_threshold
        if threshold == 0:
            continue
        # Span start times are never before the run's start, which keeps partition pruning.
        since = run.loop_checked_from or run.started_at
        counts = (
            await db.execute(
                select(Span.tool_name, Span.tool_input_fp, func.count())
                .where(
                    Span.workspace_id == workspace_id,
                    Span.run_id == run.id,
                    Span.kind == "tool",
                    Span.tool_input_fp.is_not(None),
                    Span.start_time >= since,
                )
                .group_by(Span.tool_name, Span.tool_input_fp)
                .having(func.count() >= threshold)
                .order_by(Span.tool_name, Span.tool_input_fp)
            )
        ).all()
        episode = run.loop_checked_from.isoformat() if run.loop_checked_from else "start"
        sdk = agent.connection == "sdk"
        for tool_name, fingerprint, count in counts:
            incident, created = await open_incident(
                db,
                workspace_id=workspace_id,
                type="loop_detected",
                severity="critical" if sdk else "warning",
                summary=f"Loop: {tool_name or 'a tool'} called {count} times with the same input",
                details={
                    "run_id": str(run.id),
                    "tool_name": tool_name,
                    "tool_input_fp": fingerprint,
                    "count": count,
                    "threshold": threshold,
                },
                now=now,
                agent_id=agent.id,
                run_id=run.id,
                dedupe_key=f"loop:{run.id}:{tool_name or ''}:{fingerprint}:{episode}",
                action_taken="Paused the agent" if sdk else "Alert only",
            )
            if created and not sdk:
                await add_event(db, incident.id, kind="note", message=WATCH_ONLY_NOTE, now=now)
            if incident.status != "resolved":
                matched.append(incident.id)
    return matched


async def apply_loop(db: AsyncSession, incident_id: uuid.UUID, now: datetime) -> bool:
    """Pause the incident's SDK agent, once. Idempotent; never commits.

    Lock order: the agent, then the incident (as apply_exhaustion)."""
    incident = await db.get(Incident, incident_id, populate_existing=True)
    if incident is None or incident.agent_id is None or incident.details.get("applied"):
        return False
    connection = await db.scalar(select(Agent.connection).where(Agent.id == incident.agent_id))
    if connection != "sdk":
        return False
    [agent] = await lock_agents(db, [incident.agent_id])
    locked = await db.scalar(
        select(Incident)
        .where(Incident.id == incident_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None or locked.status == "resolved" or locked.details.get("applied"):
        return False
    locked.details = locked.details | {"applied": True}  # a new dict, so JSONB is flushed
    changed = False
    # Ingest still accepts an archived agent's spans, but issue_command refuses to pause it.
    if agent.status != "archived":
        result = await issue_command(
            db,
            agent,
            "pause",
            source="system",
            issued_by=None,
            reason=locked.summary,
            idempotency_key=f"loop:{locked.id}",
            now=now,
            incident_id=locked.id,
            cause="loop",
            incident_message=f"Paused {agent.name}",
        )
        changed = result.changed
    if not changed:
        locked.action_taken = f"None: the agent was already {agent.status}"
        await add_event(
            db, locked.id, kind="note", message=f"{agent.name} was already {agent.status}", now=now
        )
        await notify_changes(db, agent.workspace_id, [agent.id], [], incident_ids=[locked.id])
    return changed
