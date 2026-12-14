"""TelegramChannel: the Channel interface over python-telegram-bot's low-level Bot.

Every method raises only notify.channel errors, with the token redacted."""

import contextlib
from datetime import timedelta
from typing import ClassVar

import httpx
from telegram import Bot, ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
)
from telegram.request import HTTPXRequest

from haltwatch_server.notify.channel import (
    ChannelError,
    Message,
    MessageGone,
    PermanentError,
    PollingConflict,
    RateLimited,
    RecipientUnreachable,
    TransientError,
    Unauthorized,
)
from haltwatch_server.telegram.format import keyboard, to_html
from haltwatch_server.telegram.redact import safe_error

SEND_TIMEOUT = 10.0
POLL_GRACE = 10.0  # added to the long-poll timeout for the HTTP read timeout


class TelegramChannel:
    type: ClassVar[str] = "telegram"

    def __init__(
        self, token: str, api_url: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._token = token
        extra = {"transport": transport} if transport is not None else {}
        self.bot = Bot(
            token,
            base_url=f"{api_url.rstrip('/')}/bot",
            request=HTTPXRequest(read_timeout=SEND_TIMEOUT, httpx_kwargs=extra),
            get_updates_request=HTTPXRequest(read_timeout=60.0, httpx_kwargs=extra),
        )
        self.username: str | None = None

    def _error(self, exc: TelegramError) -> ChannelError:
        text = safe_error(exc, self._token)
        lowered = str(exc).lower()
        if isinstance(exc, RetryAfter):
            delay = exc.retry_after
            seconds = delay.total_seconds() if isinstance(delay, timedelta) else float(delay)
            return RateLimited(seconds)
        if isinstance(exc, Forbidden):
            return RecipientUnreachable(text)
        if isinstance(exc, InvalidToken):
            return Unauthorized(text)
        if isinstance(exc, Conflict):
            return PollingConflict(text)
        if isinstance(exc, BadRequest):  # before NetworkError: BadRequest subclasses it
            if "chat not found" in lowered:
                return RecipientUnreachable(text)
            if "message to edit not found" in lowered or "message can't be edited" in lowered:
                return MessageGone(text)
            return PermanentError(text)
        if isinstance(exc, NetworkError):  # includes TimedOut and 5xx
            return TransientError(text)
        return TransientError(text)

    async def start(self) -> str:
        try:
            await self.bot.initialize()
            me = await self.bot.get_me()
            await self.bot.delete_webhook()
        except TelegramError as exc:
            await self.close()
            raise self._error(exc) from None
        if not me.username:
            await self.close()
            raise PermanentError("The bot has no username")
        self.username = me.username
        return me.username

    async def close(self) -> None:
        with contextlib.suppress(TelegramError):
            await self.bot.shutdown()

    async def get_updates(self, offset: int | None, timeout: float) -> list[Update]:  # noqa: ASYNC109
        try:
            updates = await self.bot.get_updates(
                offset=offset,
                timeout=timedelta(seconds=timeout),
                allowed_updates=["message", "callback_query"],
                read_timeout=timeout + POLL_GRACE,
            )
        except TelegramError as exc:
            raise self._error(exc) from None
        return list(updates)

    async def send(self, address: str, msg: Message, *, silent: bool) -> str:
        try:
            sent = await self.bot.send_message(
                chat_id=int(address),
                text=to_html(msg),
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard(msg),
                disable_notification=silent,
            )
        except TelegramError as exc:
            raise self._error(exc) from None
        return str(sent.message_id)

    async def reply(self, address: str, parent_id: str, msg: Message, *, silent: bool) -> str:
        try:
            sent = await self.bot.send_message(
                chat_id=int(address),
                text=to_html(msg),
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard(msg),
                disable_notification=silent,
                reply_parameters=ReplyParameters(
                    message_id=int(parent_id), allow_sending_without_reply=True
                ),
            )
        except TelegramError as exc:
            raise self._error(exc) from None
        return str(sent.message_id)

    async def edit(self, address: str, message_id: str, msg: Message) -> None:
        try:
            await self.bot.edit_message_text(
                chat_id=int(address),
                message_id=int(message_id),
                text=to_html(msg),
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard(msg),
            )
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise self._error(exc) from None
        except TelegramError as exc:
            raise self._error(exc) from None

    async def answer(self, tap_ref: str, text: str) -> None:
        try:
            await self.bot.answer_callback_query(tap_ref, text=text[:200])
        except TelegramError as exc:
            raise self._error(exc) from None
