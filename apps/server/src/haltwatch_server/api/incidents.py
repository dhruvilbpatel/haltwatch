"""Incidents: list, summary, detail with events, acknowledge and resolve."""

import uuid
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.api.pagination import (
    DEFAULT_LIMIT,
    Limit,
    decode_cursor,
    encode_cursor,
    parse_aware_datetime,
    parse_uuid,
)
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    Budget,
    Incident,
    IncidentEvent,
    Notification,
    NotificationChannel,
    User,
)
from haltwatch_server.db.models.control import INCIDENT_STATUSES
from haltwatch_server.db.scoped import (
    WorkspaceAccess,
    get_incident,
    get_workspace_for_user,
    select_incidents,
)
from haltwatch_server.detection.recompute import recompute_health
from haltwatch_server.detection.settings import effective
from haltwatch_server.errors import InvalidInputError
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.control import lock_agents
from haltwatch_server.policy.incidents import acknowledge_incident, resolve_incident

HEALTH_TYPES = ("agent_dead", "run_stuck", "schedule_missed")

router = APIRouter(prefix="/api/workspaces/{workspace_id}/incidents", tags=["incidents"])
Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
IncidentType = Literal[
    "budget_exceeded", "agent_dead", "run_stuck", "schedule_missed", "loop_detected", "other"
]


class AgentRef(BaseModel):
    id: uuid.UUID
    name: str


class IncidentOut(BaseModel):
    id: uuid.UUID
    type: str
    severity: str
    status: str
    summary: str
    agent: AgentRef | None
    run_id: uuid.UUID | None
    opened_at: datetime
    acknowledged_at: datetime | None
    resolved_at: datetime | None
    resolution: str | None
    action_taken: str | None
    notified_at: datetime | None
    told: Literal["sent", "pending", "failed", "nobody", "digest"]


class IncidentPage(BaseModel):
    items: list[IncidentOut]
    next_cursor: str | None


class IncidentSummary(BaseModel):
    open: int
    acknowledged: int


class EventOut(BaseModel):
    id: uuid.UUID
    at: datetime
    kind: str
    actor_type: str
    actor_email: str | None
    message: str


class BudgetRef(BaseModel):
    id: uuid.UUID
    period: str
    limit: Decimal
    currency: str
    agent_id: uuid.UUID | None


class DeliveryOut(BaseModel):
    user_email: str
    channel_type: str
    kind: str
    status: str
    attempts: int
    sent_at: datetime | None
    edited_at: datetime | None
    last_error: str | None


class IncidentDetail(BaseModel):
    incident: IncidentOut
    details: dict[str, Any]
    events: list[EventOut]
    budget: BudgetRef | None
    deliveries: list[DeliveryOut]


class ResolveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: Note | None = None


def _told(found: set[str]) -> Literal["sent", "pending", "failed", "nobody", "digest"]:
    if "sent" in found:
        return "sent"
    if "pending" in found:
        return "pending"
    if found and found <= {"digested"}:
        return "digest"
    if found:
        return "failed"  # failed or skipped
    return "nobody"


async def _outs(db: AsyncSession, incidents: list[Incident]) -> list[IncidentOut]:
    agent_ids = {i.agent_id for i in incidents if i.agent_id}
    names = (
        dict((await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))).all())
        if agent_ids
        else {}
    )
    ids = [i.id for i in incidents]
    statuses: dict[uuid.UUID, set[str]] = defaultdict(set)
    if ids:
        for incident_id, status in await db.execute(
            select(Notification.incident_id, Notification.status).where(
                Notification.incident_id.in_(ids), Notification.kind == "alert"
            )
        ):
            if incident_id is not None:
                statuses[incident_id].add(status)
    return [
        IncidentOut(
            id=i.id,
            type=i.type,
            severity=i.severity,
            status=i.status,
            summary=i.summary,
            agent=AgentRef(id=i.agent_id, name=names[i.agent_id])
            if i.agent_id and i.agent_id in names
            else None,
            run_id=i.run_id,
            opened_at=i.opened_at,
            acknowledged_at=i.acknowledged_at,
            resolved_at=i.resolved_at,
            resolution=i.resolution,
            action_taken=i.action_taken,
            notified_at=i.notified_at,
            told=_told(statuses[i.id]),
        )
        for i in incidents
    ]


def _statuses(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    wanted = [part.strip() for part in raw.split(",") if part.strip()]
    unknown = [s for s in wanted if s not in INCIDENT_STATUSES]
    if unknown:
        raise InvalidInputError(f"Unknown status: {', '.join(unknown)}")
    return wanted


@router.get("/summary")
async def incident_summary(
    workspace_id: uuid.UUID, current: AuthUser, db: DbSession
) -> IncidentSummary:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    rows = await db.execute(
        select_incidents(access)
        .with_only_columns(Incident.status, func.count())
        .where(Incident.status.in_(("open", "acknowledged")))
        .group_by(Incident.status)
    )
    counts = dict(rows.all())
    return IncidentSummary(open=counts.get("open", 0), acknowledged=counts.get("acknowledged", 0))


@router.get("")
async def list_incidents(
    workspace_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    status: str | None = None,
    type: IncidentType | None = None,
    agent_id: uuid.UUID | None = None,
    cursor: str | None = None,
    limit: Limit = DEFAULT_LIMIT,
) -> IncidentPage:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    stmt = select_incidents(access).order_by(Incident.opened_at.desc(), Incident.id.desc())
    if (statuses := _statuses(status)) is not None:
        stmt = stmt.where(Incident.status.in_(statuses))
    if type is not None:
        stmt = stmt.where(Incident.type == type)
    if agent_id is not None:
        stmt = stmt.where(Incident.agent_id == agent_id)
    if cursor:
        opened_text, id_text = decode_cursor(cursor, 2)
        opened, last_id = parse_aware_datetime(opened_text), parse_uuid(id_text)
        stmt = stmt.where(
            or_(
                Incident.opened_at < opened,
                and_(Incident.opened_at == opened, Incident.id < last_id),
            )
        )
    incidents = list(await db.scalars(stmt.limit(limit + 1)))
    next_cursor = None
    if len(incidents) > limit:
        last = incidents[limit - 1]
        next_cursor = encode_cursor(last.opened_at.isoformat(), str(last.id))
    return IncidentPage(items=await _outs(db, incidents[:limit]), next_cursor=next_cursor)


@router.get("/{incident_id}")
async def incident_detail(
    workspace_id: uuid.UUID, incident_id: uuid.UUID, current: AuthUser, db: DbSession
) -> IncidentDetail:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    incident = await get_incident(db, access, incident_id)
    rows = await db.execute(
        select(IncidentEvent, User.email)
        .outerjoin(User, User.id == IncidentEvent.actor_id)
        .where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.at, IncidentEvent.id)
    )
    events = [
        EventOut(
            id=event.id,
            at=event.at,
            kind=event.kind,
            actor_type=event.actor_type,
            actor_email=email if event.actor_type == "user" else None,
            message=event.message,
        )
        for event, email in rows
    ]
    budget = None
    if raw := incident.details.get("budget_id"):
        found = await db.scalar(
            select(Budget).where(
                Budget.id == uuid.UUID(raw), Budget.workspace_id == access.workspace.id
            )
        )
        if found is not None:
            budget = BudgetRef(
                id=found.id,
                period=found.period,
                limit=found.limit_amount,
                currency=found.currency,
                agent_id=found.agent_id,
            )
    delivery_rows = await db.execute(
        select(Notification, NotificationChannel.type, User.email)
        .join(NotificationChannel, NotificationChannel.id == Notification.channel_id)
        .join(User, User.id == NotificationChannel.user_id)
        .where(Notification.incident_id == incident.id)
        .order_by(Notification.created_at, Notification.id)
    )
    deliveries = [
        DeliveryOut(
            user_email=email,
            channel_type=channel_type,
            kind=n.kind,
            status=n.status,
            attempts=n.attempts,
            sent_at=n.sent_at,
            edited_at=n.edited_at,
            last_error=n.last_error,
        )
        for n, channel_type, email in delivery_rows
    ]
    [out] = await _outs(db, [incident])
    return IncidentDetail(
        incident=out, details=incident.details, events=events, budget=budget, deliveries=deliveries
    )


async def _changed(
    db: AsyncSession,
    access: WorkspaceAccess,
    current: AuthUser,
    request: Request,
    incident: Incident,
    action: str,
    details: dict[str, Any] | None = None,
) -> IncidentOut:
    await record(
        db,
        action=action,
        actor_type="user",
        actor_id=current.user.id,
        organization_id=access.workspace.organization_id,
        workspace_id=access.workspace.id,
        target_type="incident",
        target_id=str(incident.id),
        ip=client_ip(request),
        details=details,
    )
    await notify_changes(db, access.workspace.id, [], [], incident_ids=[incident.id])
    await db.commit()
    [out] = await _outs(db, [incident])
    return out


@router.post("/{incident_id}/acknowledge")
async def acknowledge(
    workspace_id: uuid.UUID,
    incident_id: uuid.UUID,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> IncidentOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    incident = await get_incident(db, access, incident_id)
    await acknowledge_incident(db, incident, current.user, utcnow())
    return await _changed(db, access, current, request, incident, "incident.acknowledged")


@router.post("/{incident_id}/resolve")
async def resolve(
    workspace_id: uuid.UUID,
    incident_id: uuid.UUID,
    body: ResolveBody,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> IncidentOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    incident = await get_incident(db, access, incident_id)
    now = utcnow()
    health_agent: Agent | None = None
    if incident.agent_id is not None and incident.type in HEALTH_TYPES:
        [health_agent] = await lock_agents(db, [incident.agent_id])  # agents first: lock order
        await db.refresh(incident)
    await resolve_incident(
        db, incident, resolution="manual", now=now, user=current.user, note=body.note
    )
    if health_agent is not None:
        # Health derives from open incidents, so a hand resolve may clear "stuck" or "dead".
        settings = effective(health_agent, access.workspace)
        await recompute_health(db, health_agent, settings, now)
        await notify_changes(db, access.workspace.id, [health_agent.id], [])
    return await _changed(
        db, access, current, request, incident, "incident.resolved", {"note": body.note}
    )
