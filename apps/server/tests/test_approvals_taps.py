import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    ApprovalRequest,
    AuditLog,
    Notification,
    User,
    WorkspaceMember,
)
from haltwatch_server.notify import actions
from haltwatch_server.notify.approvals import load_approval_view
from haltwatch_server.notify.channel import ChatSender
from haltwatch_server.notify.render import approval_with_tokens, draft_approval
from haltwatch_server.policy.approvals import CallIn, decide, request_approval
from haltwatch_server.policy.control import issue_command
from helpers import make_agent, make_channel, make_rule


async def _tapped(db: AsyncSession, make_org: MakeOrg, timeout_s: int = 600):  # type: ignore[no-untyped-def]
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent, timeout_s=timeout_s)
    channel = await make_channel(db, org.owner_id, chat_id=9100 + uuid.uuid4().int % 1000)
    now = utcnow()
    answer = await request_approval(db, agent, CallIn("send_email", "fp", {}, uuid.uuid4()), now)
    note = await db.scalar(
        select(Notification).where(Notification.approval_request_id == answer.id)
    )
    assert note is not None
    note.status, note.external_message_id = "sent", "500"
    view = await load_approval_view(db, note, public_url=None, now=now)
    msg = await approval_with_tokens(db, draft_approval(view, now), note.id, view, now)
    buttons = {a.kind: a.data[2:] for row in msg.actions for a in row}
    sender = ChatSender("telegram", channel.address, channel.external_user_id or "", None, True)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    return org, agent, owner, answer.id, buttons, sender, note


async def test_approve_tap(db: AsyncSession, make_org: MakeOrg) -> None:
    _, _, owner, request_id, buttons, sender, note = await _tapped(db, make_org)
    text = await actions.handle_tap(db, sender, buttons["approve"], utcnow())
    assert text == "Approved. The agent will continue."
    request = await db.get(ApprovalRequest, request_id, populate_existing=True)
    assert request is not None
    assert (request.status, request.decided_by, request.decided_via) == (
        "approved",
        owner.id,
        "telegram",
    )
    await db.refresh(note)
    assert note.sync_pending
    again = await actions.handle_tap(db, sender, buttons["deny"], utcnow())
    assert again.startswith(f"Already approved by {owner.email} at ")


async def test_deny_tap_and_redelivery(db: AsyncSession, make_org: MakeOrg) -> None:
    _, _, owner, request_id, buttons, sender, _ = await _tapped(db, make_org)
    assert (
        await actions.handle_tap(db, sender, buttons["deny"], utcnow())
        == "Denied. The agent was told no."
    )
    request = await db.get(ApprovalRequest, request_id, populate_existing=True)
    assert request is not None and request.reason == f"Denied by {owner.email} on Telegram"
    # The same update delivered again: the token is used; nothing changes.
    repeat = await actions.handle_tap(db, sender, buttons["deny"], utcnow())
    assert repeat.startswith(f"Already denied by {owner.email}")


async def test_a_tap_after_the_deadline_expires_the_request(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    _, _, _, request_id, buttons, sender, _ = await _tapped(db, make_org, timeout_s=60)
    late = utcnow() + timedelta(seconds=61)
    text = await actions.handle_tap(db, sender, buttons["approve"], late)
    assert text == "This request already expired; the agent was told no."
    request = await db.get(ApprovalRequest, request_id, populate_existing=True)
    assert request is not None and request.status == "expired"


async def test_a_tap_after_a_kill(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, request_id, buttons, sender, _ = await _tapped(db, make_org)
    await issue_command(
        db,
        agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key=None,
        now=utcnow(),
    )
    text = await actions.handle_tap(db, sender, buttons["approve"], utcnow())
    assert text == "The agent was killed, so this request was denied."
    request = await db.get(ApprovalRequest, request_id, populate_existing=True)
    assert request is not None and request.status == "denied"


async def test_a_dashboard_decision_first(db: AsyncSession, make_org: MakeOrg) -> None:
    _, _, owner, request_id, buttons, sender, _ = await _tapped(db, make_org)
    await decide(db, request_id, "denied", user=owner, via="dashboard", reason="no", now=utcnow())
    text = await actions.handle_tap(db, sender, buttons["approve"], utcnow())
    assert text.startswith(f"Already denied by {owner.email}")


async def test_wrong_chat_is_rejected_and_audited(db: AsyncSession, make_org: MakeOrg) -> None:
    _, _, _, request_id, buttons, _, _ = await _tapped(db, make_org)
    stranger = ChatSender("telegram", "1", "1", None, True)
    assert await actions.handle_tap(db, stranger, buttons["approve"], utcnow()) == "Not allowed."
    request = await db.get(ApprovalRequest, request_id, populate_existing=True)
    assert request is not None and request.status == "pending"
    assert await db.scalar(select(AuditLog.id).where(AuditLog.action == "channel.tap_rejected"))


async def test_a_demoted_owner_cannot_decide(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org, _, owner, request_id, buttons, sender, _ = await _tapped(db, make_org)
    await make_user(org, org_role="owner", workspace_role="owner")  # someone stays an owner
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.user_id == owner.id, WorkspaceMember.workspace_id == org.workspace_id
        )
    )
    assert member is not None
    member.role = "viewer"
    await db.flush()
    text = await actions.handle_tap(db, sender, buttons["approve"], utcnow())
    assert text == "You're no longer an owner of this workspace."
    request = await db.get(ApprovalRequest, request_id, populate_existing=True)
    assert request is not None and request.status == "pending"
