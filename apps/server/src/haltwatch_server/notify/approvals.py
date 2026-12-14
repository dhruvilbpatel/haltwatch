"""Approval requests → outbox rows. Called inside the caller's
transaction, after the agent and the request are locked."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import case, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import (
    Agent,
    ApprovalRequest,
    Notification,
    Run,
    User,
    Workspace,
)
from haltwatch_server.notify import tokens
from haltwatch_server.notify.alerts import wake_sender
from haltwatch_server.notify.eligibility import approval_recipients

# What the agent is told when a kill denies its pending requests; the renderer matches on it.
KILLED_REASON = "Denied: the agent was killed"


def approval_path(workspace_id: uuid.UUID, request_id: uuid.UUID) -> str:
    return f"/w/{workspace_id}/approvals/{request_id}"


async def queue_requests(db: AsyncSession, request: ApprovalRequest, now: datetime) -> int:
    channels = await approval_recipients(db, request.workspace_id)
    for channel in channels:
        await db.execute(
            insert(Notification)
            .values(
                channel_id=channel.id,
                approval_request_id=request.id,
                workspace_id=request.workspace_id,
                kind="approval",
                run_after=now,
            )
            .on_conflict_do_nothing(
                index_elements=["approval_request_id", "channel_id"],
                index_where=text("kind = 'approval'"),
            )
        )
    if channels:
        await wake_sender(db)
    return len(channels)


async def mark_final(db: AsyncSession, request: ApprovalRequest, now: datetime) -> None:
    """The request ended: every sent message gets one last edit without buttons.

    Pending rows are marked too, keeping their back-off: one not yet sent is skipped by the
    sender, and one whose send is in flight gets its final edit once the send is recorded.
    The rows are marked before the tokens are voided, so tokens a sender mints meanwhile
    are voided by that final edit."""
    note_ids = list(
        await db.scalars(
            select(Notification.id)
            .where(Notification.approval_request_id == request.id, Notification.kind == "approval")
            .order_by(Notification.id)
        )
    )
    if not note_ids:
        return
    await db.execute(
        update(Notification)
        .where(Notification.id.in_(note_ids), Notification.status.in_(("pending", "sent")))
        .values(
            sync_pending=True,
            run_after=case((Notification.status == "sent", now), else_=Notification.run_after),
        )
        .execution_options(synchronize_session=False)
    )
    for note_id in note_ids:
        await tokens.void_open(db, note_id, now)
    await wake_sender(db)


@dataclass(frozen=True)
class ApprovalView:
    request_id: uuid.UUID
    workspace_id: uuid.UUID
    agent_id: uuid.UUID
    agent_name: str
    tool_name: str
    status: str
    preview: dict[str, Any] | None
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by: str | None
    decided_via: str | None
    reason: str | None
    time_zone: str
    run_started_at: datetime | None
    public_url: str | None


async def load_approval_view(
    db: AsyncSession, notification: Notification, *, public_url: str | None, now: datetime
) -> ApprovalView:
    assert notification.approval_request_id is not None
    request = await db.get(
        ApprovalRequest, notification.approval_request_id, populate_existing=True
    )
    assert request is not None
    agent_name = await db.scalar(select(Agent.name).where(Agent.id == request.agent_id))
    time_zone = await db.scalar(
        select(Workspace.time_zone).where(Workspace.id == request.workspace_id)
    )
    decided_by = (
        await db.scalar(select(User.email).where(User.id == request.decided_by))
        if request.decided_by
        else None
    )
    run_started = None
    if request.run_id is not None:
        run_started = await db.scalar(select(Run.started_at).where(Run.id == request.run_id))
    elif request.trace_id is not None:
        run_started = await db.scalar(
            select(Run.started_at).where(
                Run.agent_id == request.agent_id, Run.trace_id == request.trace_id
            )
        )
    return ApprovalView(
        request_id=request.id,
        workspace_id=request.workspace_id,
        agent_id=request.agent_id,
        agent_name=agent_name or "agent",
        tool_name=request.tool_name,
        status=request.status,
        preview=None if request.preview_wiped_at else request.preview or {},
        requested_at=request.requested_at,
        expires_at=request.expires_at,
        decided_at=request.decided_at,
        decided_by=decided_by,
        decided_via=request.decided_via,
        reason=request.reason,
        time_zone=time_zone or "UTC",
        run_started_at=run_started,
        public_url=public_url,
    )
