"""Long polling: Telegram updates → linking, taps and chat replies.

Each update is handled in its own transaction. The update offset lives in memory; updates
Telegram delivers again after a restart are harmless (single-use codes and tokens,
idempotency keys on commands)."""

import asyncio
import contextlib
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

import structlog
from telegram import Update

from haltwatch_server.clock import utcnow
from haltwatch_server.notify import linking
from haltwatch_server.notify.actions import handle_tap
from haltwatch_server.notify.channel import (
    ACTION_PREFIX,
    UNLINK_PREFIX,
    Action,
    ChannelError,
    ChatSender,
    Message,
)
from haltwatch_server.notify.sender import Sessions
from haltwatch_server.telegram.adapter import TelegramChannel
from haltwatch_server.telegram.redact import safe_error

log = structlog.get_logger(__name__)

_BARE_CODE = re.compile(r"[0-9A-Za-z]+(?:-[0-9A-Za-z]+)*")  # one token, dashes allowed
SOMETHING_WRONG = "Something went wrong. Try again, or use the dashboard."


def _looks_like_code(text: str) -> bool:
    """A single token as long as a code once its dashes go; anything else gets the help."""
    return (
        _BARE_CODE.fullmatch(text) is not None and len(text.replace("-", "")) == linking.CODE_LENGTH
    )


@dataclass(frozen=True)
class Inbound:
    kind: Literal["link", "tap", "unlink_tap", "command", "ignore"]
    sender: ChatSender | None = None
    code: str | None = None
    data: str | None = None
    command: str | None = None
    tap_ref: str | None = None


def _sender(
    chat_id: int, chat_type: str, user_id: int, username: str | None, first: str
) -> ChatSender:
    return ChatSender(
        type="telegram",
        address=str(chat_id),
        external_user_id=str(user_id),
        label=f"@{username}" if username else first,
        private=chat_type == "private",
    )


def parse_update(update: Update) -> Inbound:
    query = update.callback_query
    if query is not None:
        message = query.message
        if message is None or query.data is None:
            return Inbound("ignore")
        sender = _sender(
            message.chat.id,
            message.chat.type,
            query.from_user.id,
            query.from_user.username,
            query.from_user.first_name,
        )
        data = str(query.data)
        if data.startswith(ACTION_PREFIX):
            return Inbound("tap", sender, data=data.removeprefix(ACTION_PREFIX), tap_ref=query.id)
        if data.startswith(UNLINK_PREFIX):
            return Inbound(
                "unlink_tap", sender, data=data.removeprefix(UNLINK_PREFIX), tap_ref=query.id
            )
        return Inbound("ignore", sender, tap_ref=query.id)
    message = update.message
    if message is None or message.from_user is None or message.text is None:
        return Inbound("ignore")
    sender = _sender(
        message.chat.id,
        message.chat.type,
        message.from_user.id,
        message.from_user.username,
        message.from_user.first_name,
    )
    text = message.text.strip()
    if text.startswith("/"):
        command, _, rest = text[1:].partition(" ")
        command = command.split("@", 1)[0].lower()  # "/start@haltwatch_bot"
        if command == "start" and rest.strip():
            return Inbound("link", sender, code=rest.strip())
        if command in ("start", "help", "unlink"):
            return Inbound("command", sender, command=command)
        return Inbound("command", sender, command="text")
    if _looks_like_code(text):
        return Inbound("link", sender, code=text)
    return Inbound("command", sender, command="text")


class Poller:
    def __init__(
        self,
        sessions: Sessions,
        channel: TelegramChannel,
        *,
        on_poll: Callable[[], Awaitable[None]],
        clock: Callable[[], datetime] = utcnow,
        monotonic: Callable[[], float] = time.monotonic,
        timeout: float = 30.0,
    ) -> None:
        self._sessions = sessions
        self._channel = channel
        self._on_poll = on_poll
        self._clock = clock
        self._mono = monotonic
        self._timeout = timeout
        self._offset: int | None = None
        self._attempts = linking.LinkAttempts()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            poll = asyncio.ensure_future(self._channel.get_updates(self._offset, self._timeout))
            halt = asyncio.ensure_future(stop.wait())
            done, _ = await asyncio.wait({poll, halt}, return_when=asyncio.FIRST_COMPLETED)
            if poll not in done:
                poll.cancel()
                with contextlib.suppress(asyncio.CancelledError, ChannelError):
                    await poll
                return
            halt.cancel()
            updates = poll.result()  # raises channel errors to the runner
            await self._on_poll()
            for update in updates:
                self._offset = update.update_id + 1
                await self.handle(update)

    async def _say(self, address: str, text: str, unlink_id: uuid.UUID | None = None) -> None:
        actions: tuple[tuple[Action, ...], ...] = ()
        if unlink_id is not None:
            actions = (
                (Action("unlink", "Confirm unlink", f"{UNLINK_PREFIX}{unlink_id}", "danger"),),
            )
        msg = Message(title="", lines=tuple(text.split("\n")), actions=actions)  # plain text
        try:
            await self._channel.send(address, msg, silent=False)
        except ChannelError as exc:
            log.warning("telegram_reply_failed", error=str(exc))

    async def _answer(self, tap_ref: str | None, text: str) -> None:
        if tap_ref is None:
            return
        try:
            await self._channel.answer(tap_ref, text)
        except ChannelError as exc:  # Telegram's window for answers is about 15 s
            log.info("telegram_answer_failed", error=str(exc))

    async def handle(self, update: Update) -> None:
        inbound = parse_update(update)
        sender = inbound.sender
        if inbound.kind == "ignore" or sender is None:
            await self._answer(inbound.tap_ref, "")
            return
        now = self._clock()
        try:
            async with self._sessions() as db:
                if inbound.kind == "tap":
                    text = await handle_tap(db, sender, inbound.data or "", now)
                    await db.commit()
                    await self._answer(inbound.tap_ref, text)
                elif inbound.kind == "unlink_tap":
                    try:
                        channel_id = uuid.UUID(inbound.data or "")
                    except ValueError:
                        await self._answer(inbound.tap_ref, "Not allowed.")
                        return
                    text = await linking.unlink_tap(db, sender, channel_id, now)
                    await db.commit()
                    await self._answer(inbound.tap_ref, text)
                elif inbound.kind == "link":
                    if not self._attempts.allowed(sender.address, self._mono()):
                        await self._say(sender.address, linking.TOO_MANY)
                        return
                    reply = await linking.link(db, sender, inbound.code or "", now)
                    await db.commit()
                    if reply.text == linking.BAD_CODE:
                        self._attempts.failed(sender.address, self._mono())
                    await self._say(sender.address, reply.text)
                else:
                    reply = await linking.chat_reply(db, sender, inbound.command or "text")
                    await self._say(sender.address, reply.text, reply.unlink_channel_id)
        except Exception as exc:
            log.error("telegram_update_failed", error=safe_error(exc))
            if inbound.kind in ("tap", "unlink_tap"):
                await self._answer(inbound.tap_ref, SOMETHING_WRONG)
