import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    ActionToken,
    ApprovalRequest,
    AuditLog,
    Notification,
    User,
)
from haltwatch_server.errors import ForbiddenError, NotFoundError
from haltwatch_server.policy.approvals import (
    KILLED_REASON,
    CallIn,
    already_text,
    approval_status,
    decide,
    expire_due,
    request_approval,
    wipe_previews,
)
from haltwatch_server.policy.control import issue_command
from helpers import make_agent, make_channel, make_rule, make_run

PREVIEW = {"to": "client@acme.com", "api_key": "••••••"}


def call(**changes: object) -> CallIn:
    values: dict[str, object] = {
        "tool_name": "send_email",
        "input_fp": "fp1",
        "preview": PREVIEW,
        "call_key": uuid.uuid4(),
        "trace_id": None,
    }
    values.update(changes)
    return CallIn(**values)  # type: ignore[arg-type]


async def setup(db: AsyncSession, make_org: MakeOrg, *, linked: bool = True, timeout_s: int = 600):  # type: ignore[no-untyped-def]
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent, timeout_s=timeout_s)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    channel = await make_channel(db, owner.id) if linked else None
    return org, agent, owner, channel


async def test_create_queues_messages_audits_and_answers(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org, agent, _, channel = await setup(db, make_org)
    now = utcnow()
    answer = await request_approval(db, agent, call(), now)
    assert answer.status == "pending" and answer.expires_in_s == 600 and answer.id is not None
    request = await db.get(ApprovalRequest, answer.id)
    assert request is not None
    assert request.workspace_id == org.workspace_id and request.rule_pattern == "send_email"
    assert request.summary == 'to: "client@acme.com" · api_key: "••••••"'
    assert request.waiting_seen_at == now
    notes = list(
        await db.scalars(select(Notification).where(Notification.approval_request_id == request.id))
    )
    assert [(n.kind, n.channel_id) for n in notes] == [("approval", channel.id)]
    audit = await db.scalar(select(AuditLog).where(AuditLog.action == "approval.requested"))
    assert audit is not None and audit.actor_type == "agent"
    assert "client@acme.com" in audit.details["summary"] and "preview" not in audit.details


async def test_retried_create_and_identical_call_attach(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    _, agent, _, _ = await setup(db, make_org)
    now = utcnow()
    first_call = call()
    first = await request_approval(db, agent, first_call, now)
    again = await request_approval(db, agent, first_call, now + timedelta(seconds=1))
    twin = await request_approval(db, agent, call(), now + timedelta(seconds=2))  # new call_key
    assert first.id == again.id == twin.id
    assert twin.expires_in_s == 598
    rows = list(
        await db.scalars(select(ApprovalRequest.id).where(ApprovalRequest.agent_id == agent.id))
    )
    assert len(rows) == 1


async def test_the_server_re_checks_the_rule(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    now = utcnow()
    no_rule = await request_approval(db, agent, call(), now)
    assert (no_rule.id, no_rule.status) == (None, "approved")
    await make_rule(db, agent, pattern="send_*", action="deny")
    denied = await request_approval(db, agent, call(), now)
    assert denied.id is None and denied.status == "denied"
    assert denied.reason == "Blocked by Haltwatch: the rule 'send_*' denies send_email"
    assert denied.rules_version == agent.rules_version
    assert await db.scalar(select(ApprovalRequest.id)) is None


async def test_a_killed_agent_is_denied_without_a_row(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, _ = await setup(db, make_org)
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
    answer = await request_approval(db, agent, call(), utcnow())
    assert (answer.id, answer.status, answer.reason) == (None, "denied", KILLED_REASON)


async def test_run_is_filled_from_the_trace(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, _, _ = await setup(db, make_org)
    run = await make_run(db, agent, status="running")
    answer = await request_approval(db, agent, call(trace_id=run.trace_id), utcnow())
    request = await db.get(ApprovalRequest, answer.id)
    assert request is not None and request.run_id == run.id and request.trace_id == run.trace_id


async def test_decide_approve_then_already(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, channel = await setup(db, make_org)
    now = utcnow()
    answer = await request_approval(db, agent, call(), now)
    assert answer.id is not None
    note = await db.scalar(
        select(Notification).where(Notification.approval_request_id == answer.id)
    )
    assert note is not None
    note.status, note.external_message_id = "sent", "77"
    db.add(
        ActionToken(
            token_hash=b"x" * 32,
            notification_id=note.id,
            action="approve",
            approval_request_id=answer.id,
            agent_id=agent.id,
            expires_at=now + timedelta(minutes=10),
        )
    )
    await db.flush()
    decision = await decide(
        db, answer.id, "approved", user=owner, via="telegram", reason=None, now=now
    )
    assert decision.changed and decision.request.status == "approved"
    assert decision.request.decided_by == owner.id and decision.request.decided_via == "telegram"
    await db.refresh(note)
    assert note.sync_pending and note.run_after == now
    token = await db.scalar(select(ActionToken).where(ActionToken.notification_id == note.id))
    assert token is not None and token.voided_at == now
    again = await decide(db, answer.id, "denied", user=owner, via="dashboard", reason=None, now=now)
    assert not again.changed and again.request.status == "approved"
    assert already_text(again.request, again.decided_by, "UTC").startswith(
        f"Already approved by {owner.email} at "
    )
    status = await approval_status(db, agent, answer.id, now)
    assert (status.status, status.decided_by, status.decided_via) == (
        "approved",
        owner.email,
        "telegram",
    )


async def test_deny_reasons(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, _ = await setup(db, make_org)
    now = utcnow()
    one = await request_approval(db, agent, call(input_fp="a"), now)
    two = await request_approval(db, agent, call(input_fp="b"), now)
    assert one.id and two.id
    await decide(db, one.id, "denied", user=owner, via="telegram", reason=None, now=now)
    await decide(
        db, two.id, "denied", user=owner, via="dashboard", reason="wrong recipient", now=now
    )
    assert (
        await approval_status(db, agent, one.id, now)
    ).reason == f"Denied by {owner.email} on Telegram"
    assert (await approval_status(db, agent, two.id, now)).reason == (
        f"Denied by {owner.email} in the dashboard: wrong recipient"
    )


async def test_a_decision_at_the_deadline_expires_instead(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    _, agent, owner, _ = await setup(db, make_org, timeout_s=60)
    now = utcnow()
    answer = await request_approval(db, agent, call(), now)
    assert answer.id is not None
    decision = await decide(
        db,
        answer.id,
        "approved",
        user=owner,
        via="telegram",
        reason=None,
        now=now + timedelta(seconds=60),
    )
    assert not decision.changed and decision.request.status == "expired"
    assert decision.request.reason == "No answer within 1 min; denied by Haltwatch"
    assert (
        already_text(decision.request, None, "UTC")
        == "This request already expired; the agent was told no."
    )


async def test_status_expires_on_read_and_stamps_seen(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, _, _ = await setup(db, make_org, timeout_s=60)
    now = utcnow()
    answer = await request_approval(db, agent, call(), now)
    assert answer.id is not None
    request = await db.get(ApprovalRequest, answer.id)
    assert request is not None
    await approval_status(db, agent, answer.id, now + timedelta(seconds=10))
    assert request.waiting_seen_at == now  # less than 15 s old: not stamped
    await approval_status(db, agent, answer.id, now + timedelta(seconds=20))
    await db.refresh(request)
    assert request.waiting_seen_at == now + timedelta(seconds=20)
    late = await approval_status(db, agent, answer.id, now + timedelta(seconds=61))
    assert late.status == "expired" and late.expires_in_s == 0


async def test_status_of_another_agents_request_is_not_found(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org, agent, _, _ = await setup(db, make_org)
    other = await make_agent(db, org.workspace_id, connection="sdk")
    answer = await request_approval(db, agent, call(), utcnow())
    assert answer.id is not None
    with pytest.raises(NotFoundError):
        await approval_status(db, other, answer.id, utcnow())


async def test_a_viewer_cannot_decide(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org, agent, _, _ = await setup(db, make_org)
    viewer = await make_user(org, workspace_role="viewer")
    answer = await request_approval(db, agent, call(), utcnow())
    assert answer.id is not None
    with pytest.raises(ForbiddenError):
        await decide(
            db, answer.id, "approved", user=viewer, via="dashboard", reason=None, now=utcnow()
        )


async def test_kill_denies_pending_requests(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, _ = await setup(db, make_org)
    now = utcnow()
    answer = await request_approval(db, agent, call(), now)
    await issue_command(
        db,
        agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key=None,
        now=now,
    )
    request = await db.get(ApprovalRequest, answer.id, populate_existing=True)
    assert request is not None
    assert (request.status, request.decided_via, request.reason) == (
        "denied",
        "system",
        KILLED_REASON,
    )
    assert await db.scalar(select(AuditLog.id).where(AuditLog.action == "approval.denied_by_kill"))


async def test_pause_leaves_pending_requests(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, _ = await setup(db, make_org)
    answer = await request_approval(db, agent, call(), utcnow())
    await issue_command(
        db,
        agent,
        "pause",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key=None,
        now=utcnow(),
    )
    request = await db.get(ApprovalRequest, answer.id, populate_existing=True)
    assert request is not None and request.status == "pending"


async def test_expire_due_and_wipe(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, owner, _ = await setup(db, make_org, timeout_s=60)
    now = utcnow()
    due = await request_approval(db, agent, call(input_fp="due"), now)
    later = await request_approval(db, agent, call(input_fp="later"), now + timedelta(seconds=30))
    expired = await expire_due(db, now + timedelta(seconds=61))
    assert expired == [due.id]
    assert (
        await approval_status(db, agent, later.id, now + timedelta(seconds=61))
    ).status == "pending"  # type: ignore[arg-type]
    request = await db.get(ApprovalRequest, due.id, populate_existing=True)
    assert request is not None and request.decided_via == "system"
    assert await wipe_previews(db, now + timedelta(days=29)) == 0
    assert await wipe_previews(db, now + timedelta(days=31)) == 1
    await db.refresh(request)
    assert (
        request.preview is None and request.summary == "" and request.preview_wiped_at is not None
    )
    assert owner is not None


async def test_no_linked_owner_still_creates(db: AsyncSession, make_org: MakeOrg) -> None:
    _, agent, _, _ = await setup(db, make_org, linked=False)
    answer = await request_approval(db, agent, call(), utcnow())
    assert answer.status == "pending"
    assert await db.scalar(select(Notification.id)) is None


async def test_per_type_mutes_do_not_apply_but_pause_all_does(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import AlertPreference

    _, agent, owner, channel = await setup(db, make_org)
    db.add(
        AlertPreference(
            user_id=owner.id,
            workspace_id=agent.workspace_id,
            enabled=True,
            muted_types=["budget_soft", "other", "agent_dead"],
        )
    )
    await db.flush()
    first = await request_approval(db, agent, call(input_fp="a"), utcnow())
    assert await db.scalar(
        select(Notification.id).where(Notification.approval_request_id == first.id)
    )
    assert channel is not None
    channel.enabled = False
    await db.flush()
    second = await request_approval(db, agent, call(input_fp="b"), utcnow())
    assert (
        await db.scalar(
            select(Notification.id).where(Notification.approval_request_id == second.id)
        )
        is None
    )
