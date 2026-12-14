"""Opening, annotating, acknowledging and resolving incidents."""

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Incident, IncidentEvent, User
from haltwatch_server.errors import ConflictError
from haltwatch_server.notify.alerts import incident_changed

Resolution = Literal["manual", "period_reset", "auto"]
EventKind = Literal["opened", "action", "acknowledged", "resolved", "note", "notified"]
ActorType = Literal["system", "user", "agent"]


async def add_event(
    db: AsyncSession,
    incident_id: uuid.UUID,
    *,
    kind: EventKind,
    message: str,
    actor_type: ActorType = "system",
    actor_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> IncidentEvent:
    event = IncidentEvent(
        incident_id=incident_id,
        at=now or utcnow(),
        kind=kind,
        actor_type=actor_type,
        actor_id=actor_id,
        message=message[:1000],
        details=details or {},
    )
    db.add(event)
    await db.flush()
    if kind != "notified":
        await incident_changed(db, incident_id, event)
    return event


async def open_incident(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    type: str,
    severity: str,
    summary: str,
    details: dict[str, Any],
    now: datetime,
    agent_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    dedupe_key: str | None = None,
    action_taken: str | None = None,
) -> tuple[Incident, bool]:
    """The incident and whether this call created it. With a dedupe key, a second call returns
    the first incident (even a resolved one) and writes nothing."""
    stmt = (
        insert(Incident)
        .values(
            workspace_id=workspace_id,
            agent_id=agent_id,
            run_id=run_id,
            type=type,
            severity=severity,
            summary=summary[:300],
            details=details,
            dedupe_key=dedupe_key,
            opened_at=now,
            action_taken=action_taken,
        )
        .on_conflict_do_nothing(index_elements=["dedupe_key"])
        .returning(Incident.id)
    )
    new_id = (await db.execute(stmt)).scalar_one_or_none()
    if new_id is None:
        existing = await db.scalar(
            select(Incident)
            .where(Incident.dedupe_key == dedupe_key)
            .execution_options(populate_existing=True)
        )
        assert existing is not None  # the conflicting row is committed or ours
        return existing, False
    incident = await db.get(Incident, new_id)
    assert incident is not None
    await add_event(db, incident.id, kind="opened", message=summary, now=now)
    return incident, True


async def acknowledge_incident(
    db: AsyncSession, incident: Incident, user: User, now: datetime
) -> None:
    if incident.status != "open":
        raise ConflictError("Only open incidents can be acknowledged")
    incident.status = "acknowledged"
    incident.acknowledged_at = now
    incident.acknowledged_by = user.id
    await add_event(
        db,
        incident.id,
        kind="acknowledged",
        message=f"Acknowledged by {user.email}",
        actor_type="user",
        actor_id=user.id,
        now=now,
    )


async def resolve_incident(
    db: AsyncSession,
    incident: Incident,
    *,
    resolution: Resolution,
    now: datetime,
    user: User | None = None,
    note: str | None = None,
    message: str | None = None,
) -> None:
    if incident.status == "resolved":
        raise ConflictError("This incident is already resolved")
    incident.status = "resolved"
    incident.resolved_at = now
    incident.resolved_by = user.id if user is not None else None
    incident.resolution = resolution
    if user is not None:
        text = f"Resolved by {user.email}" + (f": {note}" if note else "")
    elif message is not None:
        text = message
    else:
        text = "Resolved at period reset"
    await add_event(
        db,
        incident.id,
        kind="resolved",
        message=text,
        actor_type="user" if user is not None else "system",
        actor_id=user.id if user is not None else None,
        now=now,
    )


async def resolve_open_incidents(
    db: AsyncSession,
    *,
    type: str,
    message: str,
    now: datetime,
    agent_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Resolve (`auto`) every unresolved incident of this type for the agent or run.

    Lock order: the caller holds the agent's row; incidents come next."""
    if agent_id is None and run_id is None:
        raise ValueError("Pass agent_id or run_id: this would resolve every workspace's incidents")
    stmt = select(Incident).where(Incident.type == type, Incident.status != "resolved")
    if agent_id is not None:
        stmt = stmt.where(Incident.agent_id == agent_id)
    if run_id is not None:
        stmt = stmt.where(Incident.run_id == run_id)
    incidents = list(
        await db.scalars(
            stmt.order_by(Incident.id).with_for_update().execution_options(populate_existing=True)
        )
    )
    for incident in incidents:
        await resolve_incident(db, incident, resolution="auto", now=now, message=message)
    return [incident.id for incident in incidents]
