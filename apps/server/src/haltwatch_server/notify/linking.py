"""One-time-code linking, unlinking and the bot's chat replies."""

import hashlib
import secrets
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.db.models import (
    ChannelLinkCode,
    NotificationChannel,
    User,
)
from haltwatch_server.db.models.base import IPAddress
from haltwatch_server.db.scoped import list_workspaces_for_user
from haltwatch_server.notify.alerts import queue_message, skip_pending
from haltwatch_server.notify.channel import ChatSender, Message
from haltwatch_server.notify.eligibility import active_channel

CODE_TTL = timedelta(minutes=10)
CODE_LENGTH = 10
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: no I, L, O, U
_LOOKALIKES = str.maketrans({"I": "1", "L": "1", "O": "0"})

BAD_CODE = "That code is invalid or expired. Make a new one in Haltwatch → Account."
TOO_MANY = "Too many attempts. Try again in 10 minutes."
PRIVATE_ONLY = "Link me in a private chat."
HELP = "This is the Haltwatch bot. To link it, open Haltwatch → Account → Link Telegram."
GOODBYE = "This chat was unlinked from Haltwatch."


@dataclass(frozen=True)
class Reply:
    text: str
    unlink_channel_id: uuid.UUID | None = None


def _hash(code: str) -> bytes:
    return hashlib.sha256(code.encode()).digest()


def normalize_code(text: str) -> str | None:
    cleaned = text.strip().upper().replace("-", "").replace(" ", "").translate(_LOOKALIKES)
    if len(cleaned) != CODE_LENGTH or any(c not in ALPHABET for c in cleaned):
        return None
    return cleaned


async def create_code(db: AsyncSession, user: User, now: datetime) -> tuple[str, datetime]:
    await db.execute(
        delete(ChannelLinkCode).where(
            ChannelLinkCode.user_id == user.id,
            ChannelLinkCode.type == "telegram",
            ChannelLinkCode.used_at.is_(None),
        )
    )
    code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LENGTH))
    expires = now + CODE_TTL
    db.add(
        ChannelLinkCode(
            user_id=user.id,
            type="telegram",
            code_hash=_hash(code),
            created_at=now,
            expires_at=expires,
        )
    )
    await record(
        db,
        action="channel.link_code_created",
        actor_type="user",
        actor_id=user.id,
        organization_id=user.organization_id,
        target_type="user",
        target_id=str(user.id),
    )
    await db.flush()
    return code, expires


async def _active_for_chat(db: AsyncSession, sender: ChatSender) -> NotificationChannel | None:
    return await db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.type == sender.type,
            NotificationChannel.address == sender.address,
            NotificationChannel.unlinked_at.is_(None),
        )
    )


async def _owned_workspaces(db: AsyncSession, user: User) -> list[str]:
    return [a.workspace.name for a in await list_workspaces_for_user(db, user) if a.can_write]


async def link(db: AsyncSession, sender: ChatSender, code: str, now: datetime) -> Reply:
    if not sender.private:
        return Reply(PRIVATE_ONLY)
    normalized = normalize_code(code)
    if normalized is None:
        return Reply(BAD_CODE)
    found = await db.scalar(
        select(ChannelLinkCode)
        .where(ChannelLinkCode.code_hash == _hash(normalized))
        .with_for_update()
    )
    if found is None or found.used_at is not None or found.expires_at <= now:
        return Reply(BAD_CODE)
    user = await db.get(User, found.user_id)
    if user is None or user.disabled_at is not None:
        return Reply(BAD_CODE)
    existing = await _active_for_chat(db, sender)
    if existing is not None and existing.user_id != user.id:
        return Reply(
            "This Telegram account is already linked to another Haltwatch user. "
            "Unlink it there first."
        )
    found.used_at = now
    current = await active_channel(db, user.id, sender.type)
    if current is not None and current.address == sender.address:
        # The same chat again (say, "Link again" after a block): keep the row, so the
        # messages already sent there keep working buttons.
        channel = current
        channel.external_user_id = sender.external_user_id
        channel.label = sender.label
        channel.verified_at = now
        channel.enabled = True
        channel.delivery_error, channel.delivery_error_at = None, None
    else:
        if current is not None:
            await unlink(db, current, via="relink", now=now)
            await db.flush()
        channel = NotificationChannel(
            user_id=user.id,
            type=sender.type,
            address=sender.address,
            external_user_id=sender.external_user_id,
            label=sender.label,
            verified_at=now,
            enabled=True,
        )
        db.add(channel)
    await db.flush()
    await record(
        db,
        action="channel.linked",
        actor_type="user",
        actor_id=user.id,
        organization_id=user.organization_id,
        target_type="notification_channel",
        target_id=str(channel.id),
        details={"type": sender.type, "label": sender.label},
    )
    owned = await _owned_workspaces(db, user)
    tail = (
        f"You'll get alerts for the workspaces you own: {', '.join(owned)}."
        if owned
        else "You don't own any workspaces yet, so no alerts will arrive."
    )
    return Reply(f"Linked to {user.email}. {tail}")


async def unlink(
    db: AsyncSession,
    channel: NotificationChannel,
    *,
    via: str,
    now: datetime,
    ip: IPAddress | None = None,
) -> None:
    if channel.unlinked_at is not None:
        return
    channel.unlinked_at = now
    await skip_pending(db, channel.id)
    user = await db.get(User, channel.user_id)
    assert user is not None
    await record(
        db,
        action="channel.unlinked",
        actor_type="user",
        actor_id=user.id,
        organization_id=user.organization_id,
        target_type="notification_channel",
        target_id=str(channel.id),
        ip=ip,
        details={"via": via},
    )
    await queue_message(db, channel, "system", Message(title=GOODBYE), now)


async def unlink_tap(
    db: AsyncSession, sender: ChatSender, channel_id: uuid.UUID, now: datetime
) -> str:
    channel = await db.get(NotificationChannel, channel_id)
    if (
        channel is None
        or channel.address != sender.address
        or channel.external_user_id != sender.external_user_id
    ):
        return "Not allowed."
    if channel.unlinked_at is not None:
        return "Already unlinked."
    await unlink(db, channel, via="telegram", now=now)
    return "Unlinked."


async def chat_reply(db: AsyncSession, sender: ChatSender, command: str) -> Reply:
    if not sender.private:
        return Reply(PRIVATE_ONLY)
    channel = await _active_for_chat(db, sender)
    if command == "unlink":
        if channel is None:
            return Reply("This chat isn't linked to Haltwatch.")
        return Reply("Unlink this chat from Haltwatch?", unlink_channel_id=channel.id)
    if channel is None:
        return Reply(HELP)
    email = await db.scalar(select(User.email).where(User.id == channel.user_id))
    return Reply(f"{HELP}\nThis chat is linked to {email}.")


class LinkAttempts:
    """Failed codes per chat, in memory (the poller runs in one process)."""

    def __init__(self, limit: int = 5, window_seconds: float = 600.0) -> None:
        self._limit = limit
        self._window = window_seconds
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _trim(self, chat: str, now: float) -> deque[float]:
        failures = self._failures[chat]
        while failures and failures[0] <= now - self._window:
            failures.popleft()
        return failures

    def allowed(self, chat: str, now_mono: float) -> bool:
        return len(self._trim(chat, now_mono)) < self._limit

    def failed(self, chat: str, now_mono: float) -> None:
        self._trim(chat, now_mono).append(now_mono)
