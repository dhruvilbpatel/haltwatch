"""The Telegram runner inside the worker.

Only the worker holding the Postgres advisory lock polls the bot and sends: one dedicated
connection holds the lock and LISTENs for the outbox signal. Others retry every 30 s and
take over when the holder goes away."""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import httpx
import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from haltwatch_server.clock import utcnow
from haltwatch_server.config import Settings
from haltwatch_server.db.models import ChannelStatus
from haltwatch_server.live.hub import asyncpg_connect_args
from haltwatch_server.logging import quiet_token_loggers
from haltwatch_server.notify.alerts import OUTBOX_CHANNEL
from haltwatch_server.notify.channel import (
    ChannelError,
    PollingConflict,
    Unauthorized,
)
from haltwatch_server.notify.sender import Dispatcher, SenderConfig
from haltwatch_server.telegram.adapter import TelegramChannel
from haltwatch_server.telegram.poller import Poller
from haltwatch_server.telegram.redact import redact, safe_error

log = structlog.get_logger(__name__)

LOCK_KEY = 7_316_100_042  # pg advisory lock for "haltwatch.telegram"
CONFLICT_DETAIL = "Another Haltwatch is polling this bot"
MAX_BACKOFF = 60.0
LOCK_PING_TIMEOUT = 5.0  # a half-open connection must not hide a lost lock for minutes


async def set_status(
    sessions: async_sessionmaker[AsyncSession],
    state: str,
    *,
    bot_username: str | None = None,
    detail: str | None = None,
    holder: str | None = None,
    polled: bool = False,
    token: str | None = None,
) -> None:
    now = utcnow()
    values: dict[str, Any] = {
        "type": "telegram",
        "state": state,
        "detail": redact(detail, token) if detail else None,
        "updated_at": now,
    }
    if bot_username is not None:
        values["bot_username"] = bot_username
    if holder is not None:
        values["holder"] = holder
    elif state == "off":
        values["holder"] = None  # nobody holds the bot while it is off
    if polled:
        values["last_poll_at"] = now
    async with sessions() as db:
        await db.execute(
            insert(ChannelStatus)
            .values(**values)
            .on_conflict_do_update(index_elements=["type"], set_=values)
        )
        await db.commit()


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def run_telegram(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    *,
    worker_id: str,
    transport: httpx.AsyncBaseTransport | None = None,
    retry_seconds: float = 30.0,
    lock_check_seconds: float = 15.0,
    connect: Callable[[], Awaitable[Any]] | None = None,
) -> None:
    assert settings.telegram_bot_token is not None
    token = settings.telegram_bot_token.get_secret_value()
    quiet_token_loggers()  # whoever started us: httpx and PTB log URLs with the token
    connect_args = asyncpg_connect_args(settings.database_url)

    async def default_connect() -> Any:
        return await asyncpg.connect(
            **connect_args, timeout=10, server_settings={"application_name": "haltwatch-telegram"}
        )

    opener = connect or default_connect
    while not stop.is_set():
        conn: Any = None
        try:
            conn = await opener()
            if not await conn.fetchval("SELECT pg_try_advisory_lock($1)", LOCK_KEY):
                await conn.close()
                conn = None
                await _sleep(stop, retry_seconds)
                continue
            await _hold(
                settings,
                sessions,
                stop,
                conn,
                token,
                worker_id,
                transport,
                retry_seconds,
                lock_check_seconds,
            )
        except Unauthorized:
            return  # _hold already recorded the state; wait for a restart
        except Exception as exc:
            log.warning("telegram_runner_error", error=safe_error(exc, token))
            await _sleep(stop, retry_seconds)
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    await conn.close()  # closing releases the session-level lock


async def _hold(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    conn: Any,
    token: str,
    worker_id: str,
    transport: httpx.AsyncBaseTransport | None,
    retry_seconds: float,
    lock_check_seconds: float,
) -> None:
    channel = TelegramChannel(token, settings.telegram_api_url, transport=transport)
    try:
        await _serve(
            settings,
            sessions,
            stop,
            conn,
            token,
            worker_id,
            channel,
            retry_seconds,
            lock_check_seconds,
        )
    finally:
        await channel.close()


async def _serve(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    stop: asyncio.Event,
    conn: Any,
    token: str,
    worker_id: str,
    channel: TelegramChannel,
    retry_seconds: float,
    lock_check_seconds: float,
) -> None:
    await set_status(sessions, "starting", holder=worker_id, token=token)
    backoff = 1.0
    while not stop.is_set():
        try:
            username = await channel.start()
            break
        except Unauthorized as exc:
            await set_status(sessions, "unauthorized", detail=str(exc), token=token)
            raise
        except ChannelError as exc:
            await set_status(sessions, "error", detail=str(exc), token=token)
            await _sleep(stop, backoff)
            backoff = min(backoff * 2, MAX_BACKOFF)
    else:
        return
    await set_status(sessions, "polling", bot_username=username, holder=worker_id, polled=True)

    dispatcher = Dispatcher(
        sessions, channel, SenderConfig(public_url=settings.public_url, token=token)
    )

    def listener(*_: object) -> None:
        dispatcher.wake.set()

    await conn.add_listener(OUTBOX_CHANNEL, listener)
    state: dict[str, Any] = {"value": "polling", "last_mark": 0.0}

    async def on_poll() -> None:
        loop = asyncio.get_running_loop()
        if state["value"] != "polling" or loop.time() - float(state["last_mark"]) >= 30:
            state["value"], state["last_mark"] = "polling", loop.time()
            await set_status(sessions, "polling", polled=True, holder=worker_id)

    halt = asyncio.Event()

    async def watch_lock() -> None:
        while not halt.is_set() and not stop.is_set():
            await _sleep(halt, lock_check_seconds)
            if halt.is_set():
                return
            try:
                await conn.fetchval("SELECT 1", timeout=LOCK_PING_TIMEOUT)
            except Exception as exc:  # includes the timeout: treat the lock as lost
                log.warning("telegram_lock_connection_lost", error=safe_error(exc, token))
                halt.set()

    async def poll_forever() -> None:
        poller = Poller(sessions, channel, on_poll=on_poll)
        delay = 1.0
        while not halt.is_set():
            try:
                await poller.run(halt)
                return
            except PollingConflict:
                if state["value"] != "conflict":
                    log.warning("telegram_conflict")
                state["value"] = "conflict"
                await set_status(sessions, "conflict", detail=CONFLICT_DETAIL)
                await _sleep(halt, retry_seconds)
            except Unauthorized as exc:
                state["value"] = "unauthorized"
                await set_status(sessions, "unauthorized", detail=str(exc), token=token)
                raise
            except Exception as exc:
                error = safe_error(exc, token)
                if state["value"] != "error":
                    log.warning("telegram_poll_error", error=error)
                state["value"] = "error"
                await set_status(sessions, "error", detail=error, token=token)
                await _sleep(halt, delay)
                delay = min(delay * 2, MAX_BACKOFF)

    async def send_forever() -> None:
        delay = 1.0
        while not halt.is_set():
            try:
                await dispatcher.run(halt)
                return
            except Unauthorized as exc:
                state["value"] = "unauthorized"
                await set_status(sessions, "unauthorized", detail=str(exc), token=token)
                raise
            except Exception as exc:
                log.error("telegram_sender_crashed", error=safe_error(exc, token))
                await _sleep(halt, delay)
                delay = min(delay * 2, MAX_BACKOFF)

    async def relay_stop() -> None:
        # Ends on halt too (a lost lock connection), or asyncio.wait below would never return.
        waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(halt.wait())]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        halt.set()

    tasks = [
        asyncio.create_task(poll_forever()),
        asyncio.create_task(send_forever()),
        asyncio.create_task(watch_lock()),
        asyncio.create_task(relay_stop()),
    ]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            if (failure := task.exception()) is not None:
                raise failure
        await halt.wait()
    finally:
        halt.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await conn.remove_listener(OUTBOX_CHANNEL, listener)
