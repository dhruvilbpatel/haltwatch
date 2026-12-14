"""Approvals for the dashboard: list, summary, detail, approve, deny."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from pydantic import AwareDatetime, BaseModel, StringConstraints
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.deps import DbSession
from haltwatch_server.api.incidents import AgentRef, DeliveryOut
from haltwatch_server.api.pagination import (
    DEFAULT_LIMIT,
    Limit,
    decode_cursor,
    encode_cursor,
    parse_aware_datetime,
    parse_uuid,
)
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    ApprovalRequest,
    Notification,
    NotificationChannel,
    Run,
    User,
)
from haltwatch_server.db.scoped import (
    WorkspaceAccess,
    get_approval,
    get_run,
    get_workspace_for_user,
    select_approvals,
)
from haltwatch_server.errors import ApprovalDecidedError, ApprovalExpiredError, InvalidInputError
from haltwatch_server.policy.approvals import already_text, decide

router = APIRouter(prefix="/api/workspaces/{workspace_id}/approvals", tags=["approvals"])
FINAL = ("approved", "denied", "expired")
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class ApprovalOut(BaseModel):
    id: uuid.UUID
    agent: AgentRef
    tool_name: str
    summary: str
    status: str
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by_email: str | None
    decided_via: str | None
    reason: str | None
    run_id: uuid.UUID | None


class ApprovalPage(BaseModel):
    items: list[ApprovalOut]
    next_cursor: str | None


class ApprovalSummary(BaseModel):
    pending: int


class ApprovalDetail(BaseModel):
    approval: ApprovalOut
    preview: dict[str, Any] | None
    preview_wiped_at: datetime | None
    rule_pattern: str
    timeout_s: int
    trace_id: str | None
    waiting_seen_at: datetime | None
    deliveries: list[DeliveryOut]


class DenyBody(BaseModel):
    reason: Reason | None = None


def _statuses(value: str | None) -> list[str] | None:
    if value is None or value == "":
        return None
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts or any(p not in ("pending", *FINAL) for p in parts):
        raise InvalidInputError("status: use pending, or a list of approved, denied, expired")
    return parts


async def _outs(db: AsyncSession, requests: list[ApprovalRequest]) -> list[ApprovalOut]:
    agent_ids = {r.agent_id for r in requests}
    names = (
        dict((await db.execute(select(Agent.id, Agent.name).where(Agent.id.in_(agent_ids)))).all())
        if agent_ids
        else {}
    )
    user_ids = {r.decided_by for r in requests if r.decided_by}
    emails = (
        dict((await db.execute(select(User.id, User.email).where(User.id.in_(user_ids)))).all())
        if user_ids
        else {}
    )
    by_trace: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    traced = {(r.agent_id, r.trace_id) for r in requests if r.run_id is None and r.trace_id}
    if traced:
        found = await db.execute(
            select(Run.agent_id, Run.trace_id, Run.id).where(
                Run.agent_id.in_({a for a, _ in traced}),
                Run.trace_id.in_({t for _, t in traced}),
            )
        )
        by_trace = {(a, t): i for a, t, i in found if (a, t) in traced}
    out = []
    for r in requests:
        run_id = r.run_id
        if run_id is None and r.trace_id:
            run_id = by_trace.get((r.agent_id, r.trace_id))
        out.append(
            ApprovalOut(
                id=r.id,
                agent=AgentRef(id=r.agent_id, name=names.get(r.agent_id, "agent")),
                tool_name=r.tool_name,
                summary=r.summary,
                status=r.status,
                requested_at=r.requested_at,
                expires_at=r.expires_at,
                decided_at=r.decided_at,
                decided_by_email=emails.get(r.decided_by) if r.decided_by else None,
                decided_via=r.decided_via,
                reason=r.reason,
                run_id=run_id,
            )
        )
    return out


async def _detail(db: AsyncSession, request: ApprovalRequest) -> ApprovalDetail:
    rows = await db.execute(
        select(Notification, NotificationChannel.type, User.email)
        .join(NotificationChannel, NotificationChannel.id == Notification.channel_id)
        .join(User, User.id == NotificationChannel.user_id)
        .where(Notification.approval_request_id == request.id)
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
        for n, channel_type, email in rows
    ]
    [out] = await _outs(db, [request])
    return ApprovalDetail(
        approval=out,
        preview=None if request.preview_wiped_at else request.preview,
        preview_wiped_at=request.preview_wiped_at,
        rule_pattern=request.rule_pattern,
        timeout_s=request.timeout_s,
        trace_id=request.trace_id,
        waiting_seen_at=request.waiting_seen_at,
        deliveries=deliveries,
    )


@router.get("/summary")
async def approval_summary(
    workspace_id: uuid.UUID, current: AuthUser, db: DbSession
) -> ApprovalSummary:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    count = await db.scalar(
        select_approvals(access)
        .with_only_columns(func.count())
        .where(ApprovalRequest.status == "pending")
    )
    return ApprovalSummary(pending=int(count or 0))


@router.get("")
async def list_approvals(
    workspace_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    status: str | None = None,
    agent_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    to: AwareDatetime | None = None,
    cursor: str | None = None,
    limit: Limit = DEFAULT_LIMIT,
) -> ApprovalPage:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    stmt = select_approvals(access).order_by(
        ApprovalRequest.requested_at.desc(), ApprovalRequest.id.desc()
    )
    if (statuses := _statuses(status)) is not None:
        stmt = stmt.where(ApprovalRequest.status.in_(statuses))
    if agent_id is not None:
        stmt = stmt.where(ApprovalRequest.agent_id == agent_id)
    if run_id is not None:
        run = await get_run(db, access, run_id)
        stmt = stmt.where(
            or_(
                ApprovalRequest.run_id == run.id,
                and_(
                    ApprovalRequest.agent_id == run.agent_id,
                    ApprovalRequest.trace_id == run.trace_id,
                ),
            )
        )
    if from_ is not None:
        stmt = stmt.where(ApprovalRequest.requested_at >= from_)
    if to is not None:
        stmt = stmt.where(ApprovalRequest.requested_at < to)
    if cursor:
        at_text, id_text = decode_cursor(cursor, 2)
        at, last_id = parse_aware_datetime(at_text), parse_uuid(id_text)
        stmt = stmt.where(
            or_(
                ApprovalRequest.requested_at < at,
                and_(ApprovalRequest.requested_at == at, ApprovalRequest.id < last_id),
            )
        )
    rows = list(await db.scalars(stmt.limit(limit + 1)))
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = encode_cursor(last.requested_at.isoformat(), str(last.id))
    return ApprovalPage(items=await _outs(db, rows[:limit]), next_cursor=next_cursor)


@router.get("/{approval_id}")
async def approval_detail(
    workspace_id: uuid.UUID, approval_id: uuid.UUID, current: AuthUser, db: DbSession
) -> ApprovalDetail:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    return await _detail(db, await get_approval(db, access, approval_id))


async def _decide(
    db: AsyncSession,
    access: WorkspaceAccess,
    current: AuthUser,
    approval_id: uuid.UUID,
    outcome: Literal["approved", "denied"],
    reason: str | None,
) -> ApprovalDetail:
    access.require_write()
    request = await get_approval(db, access, approval_id)
    decision = await decide(
        db, request.id, outcome, user=current.user, via="dashboard", reason=reason, now=utcnow()
    )
    await db.commit()  # an expiry noticed here is kept
    if not decision.changed:
        text = already_text(decision.request, decision.decided_by, access.workspace.time_zone)
        if decision.request.status == "expired":
            raise ApprovalExpiredError(text)
        raise ApprovalDecidedError(text)
    return await _detail(db, decision.request)


@router.post("/{approval_id}/approve")
async def approve(
    workspace_id: uuid.UUID, approval_id: uuid.UUID, current: AuthUser, db: DbSession
) -> ApprovalDetail:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    return await _decide(db, access, current, approval_id, "approved", None)


@router.post("/{approval_id}/deny")
async def deny(
    workspace_id: uuid.UUID,
    approval_id: uuid.UUID,
    body: DenyBody,
    current: AuthUser,
    db: DbSession,
) -> ApprovalDetail:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    return await _decide(db, access, current, approval_id, "denied", body.reason)
