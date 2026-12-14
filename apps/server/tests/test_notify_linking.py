from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    AuditLog,
    ChannelLinkCode,
    Notification,
    NotificationChannel,
    User,
)
from haltwatch_server.notify import linking
from haltwatch_server.notify.channel import ChatSender
from helpers import make_channel


def _sender(chat: str = "8001", user: str = "8001", private: bool = True) -> ChatSender:
    return ChatSender("telegram", chat, user, "@dhruvil", private)


async def _user(db: AsyncSession, user_id: object) -> User:
    user = await db.get(User, user_id)
    assert user is not None
    return user


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("abcde-12345", "ABCDE12345"),
        (" ABCDE 12345 ", "ABCDE12345"),
        ("ABCDEI2345", "ABCDE12345"),
        ("OOOOOLLLLL", "0000011111"),
        ("ABCDE1234", None),
        ("ABCDE123456", None),
        ("ABCDE1234U", None),
    ],
)
def test_normalize_code(raw: str, expected: str | None) -> None:
    assert linking.normalize_code(raw) == expected


async def test_link_with_a_fresh_code(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    user = await _user(db, org.owner_id)
    code, expires = await linking.create_code(db, user, utcnow())
    assert len(code) == 10 and expires > utcnow()
    reply = await linking.link(db, _sender(), code.lower(), utcnow())
    assert reply.text.startswith(f"Linked to {org.owner_email}.")
    assert "Main" in reply.text
    channel = await db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.user_id == org.owner_id, NotificationChannel.unlinked_at.is_(None)
        )
    )
    assert channel is not None
    assert (channel.address, channel.external_user_id, channel.label) == (
        "8001",
        "8001",
        "@dhruvil",
    )
    assert channel.verified_at is not None
    # The code works once.
    assert (
        await linking.link(db, _sender("8002", "8002"), code, utcnow())
    ).text == linking.BAD_CODE
    audits = await db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == "channel.linked")
    )
    assert audits == 1


async def test_expired_and_replaced_codes_fail(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    user = await _user(db, org.owner_id)
    old, _ = await linking.create_code(db, user, utcnow())
    new, _ = await linking.create_code(db, user, utcnow())
    assert (await linking.link(db, _sender(), old, utcnow())).text == linking.BAD_CODE
    later = utcnow() + timedelta(minutes=11)
    assert (await linking.link(db, _sender(), new, later)).text == linking.BAD_CODE
    assert (
        await db.scalar(
            select(func.count())
            .select_from(ChannelLinkCode)
            .where(ChannelLinkCode.user_id == org.owner_id)
        )
        == 1
    )


async def test_relinking_replaces_the_old_link(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    user = await _user(db, org.owner_id)
    old = await make_channel(db, org.owner_id, chat_id=8100)
    code, _ = await linking.create_code(db, user, utcnow())
    await linking.link(db, _sender("8101", "8101"), code, utcnow())
    await db.refresh(old)
    assert old.unlinked_at is not None


async def test_one_chat_cannot_link_two_users(db: AsyncSession, make_org: MakeOrg) -> None:
    first, second = await make_org(), await make_org()
    await make_channel(db, first.owner_id, chat_id=8200)
    code, _ = await linking.create_code(db, await _user(db, second.owner_id), utcnow())
    reply = await linking.link(db, _sender("8200", "8200"), code, utcnow())
    assert reply.text.startswith(
        "This Telegram account is already linked to another Haltwatch user"
    )


async def test_disabled_users_cannot_link(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    user = await _user(db, org.owner_id)
    code, _ = await linking.create_code(db, user, utcnow())
    user.disabled_at = utcnow()
    await db.flush()
    assert (await linking.link(db, _sender(), code, utcnow())).text == linking.BAD_CODE


async def test_unlink_from_the_dashboard_queues_a_goodbye(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    pending = Notification(channel_id=channel.id, kind="test", body={"title": "t"})
    db.add(pending)
    await db.flush()
    await linking.unlink(db, channel, via="dashboard", now=utcnow())
    assert channel.unlinked_at is not None
    await db.refresh(pending)
    assert pending.status == "skipped"
    goodbye = await db.scalar(
        select(Notification).where(
            Notification.channel_id == channel.id, Notification.kind == "system"
        )
    )
    assert goodbye is not None and goodbye.body is not None
    assert goodbye.body["title"] == "This chat was unlinked from Haltwatch."


async def test_unlink_from_telegram(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=8300)
    reply = await linking.chat_reply(db, _sender("8300", "8300"), "unlink")
    assert reply.unlink_channel_id == channel.id
    text = await linking.unlink_tap(db, _sender("8300", "8300"), channel.id, utcnow())
    assert text == "Unlinked."
    await db.refresh(channel)
    assert channel.unlinked_at is not None
    # Someone else's chat can't unlink it, and a second tap is harmless.
    assert await linking.unlink_tap(db, _sender("9999", "9999"), channel.id, utcnow()) == (
        "Not allowed."
    )


async def test_help_texts(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=8400)
    assert (await linking.chat_reply(db, _sender("8401", "8401"), "help")).text == linking.HELP
    linked = await linking.chat_reply(db, _sender("8400", "8400"), "start")
    assert f"This chat is linked to {org.owner_email}." in linked.text
    unlinked = await linking.chat_reply(db, _sender("8402", "8402"), "unlink")
    assert unlinked.unlink_channel_id is None


def test_attempt_limit() -> None:
    attempts = linking.LinkAttempts()
    for _ in range(5):
        assert attempts.allowed("1", 0.0)
        attempts.failed("1", 0.0)
    assert not attempts.allowed("1", 1.0)
    assert attempts.allowed("2", 1.0)
    assert attempts.allowed("1", 601.0)


async def test_relinking_the_same_chat_keeps_its_messages_working(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.notify.actions import handle_tap
    from haltwatch_server.notify.render import draft_incident, load_view, with_tokens
    from haltwatch_server.policy.incidents import open_incident
    from helpers import make_agent

    org = await make_org()
    user = await _user(db, org.owner_id)
    old = await make_channel(db, org.owner_id, chat_id=8500, label="@old")
    old.delivery_error, old.delivery_error_at = "Forbidden: bot was blocked", utcnow()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="agent_dead",
        severity="critical",
        summary="Dead",
        details={},
        now=utcnow(),
        agent_id=agent.id,
    )
    note = await db.scalar(select(Notification).where(Notification.incident_id == incident.id))
    assert note is not None
    note.status, note.external_message_id = "sent", "100"
    await db.flush()
    view = await load_view(db, note, public_url=None, now=utcnow())
    msg = await with_tokens(db, draft_incident(view, utcnow()), note.id, view, utcnow())
    [[ack]] = msg.actions

    code, _ = await linking.create_code(db, user, utcnow())
    reply = await linking.link(db, _sender("8500", "8501"), code, utcnow())
    assert reply.text.startswith("Linked to")
    active = list(
        await db.scalars(
            select(NotificationChannel).where(
                NotificationChannel.user_id == org.owner_id,
                NotificationChannel.unlinked_at.is_(None),
            )
        )
    )
    assert [c.id for c in active] == [old.id]
    await db.refresh(old)
    assert (old.external_user_id, old.label) == ("8501", "@dhruvil")
    assert old.delivery_error is None and old.delivery_error_at is None
    text = await handle_tap(db, _sender("8500", "8501"), ack.data.removeprefix("a:"), utcnow())
    assert text == "Acknowledged."


async def test_relinking_another_chat_unlinks_the_old_one_properly(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    user = await _user(db, org.owner_id)
    old = await make_channel(db, org.owner_id, chat_id=8600)
    code, _ = await linking.create_code(db, user, utcnow())
    await linking.link(db, _sender("8601", "8601"), code, utcnow())
    await db.refresh(old)
    assert old.unlinked_at is not None
    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "channel.unlinked", AuditLog.target_id == str(old.id)
        )
    )
    assert audit is not None and audit.details == {"via": "relink"}
    goodbye = await db.scalar(
        select(Notification).where(Notification.channel_id == old.id, Notification.kind == "system")
    )
    assert goodbye is not None and goodbye.body is not None
    assert goodbye.body["title"] == linking.GOODBYE
