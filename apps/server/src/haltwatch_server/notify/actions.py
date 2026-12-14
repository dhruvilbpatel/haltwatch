"""A button tap → the existing command and incident functions.

Every check runs again at tap time: the token, who tapped, whether they're still an owner,
and the current state. A tap that would change nothing is answered with what happened.

Lock order is the system-wide one: agent → incident or approval request → notification →
action tokens. The token is first looked up without a lock to learn which rows to lock, then
locked last and re-checked, so a tap never waits on the sender while holding a token row the
sender voids."""

import dataclasses
import uuid
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.db.models import (
    ActionToken,
    Agent,
    ApprovalRequest,
    Command,
    Incident,
    Notification,
    NotificationChannel,
    User,
    Workspace,
)
from haltwatch_server.errors import ConflictError
from haltwatch_server.notify.channel import ChatSender
from haltwatch_server.notify.eligibility import can_act
from haltwatch_server.notify.render import actions_for, load_view, resume_needs_confirm
from haltwatch_server.notify.tokens import CONFIRM_TTL, find_for_update, hash_token
from haltwatch_server.policy.approvals import already_text, decide
from haltwatch_server.policy.control import issue_command, lock_agents
from haltwatch_server.policy.incidents import acknowledge_incident, add_event

log = structlog.get_logger(__name__)

OUT_OF_DATE = "This button is out of date."
NOT_ALLOWED = "Not allowed."
NOT_OWNER = "You're no longer an owner of this workspace."
EXPIRED = "This button has expired. Open Haltwatch to act."
RESOLVED = "This incident is resolved."
WATCH_ONLY = "This agent connects through OpenTelemetry only; Haltwatch can't pause it."
DONE = {
    "resume": "Resumed. The agent continues at its next call.",
    "pause": "Paused. The agent holds at its next call.",
    "kill": "Killed. The current run is stopped.",
}
COMMAND_OF = {
    "resume": "resume",
    "resume_confirm": "resume",
    "pause": "pause",
    "kill_confirm": "kill",
}
ALREADY = {"resume": "active", "pause": "paused", "kill": "killed"}
PAST = {"resume": "resumed", "pause": "paused", "kill": "killed"}
TOAST_LIMIT = 200
APPROVED = "Approved. The agent will continue."
DENIED = "Denied. The agent was told no."


def _resync(note: Notification, now: datetime) -> None:
    """Ask the sender to re-render a sent message (the note is already locked)."""
    if note.status == "sent":
        note.sync_pending, note.run_after = True, now


async def _reject(db: AsyncSession, sender: ChatSender, token: ActionToken) -> str:
    log.warning(
        "telegram_tap_rejected", chat=sender.address, notification=str(token.notification_id)
    )
    await record(
        db,
        action="channel.tap_rejected",
        actor_type="system",
        target_type="notification",
        target_id=str(token.notification_id),
        details={"chat_id": sender.address, "telegram_user_id": sender.external_user_id},
    )
    return NOT_ALLOWED


async def _already(db: AsyncSession, agent: Agent, kind: str) -> str:
    last = (
        await db.execute(
            select(Command, User.email)
            .outerjoin(User, User.id == Command.issued_by)
            .where(Command.agent_id == agent.id, Command.type == kind)
            .order_by(Command.issued_at.desc())
            .limit(1)
        )
    ).first()
    if last is None:
        return f"The agent is already {ALREADY[kind]}."
    command, email = last
    who = email or "Haltwatch"
    time_zone = await db.scalar(
        select(Workspace.time_zone).where(Workspace.id == agent.workspace_id)
    )
    at = command.issued_at.astimezone(ZoneInfo(time_zone or "UTC"))
    return f"Already {PAST[kind]} by {who} at {at:%H:%M %Z}."[:TOAST_LIMIT]


async def _what_happened(db: AsyncSession, agent: Agent, kind: str) -> str:
    """The answer to an agent action the current state no longer allows."""
    if agent.status == "killed":
        return await _already(db, agent, "kill")
    if kind in ALREADY and agent.status == ALREADY[kind]:
        return await _already(db, agent, kind)
    return OUT_OF_DATE


async def _offered_now(db: AsyncSession, note: Notification, action: str, now: datetime) -> bool:
    """Whether the message drawn from the current (locked) state offers this agent action.

    A base action must be in the button matrix without any pending confirmation; a confirm
    also needs the message to be waiting for exactly that confirmation."""
    view = await load_view(db, note, public_url=None, now=now)
    offered = {
        kind for row in actions_for(dataclasses.replace(view, pending_confirm=None)) for kind in row
    }
    base = action.removesuffix("_confirm")
    if base not in offered:
        return False
    return action == base or view.pending_confirm == base


async def _audit(
    db: AsyncSession, user: User, incident: Incident, action: str, workspace_id: uuid.UUID
) -> None:
    organization_id = await db.scalar(
        select(Workspace.organization_id).where(Workspace.id == workspace_id)
    )
    await record(
        db,
        action=action,
        actor_type="user",
        actor_id=user.id,
        organization_id=organization_id,
        workspace_id=incident.workspace_id,
        target_type="incident",
        target_id=str(incident.id),
        details={"via": "telegram"},
    )


async def _approval_tap(
    db: AsyncSession,
    found: ActionToken,
    note: Notification,
    channel: NotificationChannel,
    request: ApprovalRequest | None,
    now: datetime,
) -> str:
    """Approve or Deny. `decide` refuses a decision at or after the deadline
    and answers with what already happened; a used or voided token never acts again."""
    if request is None:
        return OUT_OF_DATE
    user = await db.get(User, channel.user_id)
    assert user is not None
    time_zone = await db.scalar(
        select(Workspace.time_zone).where(Workspace.id == request.workspace_id)
    )
    if found.used_at is not None or found.voided_at is not None:
        _resync(note, now)
        if request.status == "pending":
            return OUT_OF_DATE  # a newer rendering of the buttons exists
        decided_by = await db.scalar(select(User.email).where(User.id == request.decided_by))
        return already_text(request, decided_by, time_zone or "UTC")[:TOAST_LIMIT]
    outcome: Literal["approved", "denied"] = "approved" if found.action == "approve" else "denied"
    decision = await decide(
        db, request.id, outcome, user=user, via="telegram", reason=None, now=now
    )
    found.used_at, found.used_by = now, user.id
    if not decision.changed:
        _resync(note, now)
        return already_text(decision.request, decision.decided_by, time_zone or "UTC")[:TOAST_LIMIT]
    return APPROVED if outcome == "approved" else DENIED


async def handle_tap(db: AsyncSession, sender: ChatSender, token: str, now: datetime) -> str:
    """Handle one tap and return the toast text. Never raises for a bad or stale token, makes
    no channel calls and never commits: the caller answers the tap and commits."""
    text = await _handle(db, sender, token, now)
    await db.flush()  # the token's use and the message's state are written with the answer
    return text


async def _handle(db: AsyncSession, sender: ChatSender, token: str, now: datetime) -> str:
    # 1. Which rows to lock: an unlocked look-up of the token.
    peek = (
        await db.execute(
            select(
                ActionToken.agent_id,
                ActionToken.incident_id,
                ActionToken.approval_request_id,
                ActionToken.notification_id,
            ).where(ActionToken.token_hash == hash_token(token))
        )
    ).first()
    if peek is None:
        return OUT_OF_DATE
    agent_id, incident_id, approval_id, notification_id = peek

    # 2. Lock in the system-wide order: agent → incident → notification → token.
    agent: Agent | None = None
    if agent_id is not None:
        locked = await lock_agents(db, [agent_id])
        agent = locked[0] if locked else None
    incident: Incident | None = None
    if incident_id is not None:
        incident = await db.scalar(
            select(Incident)
            .where(Incident.id == incident_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    request: ApprovalRequest | None = None
    if approval_id is not None:
        request = await db.scalar(
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    note = await db.get(Notification, notification_id, populate_existing=True, with_for_update=True)
    found = await find_for_update(db, token)

    # 3. Re-check everything on the locked rows.
    if found is None:
        return OUT_OF_DATE
    is_approval = found.approval_request_id is not None
    if found.voided_at is not None and not is_approval:
        if note is not None:
            _resync(note, now)
        return OUT_OF_DATE
    channel = (
        await db.get(NotificationChannel, note.channel_id, populate_existing=True)
        if note is not None
        else None
    )
    if (
        note is None
        or channel is None
        or channel.unlinked_at is not None
        or channel.type != sender.type
        or channel.address != sender.address
        or channel.external_user_id != sender.external_user_id
    ):
        return await _reject(db, sender, found)
    if note.workspace_id is None or not await can_act(db, channel, note.workspace_id):
        return NOT_OWNER
    if is_approval:
        return await _approval_tap(db, found, note, channel, request, now)
    if found.used_at is not None or found.expires_at <= now:
        _resync(note, now)
        return EXPIRED
    user = await db.get(User, channel.user_id)
    assert user is not None
    if incident is None:
        return OUT_OF_DATE
    found.used_at, found.used_by = now, user.id
    if incident.status == "resolved":
        _resync(note, now)
        return RESOLVED

    action = found.action
    if action == "acknowledge":
        if incident.status != "open":
            _resync(note, now)
            who = await db.scalar(select(User.email).where(User.id == incident.acknowledged_by))
            return f"Already acknowledged by {who or 'someone'}."[:TOAST_LIMIT]
        await acknowledge_incident(db, incident, user, now)
        await _audit(db, user, incident, "incident.acknowledged", note.workspace_id)
        return "Acknowledged."

    if action == "cancel":
        note.pending_confirm, note.pending_confirm_until = None, None
        _resync(note, now)
        return "Cancelled."

    if agent is None:
        return OUT_OF_DATE
    if agent.connection != "sdk":
        _resync(note, now)
        return WATCH_ONLY
    if not await _offered_now(db, note, action, now):
        # A stale button: the state moved on since it was drawn (say, a kill from the
        # dashboard under a Resume button). Never act on it; say what happened instead.
        _resync(note, now)
        return await _what_happened(db, agent, action.removesuffix("_confirm"))

    workspace = await db.get(Workspace, agent.workspace_id)
    assert workspace is not None
    needs_confirm = action == "kill" or (
        action == "resume" and await resume_needs_confirm(db, agent, workspace, now)
    )
    if needs_confirm:
        target = "kill" if action == "kill" else "resume"
        if agent.status == ALREADY[target]:
            _resync(note, now)
            return await _already(db, agent, target)
        note.pending_confirm = target
        note.pending_confirm_until = now + CONFIRM_TTL
        note.sync_pending, note.run_after = True, now
        return "Confirm below."

    kind = COMMAND_OF.get(action)
    if kind is None:
        return OUT_OF_DATE
    if agent.status == ALREADY[kind]:
        _resync(note, now)
        return await _already(db, agent, kind)
    try:
        result = await issue_command(
            db,
            agent,
            kind,  # type: ignore[arg-type]
            source="telegram",
            issued_by=user,
            reason=None,
            idempotency_key=f"tg:{found.id}",
            now=now,
            incident_id=incident.id,
        )
    except ConflictError as exc:
        _resync(note, now)
        return str(exc.message)[:TOAST_LIMIT]
    note.pending_confirm, note.pending_confirm_until = None, None
    if not result.changed:
        _resync(note, now)
        return await _what_happened(db, agent, kind)
    if incident.id not in result.incident_ids:
        await add_event(
            db,
            incident.id,
            kind="action",
            message=f"{PAST[kind].capitalize()} by {user.email} from Telegram",
            actor_type="user",
            actor_id=user.id,
            now=now,
        )
    _resync(note, now)
    return DONE[kind]
