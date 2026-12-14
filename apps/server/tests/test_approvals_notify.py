import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ActionToken, ApprovalRequest, Notification, User
from haltwatch_server.notify.approvals import KILLED_REASON, ApprovalView
from haltwatch_server.notify.channel import Message
from haltwatch_server.notify.render import content_hash, draft_approval, preview_lines
from haltwatch_server.notify.sender import Dispatcher, SenderConfig
from haltwatch_server.policy.approvals import CallIn, decide, expire_due, request_approval
from haltwatch_server.policy.incidents import open_incident
from haltwatch_server.telegram.fake import FAKE_TOKEN
from haltwatch_server.telegram.format import keyboard, to_html
from helpers import make_agent, make_channel, make_rule
from telegram_helpers import SameSession, fake_channel

NOW = datetime(2026, 10, 11, 14, 2, tzinfo=UTC)


def view(**changes: object) -> ApprovalView:
    values: dict[str, object] = {
        "request_id": uuid.UUID("0190a000-0000-7000-8000-0000000000d1"),
        "workspace_id": uuid.UUID("0190a000-0000-7000-8000-000000000001"),
        "agent_id": uuid.UUID("0190a000-0000-7000-8000-0000000000a1"),
        "agent_name": "support-bot",
        "tool_name": "send_email",
        "status": "pending",
        "preview": {"to": "client@acme.com", "subject": "Invoice overdue", "api_key": "••••••"},
        "requested_at": NOW - timedelta(minutes=1),
        "expires_at": NOW + timedelta(minutes=10),
        "decided_at": None,
        "decided_by": None,
        "decided_via": None,
        "reason": None,
        "time_zone": "UTC",
        "run_started_at": NOW - timedelta(minutes=1),
        "public_url": None,
    }
    values.update(changes)
    return ApprovalView(**values)  # type: ignore[arg-type]


def test_pending_message() -> None:
    msg = draft_approval(view(), NOW)
    assert msg.title == "Approval needed: send_email" and msg.severity == "warning"
    assert msg.lines == ("Agent: support-bot · Run started 14:01",)
    assert msg.block == ('to: "client@acme.com"', 'subject: "Invoice overdue"', 'api_key: "••••••"')
    assert msg.after == ("Expires 14:12 (in 10 min) · no answer means deny",)
    assert [[(a.kind, a.label, a.style) for a in row] for row in msg.actions] == [
        [("approve", "Approve", "primary"), ("deny", "Deny", "danger")]
    ]
    assert msg.path == f"/w/{view().workspace_id}/approvals/{view().request_id}"


def test_final_states() -> None:
    decided = NOW + timedelta(minutes=1)
    approved = draft_approval(
        view(
            status="approved",
            decided_at=decided,
            decided_by="bob@example.com",
            decided_via="telegram",
        ),
        NOW,
    )
    assert approved.after == ("✅ Approved by bob@example.com at 14:03 from Telegram",)
    assert approved.actions == ()
    denied = draft_approval(
        view(
            status="denied",
            decided_at=decided,
            decided_by="bob@example.com",
            decided_via="dashboard",
            reason="Denied by bob@example.com in the dashboard: wrong recipient",
        ),
        NOW,
    )
    assert denied.after == ("❌ Denied by bob@example.com at 14:03", "Reason: wrong recipient")
    killed = draft_approval(
        view(status="denied", decided_at=decided, decided_via="system", reason=KILLED_REASON), NOW
    )
    assert killed.after == ("❌ Denied at 14:03: the agent was killed",)
    expired = draft_approval(view(status="expired", decided_at=decided, decided_via="system"), NOW)
    assert expired.after == ("⌛ Expired at 14:03: the agent was told no",)


def test_preview_lines() -> None:
    assert preview_lines({}) == ["No arguments shared"]
    assert preview_lines({"summary": "Email to a@b.c"}) == ["Email to a@b.c"]
    assert preview_lines(None) == ["Arguments removed after 30 days"]
    many = {f"k{n}": n for n in range(20)}
    lines = preview_lines(many)
    assert len(lines) == 16 and lines[-1] == "… 5 more"
    assert len(preview_lines({"x": "y" * 500})[0]) == 200


def test_times_use_the_workspace_zone() -> None:
    msg = draft_approval(view(time_zone="Asia/Kolkata"), NOW)
    assert msg.lines == ("Agent: support-bot · Run started 19:31",)
    assert msg.after[0].startswith("Expires 19:42 ")


def test_the_hash_changes_with_the_state() -> None:
    assert content_hash(draft_approval(view(), NOW)) != content_hash(
        draft_approval(view(status="expired", decided_at=NOW, decided_via="system"), NOW)
    )


def test_telegram_html_puts_the_preview_in_a_pre_block() -> None:
    html = to_html(draft_approval(view(preview={"to": "<a>&b"}), NOW))
    assert "<pre>to: &quot;&lt;a&gt;&amp;b&quot;</pre>" in html
    assert html.index("Agent: support-bot") < html.index("<pre>") < html.index("Expires")
    assert keyboard(draft_approval(view(), NOW)) is not None


class Mono:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 2.0
        return self.t


async def _requested(db: AsyncSession, make_org: MakeOrg, chat: int = 7001):  # type: ignore[no-untyped-def]
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, "support-bot", connection="sdk")
    await make_rule(db, agent)
    await make_channel(db, org.owner_id, chat_id=chat)
    answer = await request_approval(
        db, agent, CallIn("send_email", "fp", {"to": "client@acme.com"}, uuid.uuid4()), utcnow()
    )
    owner = await db.get(User, org.owner_id)
    assert owner is not None and answer.id is not None
    return org, agent, owner, answer.id


async def test_send_then_final_edit(db: AsyncSession, make_org: MakeOrg) -> None:
    _, _, owner, request_id = await _requested(db, make_org)
    async with fake_channel() as (fake, tg):
        dispatcher = Dispatcher(
            SameSession(db), tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
        )
        await dispatcher.pass_once()
        [sent] = fake.sent("sendMessage")
        assert "Approval needed: send_email" in sent["text"]
        assert "<pre>to: &quot;client@acme.com&quot;</pre>" in sent["text"]
        assert sent.get("disable_notification") in (None, False)
        labels = [b["text"] for b in sent["reply_markup"]["inline_keyboard"][0]]
        assert labels == ["Approve", "Deny"]
        request = await db.get(ApprovalRequest, request_id)
        assert request is not None
        minted = list(
            await db.scalars(
                select(ActionToken).where(ActionToken.approval_request_id == request_id)
            )
        )
        assert sorted(t.action for t in minted) == ["approve", "deny"]
        assert all(
            t.agent_id == request.agent_id
            and t.incident_id is None
            and t.expires_at == request.expires_at
            and t.voided_at is None
            for t in minted
        )
        await decide(
            db, request_id, "approved", user=owner, via="dashboard", reason=None, now=utcnow()
        )
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert f"Approved by {owner.email}" in edit["text"] and "in the dashboard" in edit["text"]
        assert not edit.get("reply_markup") or edit["reply_markup"]["inline_keyboard"] == []
        await dispatcher.pass_once()
        assert len(fake.sent("editMessageText")) == 1  # no further edits
    voided = await db.scalars(
        select(ActionToken.voided_at)
        .where(ActionToken.approval_request_id == request_id)
        .execution_options(populate_existing=True)
    )
    assert all(v is not None for v in voided)


async def test_a_request_that_ended_before_sending_is_skipped(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    _, _, owner, request_id = await _requested(db, make_org)
    await decide(db, request_id, "denied", user=owner, via="dashboard", reason=None, now=utcnow())
    async with fake_channel() as (fake, tg):
        dispatcher = Dispatcher(
            SameSession(db), tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
        )
        await dispatcher.pass_once()
        assert fake.sent("sendMessage") == []
    note = await db.scalar(
        select(Notification).where(Notification.approval_request_id == request_id)
    )
    assert note is not None and note.status == "skipped"


async def test_expiry_edits_the_message(db: AsyncSession, make_org: MakeOrg) -> None:
    await _requested(db, make_org)
    at = [utcnow()]
    async with fake_channel() as (fake, tg):
        dispatcher = Dispatcher(
            SameSession(db),
            tg,
            SenderConfig(token=FAKE_TOKEN),
            clock=lambda: at[0],
            monotonic=Mono(),
        )
        await dispatcher.pass_once()
        at[0] += timedelta(minutes=3)  # the countdown moved on: time alone never edits
        await dispatcher.pass_once()
        assert fake.sent("editMessageText") == []
        at[0] += timedelta(minutes=8)
        assert await expire_due(db, at[0])
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert "Expired at" in edit["text"] and "the agent was told no" in edit["text"]
        assert not edit.get("reply_markup") or edit["reply_markup"]["inline_keyboard"] == []


async def test_approvals_go_before_alerts_and_are_never_digested(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org, agent, _, request_id = await _requested(db, make_org)
    for n in range(12):  # more than the digest threshold
        await open_incident(
            db,
            workspace_id=org.workspace_id,
            type="other",
            severity="critical",
            summary=f"Incident {n}",
            details={},
            now=utcnow() - timedelta(minutes=5),  # due earlier than the approval
            agent_id=agent.id,
            dedupe_key=f"storm:{uuid.uuid4().hex}",
        )
    async with fake_channel() as (fake, tg):
        dispatcher = Dispatcher(
            SameSession(db), tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
        )
        await dispatcher.pass_once()
        first = fake.sent("sendMessage")[0]
        assert "Approval needed" in first["text"]
    note = await db.scalar(
        select(Notification).where(Notification.approval_request_id == request_id)
    )
    assert note is not None and note.status == "sent"
    statuses = list(
        await db.scalars(
            select(Notification.status).where(
                Notification.channel_id == note.channel_id, Notification.kind == "alert"
            )
        )
    )
    assert len(statuses) == 12 and statuses.count("digested") == 2  # the alerts were folded
    assert await db.scalar(
        select(Notification.id).where(
            Notification.channel_id == note.channel_id, Notification.kind == "digest"
        )
    )


async def test_a_request_that_ends_while_its_send_is_in_flight_still_gets_its_final_edit(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    _, _, owner, request_id = await _requested(db, make_org)
    async with fake_channel() as (fake, tg):
        real_send = tg.send

        async def send_while_deciding(address: str, msg: Message, *, silent: bool) -> str:
            # The claim is committed; the decision lands before the send is recorded.
            await decide(
                db, request_id, "denied", user=owner, via="dashboard", reason=None, now=utcnow()
            )
            await db.commit()
            return await real_send(address, msg, silent=silent)

        tg.send = send_while_deciding  # type: ignore[method-assign]
        dispatcher = Dispatcher(
            SameSession(db), tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
        )
        await dispatcher.pass_once()
        [sent] = fake.sent("sendMessage")
        assert "Approve" in str(sent["reply_markup"])  # drawn while still pending
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert f"Denied by {owner.email}" in edit["text"]
        assert not edit.get("reply_markup") or edit["reply_markup"]["inline_keyboard"] == []
    note = await db.scalar(
        select(Notification)
        .where(Notification.approval_request_id == request_id)
        .execution_options(populate_existing=True)
    )
    assert note is not None and note.status == "sent" and not note.sync_pending


async def test_an_unlinked_owner_gets_one_buttonless_edit(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import NotificationChannel

    _, _, _, request_id = await _requested(db, make_org)
    async with fake_channel() as (fake, tg):
        dispatcher = Dispatcher(
            SameSession(db), tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
        )
        await dispatcher.pass_once()
        note = await db.scalar(
            select(Notification).where(Notification.approval_request_id == request_id)
        )
        assert note is not None
        channel = await db.get(NotificationChannel, note.channel_id)
        assert channel is not None
        channel.unlinked_at = utcnow()
        note.sync_pending, note.run_after = True, utcnow()
        await db.flush()
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert "Approve" not in str(edit.get("reply_markup") or "")
