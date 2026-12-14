"""The health sweep: dead agents, stuck runs and missed schedules.

Each agent or run is handled in its own savepoint, locked with SKIP LOCKED: a row another
transaction holds (a heartbeat, a command) is picked up on the next pass instead of
blocking the sweep, and a failure on one row never rolls back the others. Every change is
re-checked under the lock, because a check-in may land between the select and the lock.
"""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import partial

import structlog
from sqlalchemy import ColumnElement, Interval, and_, exists, func, literal_column, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent, ApprovalRequest, Incident, Run, Workspace
from haltwatch_server.detection.recompute import is_silent, recompute_health
from haltwatch_server.detection.settings import InvalidSchedule, count_due, effective, next_due
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.approvals import WAITING_COVER
from haltwatch_server.policy.incidents import (
    add_event,
    open_incident,
    resolve_incident,
    resolve_open_incidents,
)

log = structlog.get_logger(__name__)

SECOND = literal_column("interval '1 second'", Interval)
MINUTE = literal_column("interval '1 minute'", Interval)


async def _guarded(
    db: AsyncSession, check: str, item_id: uuid.UUID, action: Callable[[], Awaitable[bool]]
) -> bool:
    try:
        async with db.begin_nested():
            return await action()
    except DBAPIError:
        log.warning("health_check_failed", check=check, id=str(item_id), exc_info=True)
        return False
    except Exception:
        # A bug on one row (bad data, say) is logged and the check moves on.
        log.exception("health_check_error", check=check, id=str(item_id))
        return False


async def _lock_agent(db: AsyncSession, agent_id: uuid.UUID) -> Agent | None:
    return await db.scalar(
        select(Agent)
        .where(Agent.id == agent_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )


async def _workspace(db: AsyncSession, agent: Agent) -> Workspace:
    workspace = await db.get(Workspace, agent.workspace_id)
    assert workspace is not None
    return workspace


# --- dead agents ------------------------------------------------------------


async def _mark_dead(db: AsyncSession, agent_id: uuid.UUID, now: datetime) -> bool:
    agent = await _lock_agent(db, agent_id)
    if agent is None:
        return False
    settings = effective(agent, await _workspace(db, agent))
    if not is_silent(agent, settings, now):
        return False  # a check-in landed after the select
    assert agent.last_seen_at is not None
    last_seen = agent.last_seen_at.isoformat()
    # Already dead (a settings change made it silent): open the incident unless this
    # episode has one, even a resolved one; the dedupe key below makes that exact.
    incident, created = await open_incident(
        db,
        workspace_id=agent.workspace_id,
        type="agent_dead",
        severity="critical",
        summary=f"{agent.name} stopped sending check-ins",
        details={"last_seen_at": last_seen, "dead_after_s": settings.dead_after_s},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"dead:{agent.id}:{last_seen}",
    )
    changed = await recompute_health(db, agent, settings, now)
    if not (changed or created):
        return False
    await notify_changes(
        db, agent.workspace_id, [agent.id], [], incident_ids=[incident.id] if created else []
    )
    return True


async def check_dead(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """Mark silent always-on agents dead and open their incidents.

    Also picks up agents already dead with no incident for this silence: a settings change
    (always-on, a shorter dead-after) recomputes health but opens nothing. An incident opened
    since the last check-in covers the episode, even one an owner resolved by hand."""
    silence = func.coalesce(Agent.dead_after_s, Workspace.dead_after_s)
    covered = exists().where(
        Incident.agent_id == Agent.id,
        Incident.type == "agent_dead",
        Incident.opened_at >= Agent.last_seen_at,
    )
    candidates = list(
        await db.scalars(
            select(Agent.id)
            .join(Workspace, Workspace.id == Agent.workspace_id)
            .where(
                Agent.lifecycle == "always_on",
                Agent.status == "active",
                Agent.stopped_at.is_(None),
                or_(Agent.health != "dead", ~covered),
                Agent.last_seen_at.is_not(None),
                Agent.last_seen_at + SECOND.op("*", return_type=Interval)(silence) < now,
            )
            .order_by(Agent.id)
        )
    )
    marked: list[uuid.UUID] = []
    for agent_id in candidates:
        if await _guarded(db, "dead", agent_id, partial(_mark_dead, db, agent_id, now)):
            marked.append(agent_id)
    return marked


async def _recover(db: AsyncSession, agent_id: uuid.UUID, now: datetime) -> bool:
    agent = await _lock_agent(db, agent_id)
    if agent is None or agent.health not in ("dead", "unknown"):
        return False
    settings = effective(agent, await _workspace(db, agent))
    if agent.health == "unknown":
        if is_silent(agent, settings, now):
            return False  # check_dead opens the incident; recompute alone would hide it
        # Seen for the first time (watch-only agents never poll, so nothing else does this).
        changed = await recompute_health(db, agent, settings, now)
        if changed:
            await notify_changes(db, agent.workspace_id, [agent.id], [])
        return changed
    if is_silent(agent, settings, now):
        return False
    message = (
        "Agent is sending data again"
        if agent.lifecycle == "always_on"
        else "Agent is no longer always-on"
    )
    resolved = await resolve_open_incidents(
        db, type="agent_dead", agent_id=agent.id, message=message, now=now
    )
    changed = await recompute_health(db, agent, settings, now)
    if changed or resolved:
        await notify_changes(db, agent.workspace_id, [agent.id], [], incident_ids=resolved)
    return changed or bool(resolved)


async def check_recovered(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """Dead agents seen again (a watch-only agent's spans resume; an SDK agent recovers at
    once on its next poll, see heartbeat.py) or no longer always-on, and unknown agents that
    have been seen."""
    silence = func.coalesce(Agent.dead_after_s, Workspace.dead_after_s)
    candidates = list(
        await db.scalars(
            select(Agent.id)
            .join(Workspace, Workspace.id == Agent.workspace_id)
            .where(
                or_(
                    and_(
                        Agent.health == "dead",
                        or_(
                            Agent.lifecycle != "always_on",
                            Agent.last_seen_at + SECOND.op("*", return_type=Interval)(silence)
                            >= now,
                        ),
                    ),
                    and_(
                        Agent.health == "unknown",
                        Agent.last_seen_at.is_not(None),
                        or_(
                            Agent.lifecycle != "always_on",
                            Agent.last_seen_at + SECOND.op("*", return_type=Interval)(silence)
                            >= now,
                        ),
                    ),
                )
            )
            .order_by(Agent.id)
        )
    )
    recovered: list[uuid.UUID] = []
    for agent_id in candidates:
        if await _guarded(db, "recover", agent_id, partial(_recover, db, agent_id, now)):
            recovered.append(agent_id)
    return recovered


# --- stuck runs -------------------------------------------------------------


async def _mark_stuck(
    db: AsyncSession, run_id: uuid.UUID, agent_id: uuid.UUID, now: datetime
) -> bool:
    agent = await _lock_agent(db, agent_id)
    if agent is None:
        return False
    # Agents, then runs. Opening an incident only inserts a row, so it takes no lock that
    # the lock order constrains.
    run = await db.scalar(
        select(Run)
        .where(Run.id == run_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if run is None:
        return False
    waiting = await db.scalar(select(waiting_for_approval(now)).where(Run.id == run.id))
    if waiting:
        return False
    settings = effective(agent, await _workspace(db, agent))
    if (
        run.status != "running"
        or agent.status != "active"
        or agent.health == "dead"
        or run.last_activity_at >= now - timedelta(minutes=settings.stuck_after_min)
    ):
        return False
    last_activity = run.last_activity_at.isoformat()
    incident, created = await open_incident(
        db,
        workspace_id=agent.workspace_id,
        type="run_stuck",
        severity="warning",
        summary=f"Run made no progress for {settings.stuck_after_min} min",
        details={
            "run_id": str(run.id),
            "last_activity_at": last_activity,
            "stuck_after_min": settings.stuck_after_min,
        },
        now=now,
        agent_id=agent.id,
        run_id=run.id,
        dedupe_key=f"stuck:{run.id}:{last_activity}",
    )
    await recompute_health(db, agent, settings, now)
    await notify_changes(
        db, agent.workspace_id, [agent.id], [run.id], incident_ids=[incident.id] if created else []
    )
    return created


def waiting_for_approval(now: datetime) -> ColumnElement[bool]:
    """The run has a pending approval request the SDK polled within the last minute. A request
    may predate the run row, so it also matches by agent and trace."""
    return exists().where(
        ApprovalRequest.status == "pending",
        ApprovalRequest.waiting_seen_at >= now - WAITING_COVER,
        or_(
            ApprovalRequest.run_id == Run.id,
            and_(
                ApprovalRequest.agent_id == Run.agent_id,
                ApprovalRequest.trace_id == Run.trace_id,
            ),
        ),
    )


async def check_stuck(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    """Open an incident for each running run with no progress for its stuck-after time.

    A run already covered by an incident opened since its last activity (even one an owner
    resolved by hand) is skipped until it moves and stalls again."""
    limit = func.coalesce(Agent.stuck_after_min, Workspace.stuck_after_min)
    covered = exists().where(
        Incident.run_id == Run.id,
        Incident.type == "run_stuck",
        Incident.opened_at >= Run.last_activity_at,
    )
    rows = (
        await db.execute(
            select(Run.id, Run.agent_id)
            .join(Agent, Agent.id == Run.agent_id)
            .join(Workspace, Workspace.id == Agent.workspace_id)
            .where(
                Run.status == "running",
                Agent.status == "active",
                Agent.health != "dead",
                Run.last_activity_at + MINUTE.op("*", return_type=Interval)(limit) < now,
                ~covered,
                ~waiting_for_approval(now),
            )
            .order_by(Run.agent_id, Run.id)
        )
    ).all()
    flagged: list[uuid.UUID] = []
    for run_id, agent_id in rows:
        if await _guarded(db, "stuck", run_id, partial(_mark_stuck, db, run_id, agent_id, now)):
            flagged.append(run_id)
    return flagged


async def _clear_stuck(
    db: AsyncSession, incident_id: uuid.UUID, agent_id: uuid.UUID, run_id: uuid.UUID, now: datetime
) -> bool:
    agent = await _lock_agent(db, agent_id)
    if agent is None:
        return False
    incident = await db.scalar(
        select(Incident)
        .where(Incident.id == incident_id, Incident.status != "resolved")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if incident is None:
        return False
    run = await db.get(Run, run_id, populate_existing=True)
    message = "Run moved again" if run is not None and run.status == "running" else "Run ended"
    await resolve_incident(db, incident, resolution="auto", now=now, message=message)
    await recompute_health(db, agent, effective(agent, await _workspace(db, agent)), now)
    await notify_changes(db, agent.workspace_id, [agent.id], [run_id], incident_ids=[incident.id])
    return True


async def resolve_stuck(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    rows = (
        await db.execute(
            select(Incident.id, Incident.agent_id, Incident.run_id)
            .join(Run, Run.id == Incident.run_id)
            .where(
                Incident.type == "run_stuck",
                Incident.status != "resolved",
                or_(Run.status != "running", Run.last_activity_at > Incident.opened_at),
            )
            .order_by(Incident.agent_id, Incident.id)
        )
    ).all()
    resolved: list[uuid.UUID] = []
    for incident_id, agent_id, run_id in rows:
        assert agent_id is not None and run_id is not None  # stuck incidents always have both
        action = partial(_clear_stuck, db, incident_id, agent_id, run_id, now)
        if await _guarded(db, "unstuck", incident_id, action):
            resolved.append(incident_id)
    return resolved


# --- missed schedules -------------------------------------------------------

SLACK = timedelta(minutes=1)  # a run that starts a little early still meets its slot


REPEAT_EVENT_EVERY = timedelta(minutes=15)  # at most one "Missed again" event per window


async def _fold_miss(
    db: AsyncSession, agent: Agent, due: datetime, missed: int, now: datetime
) -> Incident | None:
    """Fold a missed slot into the agent's open schedule incident, if there is one.

    The caller holds the agent's lock; the incident comes next (lock order)."""
    incident = await db.scalar(
        select(Incident)
        .where(
            Incident.agent_id == agent.id,
            Incident.type == "schedule_missed",
            Incident.status != "resolved",
        )
        .order_by(Incident.id.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if incident is None:
        return None
    details = dict(incident.details)  # a new dict, so the JSONB change is saved
    count = int(details.get("missed_count", 1)) + missed
    details["missed_count"] = count
    details["last_due_at"] = due.isoformat()
    last_event = details.get("last_miss_event_at")
    write_event = (
        not isinstance(last_event, str)
        or datetime.fromisoformat(last_event) <= now - REPEAT_EVENT_EVERY
    )
    if write_event:
        details["last_miss_event_at"] = now.isoformat()
    incident.details = details
    await db.flush()
    if write_event:
        await add_event(
            db,
            incident.id,
            kind="action",
            message=f"Missed again at {due:%H:%M} UTC ({count} missed)",
            details={"missed_count": count, "due_at": due.isoformat()},
            now=now,
        )
    return incident


async def _check_slot(db: AsyncSession, agent_id: uuid.UUID, now: datetime) -> bool:
    agent = await _lock_agent(db, agent_id)
    if agent is None:
        return False
    due = agent.next_due_at
    grace = timedelta(minutes=agent.schedule_grace_min)
    if agent.lifecycle != "scheduled" or agent.status != "active" or due is None:
        return False
    if due + grace >= now:
        return False
    if agent.schedule is None:
        agent.next_due_at = None
        return False
    try:
        ran = await db.scalar(
            select(exists().where(Run.agent_id == agent.id, Run.started_at >= due - SLACK))
        )
        if ran:
            agent.next_due_at = next_due(agent.schedule, now)
            return False
        missed = max(1, count_due(agent.schedule, due, now - grace))
        agent.next_due_at = next_due(agent.schedule, now)
    except InvalidSchedule:
        log.warning("schedule_unreadable", agent_id=str(agent.id))
        return False
    folded = await _fold_miss(db, agent, due, missed, now)
    if folded is not None:
        await notify_changes(db, agent.workspace_id, [agent.id], [], incident_ids=[folded.id])
        return False
    summary = f"{agent.name}: scheduled run didn't start"
    if missed > 1:
        summary += f" ({missed} runs missed)"
    incident, created = await open_incident(
        db,
        workspace_id=agent.workspace_id,
        type="schedule_missed",
        severity="warning",
        summary=summary,
        details={
            "due_at": due.isoformat(),
            "grace_min": agent.schedule_grace_min,
            "missed_count": missed,
            "last_due_at": due.isoformat(),
        },
        now=now,
        agent_id=agent.id,
        dedupe_key=f"schedule:{agent.id}:{due.isoformat()}",
    )
    await notify_changes(
        db, agent.workspace_id, [agent.id], [], incident_ids=[incident.id] if created else []
    )
    return created


async def check_schedules(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    candidates = list(
        await db.scalars(
            select(Agent.id)
            .where(
                Agent.lifecycle == "scheduled",
                Agent.status == "active",
                Agent.next_due_at.is_not(None),
                Agent.next_due_at + MINUTE.op("*", return_type=Interval)(Agent.schedule_grace_min)
                < now,
            )
            .order_by(Agent.id)
        )
    )
    flagged: list[uuid.UUID] = []
    for agent_id in candidates:
        if await _guarded(db, "schedule", agent_id, partial(_check_slot, db, agent_id, now)):
            flagged.append(agent_id)
    return flagged


async def _clear_missed(
    db: AsyncSession, incident_id: uuid.UUID, agent_id: uuid.UUID, now: datetime
) -> bool:
    agent = await _lock_agent(db, agent_id)
    if agent is None:
        return False
    incident = await db.scalar(
        select(Incident)
        .where(Incident.id == incident_id, Incident.status != "resolved")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if incident is None or not isinstance(incident.details.get("due_at"), str):
        return False
    try:
        due = datetime.fromisoformat(incident.details["due_at"])
    except ValueError:
        log.warning("schedule_incident_unreadable", incident_id=str(incident_id))
        return False
    ran = await db.scalar(
        select(exists().where(Run.agent_id == agent.id, Run.started_at >= due - SLACK))
    )
    if not ran:
        return False
    await resolve_incident(
        db, incident, resolution="auto", now=now, message="Scheduled run started"
    )
    await notify_changes(db, agent.workspace_id, [agent.id], [], incident_ids=[incident.id])
    return True


async def resolve_schedules(db: AsyncSession, now: datetime) -> list[uuid.UUID]:
    rows = (
        await db.execute(
            select(Incident.id, Incident.agent_id)
            .where(Incident.type == "schedule_missed", Incident.status != "resolved")
            .order_by(Incident.agent_id, Incident.id)
        )
    ).all()
    resolved: list[uuid.UUID] = []
    for incident_id, agent_id in rows:
        if agent_id is None:
            continue
        action = partial(_clear_missed, db, incident_id, agent_id, now)
        if await _guarded(db, "schedule_met", incident_id, action):
            resolved.append(incident_id)
    return resolved


async def sweep(db: AsyncSession, now: datetime) -> None:
    """One pass. Resolves run before checks, so a run that moved and stalled again gets a
    fresh incident in the same pass."""
    await check_recovered(db, now)
    await check_dead(db, now)
    await resolve_stuck(db, now)
    await check_stuck(db, now)
    await resolve_schedules(db, now)
    await check_schedules(db, now)
