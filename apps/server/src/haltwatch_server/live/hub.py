"""One LISTEN connection per API process, fanning change signals out to open streams.

Signals only say "refetch", so a full queue drops its oldest entry and a lost connection
ends with a resync for everyone once it is back.
"""

import asyncio
import contextlib
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg
import structlog
from sqlalchemy import make_url
from sqlalchemy.dialects.postgresql.asyncpg import dialect as asyncpg_dialect

from haltwatch_server.live.signals import CHANNEL, RESYNC, Signal, parse_payload

log = structlog.get_logger(__name__)

Connect = Callable[[], Awaitable[Any]]


# Options SQLAlchemy's asyncpg adapter consumes itself; asyncpg.connect() doesn't know them.
_ADAPTER_ONLY_OPTIONS = ("prepared_statement_cache_size", "prepared_statement_name_func")


def asyncpg_connect_args(database_url: str) -> dict[str, Any]:
    """Keyword arguments for asyncpg.connect() from SQLAlchemy's postgresql+asyncpg:// URL.

    Built the way SQLAlchemy builds them, so query options such as ?ssl=require become
    connect arguments; in a plain DSN asyncpg would send them to Postgres as server settings.
    """
    dialect, url = asyncpg_dialect(), make_url(database_url)  # type: ignore[no-untyped-call]
    args, kwargs = dialect.create_connect_args(url)  # type: ignore[no-untyped-call]
    assert not args  # the asyncpg dialect passes everything by keyword
    for option in _ADAPTER_ONLY_OPTIONS:
        kwargs.pop(option, None)
    return dict(kwargs)


async def _back_off(delay: float) -> None:
    """The wait between connection attempts; tests replace it to see the delays."""
    await asyncio.sleep(delay)


class TooManyStreams(Exception):
    """The user already has the maximum number of open streams in this process."""


class Subscription:
    def __init__(self, hub: "ChangeHub", workspace_id: str, user_id: str, maxsize: int) -> None:
        self.workspace_id = workspace_id
        self.user_id = user_id
        self.dropped = 0
        self._hub = hub
        self._queue: asyncio.Queue[Signal] = asyncio.Queue(maxsize)
        self._closed = False

    def offer(self, signal: Signal) -> None:
        if self._queue.full():
            self._queue.get_nowait()
            self.dropped += 1
        self._queue.put_nowait(signal)

    async def get(self, timeout: float) -> Signal | None:  # noqa: ASYNC109
        """The next signal, or None after `timeout` seconds."""
        with contextlib.suppress(asyncio.QueueEmpty):
            return self._queue.get_nowait()
        if timeout <= 0:
            return None
        try:
            return await asyncio.wait_for(self._queue.get(), timeout)
        except TimeoutError:
            return None

    def drain(self) -> list[Signal]:
        items: list[Signal] = []
        while not self._queue.empty():
            items.append(self._queue.get_nowait())
        return items

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._hub._remove(self)


class ChangeHub:
    def __init__(
        self,
        connect: Connect | None,
        *,
        queue_size: int = 100,
        max_streams_per_user: int = 10,
        backoff_initial: float = 1.0,
        backoff_max: float = 30.0,
        health_interval: float = 15.0,
    ) -> None:
        self._connect = connect
        self._queue_size = queue_size
        self._max_streams = max_streams_per_user
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        self._health_interval = health_interval
        self._subscribers: dict[str, set[Subscription]] = defaultdict(set)
        self._streams_per_user: dict[str, int] = defaultdict(int)
        self._task: asyncio.Task[None] | None = None
        self._connected = False
        self._needs_resync = False

    @classmethod
    def for_database(
        cls, database_url: str, *, application_name: str = "haltwatch-live", **options: Any
    ) -> "ChangeHub":
        connect_args = asyncpg_connect_args(database_url)
        server_settings = {
            **connect_args.pop("server_settings", {}),
            "application_name": application_name,
        }

        async def connect() -> Any:
            return await asyncpg.connect(
                **connect_args, timeout=10, server_settings=server_settings
            )

        return cls(connect, **options)

    @property
    def connected(self) -> bool:
        return self._connected

    def subscribe(self, workspace_id: str, user_id: str) -> Subscription:
        if self._streams_per_user[user_id] >= self._max_streams:
            raise TooManyStreams()
        subscription = Subscription(self, workspace_id, user_id, self._queue_size)
        self._subscribers[workspace_id].add(subscription)
        self._streams_per_user[user_id] += 1
        return subscription

    def _remove(self, subscription: Subscription) -> None:
        subscribers = self._subscribers.get(subscription.workspace_id)
        if subscribers is not None:
            subscribers.discard(subscription)
            if not subscribers:
                del self._subscribers[subscription.workspace_id]
        remaining = self._streams_per_user.get(subscription.user_id, 0) - 1
        if remaining > 0:
            self._streams_per_user[subscription.user_id] = remaining
        else:
            self._streams_per_user.pop(subscription.user_id, None)

    def dispatch(self, payload: str) -> None:
        parsed = parse_payload(payload)
        if parsed is None:
            log.warning("live_payload_ignored", payload=payload[:200])
            return
        workspace_id, signal = parsed
        if not (
            signal.agents
            or signal.runs
            or signal.incidents
            or signal.approvals
            or signal.budgets
            or signal.all
            or signal.resync
        ):
            return  # names nothing to refetch
        for subscription in list(self._subscribers.get(workspace_id, ())):
            subscription.offer(signal)

    def broadcast_resync(self) -> None:
        for subscribers in list(self._subscribers.values()):
            for subscription in list(subscribers):
                subscription.offer(RESYNC)

    async def start(self) -> None:
        if self._connect is None or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="haltwatch-change-hub")
        self._task.add_done_callback(_log_crash)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            # A crash was logged when it happened (`_log_crash`); stopping doesn't raise it.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    def _on_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        self.dispatch(payload)

    async def _run(self) -> None:
        assert self._connect is not None
        delay = self._backoff_initial
        while True:
            try:
                conn = await self._connect()
            except Exception as exc:  # any failure to connect: retry with back-off
                log.warning("live_listen_connect_failed", error=type(exc).__name__)
                self._needs_resync = True
            else:
                try:
                    await self._listen(conn)
                except Exception as exc:
                    log.warning("live_listen_lost", error=type(exc).__name__)
                finally:
                    if self._connected:  # the session got as far as LISTEN: back-off restarts
                        delay = self._backoff_initial
                    self._connected = False
                    await _close_quietly(conn)
                self._needs_resync = True
            await _back_off(delay)
            delay = min(delay * 2, self._backoff_max)

    async def _listen(self, conn: Any) -> None:
        """Listen until the connection is lost. Returns normally when Postgres closes it."""
        lost = asyncio.Event()
        conn.add_termination_listener(lambda _conn: lost.set())
        await conn.add_listener(CHANNEL, self._on_notify)
        self._connected = True
        if self._needs_resync:
            self._needs_resync = False
            self.broadcast_resync()
        while not lost.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(lost.wait(), timeout=self._health_interval)
            if not lost.is_set():
                # Raises if the connection died quietly; the timeout covers a half-open one.
                await asyncio.wait_for(conn.fetchval("SELECT 1"), timeout=self._health_interval)


def _log_crash(task: "asyncio.Task[None]") -> None:
    """Live updates are dead until the process restarts if the loop ever exits: say so."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("live_hub_crashed", error=type(exc).__name__, exc_info=exc)


async def _close_quietly(conn: Any) -> None:
    try:
        await asyncio.wait_for(conn.close(), timeout=2)
    except Exception:
        conn.terminate()
