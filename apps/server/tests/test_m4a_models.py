import hashlib
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    ActionToken,
    AlertPreference,
    ChannelLinkCode,
    ChannelStatus,
    Incident,
    Notification,
    NotificationChannel,
)


async def _channel(db: AsyncSession, user_id: object, address: str = "1001") -> NotificationChannel:
    channel = NotificationChannel(user_id=user_id, type="telegram", address=address)
    db.add(channel)
    await db.flush()
    return channel


async def test_one_active_link_per_user_and_per_chat(db: AsyncSession, make_org: MakeOrg) -> None:
    first, second = await make_org(), await make_org()
    old = await _channel(db, first.owner_id, "1001")
    old.unlinked_at = utcnow()
    await db.flush()
    await _channel(db, first.owner_id, "1001")  # relinking the same chat after unlinking
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await _channel(db, first.owner_id, "2002")  # a second active link
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await _channel(db, second.owner_id, "1001")  # the chat is linked to someone else


async def test_notification_defaults_and_one_alert_per_incident_and_channel(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await _channel(db, org.owner_id)
    incident = Incident(workspace_id=org.workspace_id, type="other", severity="info", summary="x")
    db.add(incident)
    await db.flush()
    alert = Notification(
        channel_id=channel.id, incident_id=incident.id, workspace_id=org.workspace_id, kind="alert"
    )
    db.add(alert)
    await db.flush()
    await db.refresh(alert)
    assert (alert.status, alert.attempts, alert.sync_pending) == ("pending", 0, False)
    assert alert.run_after is not None
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(
                Notification(
                    channel_id=channel.id,
                    incident_id=incident.id,
                    workspace_id=org.workspace_id,
                    kind="alert",
                )
            )
            await db.flush()
    db.add(  # replies to the same incident are fine
        Notification(
            channel_id=channel.id,
            incident_id=incident.id,
            workspace_id=org.workspace_id,
            kind="reply",
            parent_id=alert.id,
            body={"title": "Resolved", "lines": []},
        )
    )
    await db.flush()


async def test_checks_reject_unknown_values(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    channel = await _channel(db, org.owner_id)
    for statement in (
        "UPDATE notifications SET kind = 'sms' WHERE channel_id = :c",
        "UPDATE notifications SET status = 'lost' WHERE channel_id = :c",
        "UPDATE notifications SET pending_confirm = 'pause' WHERE channel_id = :c",
    ):
        db.add(Notification(channel_id=channel.id, kind="test", body={"title": "t", "lines": []}))
        await db.flush()
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                await db.execute(text(statement), {"c": channel.id})


async def test_preferences_tokens_codes_and_status(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    pref = AlertPreference(user_id=org.owner_id, workspace_id=org.workspace_id)
    db.add(pref)
    await db.flush()
    await db.refresh(pref)
    assert (pref.enabled, pref.muted_types) == (True, ["budget_soft"])
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            pref.muted_types = ["budget_soft", "nonsense"]
            await db.flush()

    code = ChannelLinkCode(
        user_id=org.owner_id,
        type="telegram",
        code_hash=hashlib.sha256(b"ABCDE12345").digest(),
        expires_at=utcnow() + timedelta(minutes=10),
    )
    db.add(code)
    channel = await _channel(db, org.owner_id)
    note = Notification(channel_id=channel.id, kind="test", body={"title": "t", "lines": []})
    db.add(note)
    await db.flush()
    token = ActionToken(
        token_hash=hashlib.sha256(b"x").digest(),
        notification_id=note.id,
        action="acknowledge",
        expires_at=utcnow() + timedelta(days=7),
    )
    db.add(token)
    db.add(ChannelStatus(type="telegram", state="polling", bot_username="haltwatch_test_bot"))
    await db.flush()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(
                ActionToken(
                    token_hash=hashlib.sha256(b"y").digest(),
                    notification_id=note.id,
                    action="explode",
                    expires_at=utcnow(),
                )
            )
            await db.flush()
    assert (await db.scalar(select(ChannelStatus.state))) == "polling"


async def test_incident_events_and_commands_accept_new_values(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    incident = Incident(workspace_id=org.workspace_id, type="other", severity="info", summary="x")
    db.add(incident)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO incident_events (incident_id, kind, actor_type, message) "
            "VALUES (:i, 'notified', 'system', 'Alert sent')"
        ),
        {"i": incident.id},
    )
    assert incident.notified_at is None
    columns = await db.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = 'users'")
    )
    assert "telegram_chat_id" not in set(columns.scalars())
