"""Approval requests: create or attach, status, decisions, expiry, kill.

The only module that moves a request out of `pending`. Every path locks the agent first,
then the request."""

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.db.models import Agent, ApprovalRequest, Run, User, Workspace
from haltwatch_server.errors import ForbiddenError, NotFoundError
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.notify.approvals import KILLED_REASON, mark_final, queue_requests
from haltwatch_server.notify.eligibility import is_owner
from haltwatch_server.policy.control import lock_agents
from haltwatch_server.policy.rules import rule_for

log = structlog.get_logger(__name__)

EXPIRED_TEXT = "This request already expired; the agent was told no."
KILLED_TEXT = "The agent was killed, so this request was denied."
PREVIEW_DAYS = 30
SEEN_EVERY = timedelta(seconds=15)
WAITING_COVER = timedelta(seconds=60)
SUMMARY_LIMIT = 200
REASON_LIMIT = 200


@dataclass(frozen=True)
class CallIn:
    tool_name: str
    input_fp: str
    preview: dict[str, Any]
    call_key: uuid.UUID
    trace_id: str | None = None


@dataclass(frozen=True)
class Answer:
    id: uuid.UUID | None
    status: str
    tool_name: str
    expires_in_s: int
    reason: str | None
    decided_by: str | None
    decided_via: str | None
    rules_version: int


@dataclass(frozen=True)
class Decision:
    changed: bool
    request: ApprovalRequest
    decided_by: str | None


def summary_line(preview: dict[str, Any]) -> str:
    """One line for lists and the audit log: `key: "value" · key: …`, capped."""
    if "summary" in preview and len(preview) == 1:
        text = str(preview["summary"])
    elif not preview:
        text = "No arguments shared"
    else:
        parts = [
            f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in preview.items()
        ]
        text = " · ".join(parts)
    return text if len(text) <= SUMMARY_LIMIT else text[: SUMMARY_LIMIT - 1] + "…"


def _minutes(timeout_s: int) -> int:
    return max(1, round(timeout_s / 60))


def expired_reason(request: ApprovalRequest) -> str:
    return f"No answer within {_minutes(request.timeout_s)} min; denied by Haltwatch"


def _expires_in(request: ApprovalRequest, now: datetime) -> int:
    if request.status != "pending":
        return 0
    return max(0, int((request.expires_at - now).total_seconds()))


async def _email(db: AsyncSession, user_id: uuid.UUID | None) -> str | None:
    if user_id is None:
        return None
    return await db.scalar(select(User.email).where(User.id == user_id))


async def _answer(
    db: AsyncSession, request: ApprovalRequest, agent: Agent, now: datetime
) -> Answer:
    return Answer(
        id=request.id,
        status=request.status,
        tool_name=request.tool_name,
        expires_in_s=_expires_in(request, now),
        reason=request.reason,
        decided_by=await _email(db, request.decided_by),
        decided_via=request.decided_via,
        rules_version=agent.rules_version,
    )


def _no_row(agent: Agent, tool_name: str, status: str, reason: str | None) -> Answer:
    return Answer(None, status, tool_name, 0, reason, None, None, agent.rules_version)


async def _organization(db: AsyncSession, workspace_id: uuid.UUID) -> uuid.UUID | None:
    return await db.scalar(select(Workspace.organization_id).where(Workspace.id == workspace_id))


async def _audit(
    db: AsyncSession,
    request: ApprovalRequest,
    action: str,
    *,
    actor_type: str,
    actor_id: uuid.UUID | None,
    details: dict[str, Any],
) -> None:
    await record(
        db,
        action=action,
        actor_type=actor_type,
        actor_id=actor_id,
        organization_id=await _organization(db, request.workspace_id),
        workspace_id=request.workspace_id,
        target_type="approval_request",
        target_id=str(request.id),
        details={"tool": request.tool_name, **details},
    )


async def _lock_request(
    db: AsyncSession, request_id: uuid.UUID, *, skip_locked: bool = False
) -> ApprovalRequest | None:
    return await db.scalar(
        select(ApprovalRequest)
        .where(ApprovalRequest.id == request_id)
        .with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )


async def _signal(db: AsyncSession, request: ApprovalRequest) -> None:
    await notify_changes(
        db, request.workspace_id, [request.agent_id], [], approval_ids=[request.id]
    )


async def _finish(
    db: AsyncSession,
    request: ApprovalRequest,
    status: str,
    *,
    via: str,
    reason: str | None,
    user: User | None,
    now: datetime,
) -> None:
    """Move a locked pending request to its final state and tell everyone."""
    request.status = status
    request.decided_at = now
    request.decided_via = via
    request.decided_by = user.id if user is not None else None
    request.reason = reason
    await db.flush()
    await mark_final(db, request, now)
    await _signal(db, request)


async def _expire(db: AsyncSession, request: ApprovalRequest, now: datetime) -> None:
    await _finish(
        db, request, "expired", via="system", reason=expired_reason(request), user=None, now=now
    )
    await _audit(db, request, "approval.expired", actor_type="system", actor_id=None, details={})


# --- create and status -------------------------------------------------------------------


async def request_approval(db: AsyncSession, agent: Agent, call: CallIn, now: datetime) -> Answer:
    key = str(call.call_key)
    existing = await db.scalar(
        select(ApprovalRequest).where(ApprovalRequest.idempotency_key == key)
    )
    if existing is not None:
        if existing.agent_id != agent.id:
            raise NotFoundError("Approval request not found")
        return await approval_status(db, agent, existing.id, now)
    [locked] = await lock_agents(db, [agent.id])
    if locked.status == "killed":
        return _no_row(locked, call.tool_name, "denied", KILLED_REASON)
    rule = await rule_for(db, locked.id, call.tool_name)
    if rule is None or rule.action == "allow":
        return _no_row(locked, call.tool_name, "approved", None)
    if rule.action == "deny":
        reason = f"Blocked by Haltwatch: the rule '{rule.tool_pattern}' denies {call.tool_name}"
        return _no_row(locked, call.tool_name, "denied", reason)
    pending = await db.scalar(
        select(ApprovalRequest)
        .where(
            ApprovalRequest.agent_id == locked.id,
            ApprovalRequest.tool_name == call.tool_name,
            ApprovalRequest.input_fp == call.input_fp,
            ApprovalRequest.status == "pending",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if pending is not None:  # a restart, or the same call made twice at once
        if now >= pending.expires_at:
            await _expire(db, pending, now)
        else:
            pending.waiting_seen_at = now
            await db.flush()
        return await _answer(db, pending, locked, now)
    run_id = (
        await db.scalar(
            select(Run.id).where(Run.agent_id == locked.id, Run.trace_id == call.trace_id)
        )
        if call.trace_id
        else None
    )
    request = ApprovalRequest(
        agent_id=locked.id,
        workspace_id=locked.workspace_id,
        run_id=run_id,
        trace_id=call.trace_id,
        tool_name=call.tool_name,
        summary=summary_line(call.preview),
        input_fp=call.input_fp,
        preview=call.preview,
        rule_id=rule.id,
        rule_pattern=rule.tool_pattern,
        timeout_s=rule.approval_timeout_s,
        requested_at=now,
        expires_at=now + timedelta(seconds=rule.approval_timeout_s),
        waiting_seen_at=now,
        idempotency_key=key,
    )
    db.add(request)
    await db.flush()
    await _audit(
        db,
        request,
        "approval.requested",
        actor_type="agent",
        actor_id=locked.id,
        details={"rule": rule.tool_pattern, "summary": request.summary},
    )
    await queue_requests(db, request, now)
    await _signal(db, request)
    return await _answer(db, request, locked, now)


async def approval_status(
    db: AsyncSession, agent: Agent, request_id: uuid.UUID, now: datetime
) -> Answer:
    request = await db.scalar(
        select(ApprovalRequest).where(
            ApprovalRequest.id == request_id, ApprovalRequest.agent_id == agent.id
        )
    )
    if request is None:
        raise NotFoundError("Approval request not found")
    if request.status == "pending":
        overdue = now >= request.expires_at
        stale_seen = request.waiting_seen_at is None or now - request.waiting_seen_at >= SEEN_EVERY
        if overdue or stale_seen:
            [agent] = await lock_agents(db, [agent.id])
            locked = await _lock_request(db, request.id)
            assert locked is not None
            request = locked
            if request.status == "pending":
                if now >= request.expires_at:
                    await _expire(db, request, now)
                else:
                    request.waiting_seen_at = now
                    await db.flush()
    return await _answer(db, request, agent, now)


# --- decisions -----------------------------------------------------------------------------


def _deny_reason(email: str, via: str, typed: str | None) -> str:
    if via == "telegram":
        return f"Denied by {email} on Telegram"
    base = f"Denied by {email} in the dashboard"
    typed = (typed or "").strip()[:REASON_LIMIT]
    return f"{base}: {typed}" if typed else base


async def decide(
    db: AsyncSession,
    request_id: uuid.UUID,
    outcome: Literal["approved", "denied"],
    *,
    user: User,
    via: Literal["dashboard", "telegram"],
    reason: str | None,
    now: datetime,
) -> Decision:
    peek = await db.scalar(select(ApprovalRequest.agent_id).where(ApprovalRequest.id == request_id))
    if peek is None:
        raise NotFoundError("Approval request not found")
    await lock_agents(db, [peek])
    request = await _lock_request(db, request_id)
    assert request is not None
    if not await is_owner(db, user.id, request.workspace_id):
        raise ForbiddenError("Only owners can approve or deny tool calls")
    if request.status == "pending" and now >= request.expires_at:
        await _expire(db, request, now)
    if request.status != "pending":
        return Decision(False, request, await _email(db, request.decided_by))
    told = None if outcome == "approved" else _deny_reason(user.email, via, reason)
    await _finish(db, request, outcome, via=via, reason=told, user=user, now=now)
    await _audit(
        db,
        request,
        "approval.decided",
        actor_type="user",
        actor_id=user.id,
        details={"outcome": outcome, "via": via, "reason": told},
    )
    return Decision(True, request, user.email)


def already_text(request: ApprovalRequest, decided_by: str | None, time_zone: str) -> str:
    """What a late tap or a second decision is told."""
    if request.status == "expired":
        return EXPIRED_TEXT
    if request.reason == KILLED_REASON:
        return KILLED_TEXT
    at = request.decided_at.astimezone(ZoneInfo(time_zone)) if request.decided_at else None
    when = f" at {at:%H:%M}" if at is not None else ""
    return f"Already {request.status} by {decided_by or 'someone'}{when}."


async def deny_pending_for_agent(db: AsyncSession, agent: Agent, now: datetime) -> list[uuid.UUID]:
    """A kill: every pending request of the (already locked) agent is denied."""
    requests = list(
        await db.scalars(
            select(ApprovalRequest)
            .where(ApprovalRequest.agent_id == agent.id, ApprovalRequest.status == "pending")
            .order_by(ApprovalRequest.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    for request in requests:
        await _finish(db, request, "denied", via="system", reason=KILLED_REASON, user=None, now=now)
        await _audit(
            db, request, "approval.denied_by_kill", actor_type="system", actor_id=None, details={}
        )
    return [r.id for r in requests]


# --- jobs ----------------------------------------------------------------------------------


async def expire_due(db: AsyncSession, now: datetime, limit: int = 200) -> list[uuid.UUID]:
    """Expire overdue pending requests, each in its own savepoint. A request or agent held by
    another transaction (a decision right now) is skipped and retried on the next run."""
    due = (
        await db.execute(
            select(ApprovalRequest.id, ApprovalRequest.agent_id)
            .where(ApprovalRequest.status == "pending", ApprovalRequest.expires_at <= now)
            .order_by(ApprovalRequest.expires_at, ApprovalRequest.id)
            .limit(limit)
        )
    ).all()
    expired: list[uuid.UUID] = []
    for request_id, agent_id in due:
        try:
            async with db.begin_nested():
                agent = await db.scalar(
                    select(Agent).where(Agent.id == agent_id).with_for_update(skip_locked=True)
                )
                if agent is None:
                    continue
                request = await _lock_request(db, request_id, skip_locked=True)
                if request is None or request.status != "pending" or request.expires_at > now:
                    continue
                await _expire(db, request, now)
                expired.append(request_id)
        except DBAPIError:
            log.warning("approval_expiry_failed", id=str(request_id), exc_info=True)
    return expired


async def wipe_previews(db: AsyncSession, now: datetime, batch: int = 500) -> int:
    """Drop argument previews 30 days after the decision. Final rows only, which no other
    path locks, so no agent lock (the one exception to the lock order)."""
    cutoff = now - timedelta(days=PREVIEW_DAYS)
    total = 0
    while True:
        ids = list(
            await db.scalars(
                select(ApprovalRequest.id)
                .where(
                    ApprovalRequest.status != "pending",
                    ApprovalRequest.decided_at < cutoff,
                    ApprovalRequest.preview_wiped_at.is_(None),
                )
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
        )
        if not ids:
            return total
        await db.execute(
            update(ApprovalRequest)
            .where(ApprovalRequest.id.in_(ids))
            .values(preview=None, summary="", preview_wiped_at=now)
            .execution_options(synchronize_session=False)
        )
        total += len(ids)
        if len(ids) < batch:
            return total
