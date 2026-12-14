import asyncio
import logging
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD
from haltwatch_server.clock import utcnow
from haltwatch_server.config import Settings
from haltwatch_server.db.models import ChannelStatus
from haltwatch_server.notify.alerts import queue_message
from haltwatch_server.notify.channel import Message
from haltwatch_server.onboarding import create_org
from haltwatch_server.telegram.fake import FAKE_TOKEN, FakeTelegram
from haltwatch_server.telegram.runner import LOCK_PING_TIMEOUT, run_telegram
from helpers import make_channel, purge_org


def _settings(test_database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=test_database_url,
        telegram_bot_token=FAKE_TOKEN,
        telegram_api_url="http://fake-telegram",
    )


async def _status(sessions: async_sessionmaker[AsyncSession]) -> ChannelStatus | None:
    async with sessions() as db:
        return await db.scalar(select(ChannelStatus).where(ChannelStatus.type == "telegram"))


async def _wait_for(sessions: async_sessionmaker[AsyncSession], state: str) -> ChannelStatus:
    for _ in range(100):
        status = await _status(sessions)
        if status is not None and status.state == state:
            return status
        await asyncio.sleep(0.05)
    raise AssertionError(f"channel_status never became {state}; last {await _status(sessions)}")


@pytest.fixture
async def clean_status(committed_sessions: async_sessionmaker[AsyncSession]) -> None:
    async with committed_sessions() as db:
        await db.execute(delete(ChannelStatus))
        await db.commit()


async def test_one_runner_polls_and_a_second_waits(
    committed_sessions: async_sessionmaker[AsyncSession],
    test_database_url: str,
    clean_status: None,
) -> None:
    fake = FakeTelegram()
    transport = httpx.ASGITransport(app=fake.app)
    stop_first, stop_second = asyncio.Event(), asyncio.Event()
    first = asyncio.create_task(
        run_telegram(
            _settings(test_database_url),
            committed_sessions,
            stop_first,
            worker_id="first",
            transport=transport,
            retry_seconds=0.1,
        )
    )
    status = await _wait_for(committed_sessions, "polling")
    assert (status.holder, status.bot_username) == ("first", "haltwatch_test_bot")
    second = asyncio.create_task(
        run_telegram(
            _settings(test_database_url),
            committed_sessions,
            stop_second,
            worker_id="second",
            transport=transport,
            retry_seconds=0.1,
        )
    )
    await asyncio.sleep(0.5)
    assert (await _status(committed_sessions)).holder == "first"  # type: ignore[union-attr]
    stop_first.set()
    await asyncio.wait_for(first, 10)
    for _ in range(100):  # the second takes over once the lock is free
        status = await _status(committed_sessions)
        if status is not None and status.holder == "second" and status.state == "polling":
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("the second runner never took over")
    stop_second.set()
    await asyncio.wait_for(second, 10)


async def test_conflict_and_unauthorized_states_never_leak_the_token(
    committed_sessions: async_sessionmaker[AsyncSession],
    test_database_url: str,
    clean_status: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeTelegram()
    fake.fail(
        "getUpdates", status=409, description="Conflict: terminated by other getUpdates", times=1
    )
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_telegram(
            _settings(test_database_url),
            committed_sessions,
            stop,
            worker_id="w",
            transport=httpx.ASGITransport(app=fake.app),
            retry_seconds=0.1,
        )
    )
    status = await _wait_for(committed_sessions, "conflict")
    assert status.detail == "Another Haltwatch is polling this bot"
    await _wait_for(committed_sessions, "polling")  # the conflict passes
    fake.fail("getUpdates", status=401, description="Unauthorized", times=100)
    status = await _wait_for(committed_sessions, "unauthorized")
    assert FAKE_TOKEN not in (status.detail or "")
    stop.set()
    await asyncio.wait_for(task, 10)
    assert FAKE_TOKEN not in caplog.text


class _FakeLockConnection:
    """Grants the advisory lock; its liveness ping fails once `broken` is set."""

    def __init__(self) -> None:
        self.broken = False
        self.closed = False
        self.ping_timeouts: list[float | None] = []

    async def fetchval(
        self,
        query: str,
        *args: object,
        timeout: float | None = None,  # noqa: ASYNC109 - asyncpg's signature
    ) -> Any:
        if "pg_try_advisory_lock" in query:
            return True
        self.ping_timeouts.append(timeout)
        if self.broken:
            raise TimeoutError  # what asyncpg raises when the ping's timeout runs out
        return 1

    async def add_listener(self, *_: object) -> None:
        return None

    async def remove_listener(self, *_: object) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


async def test_a_lost_lock_connection_halts_and_reconnects(
    committed_sessions: async_sessionmaker[AsyncSession],
    test_database_url: str,
    clean_status: None,
) -> None:
    opened: list[_FakeLockConnection] = []

    async def connect() -> _FakeLockConnection:
        opened.append(_FakeLockConnection())
        return opened[-1]

    fake = FakeTelegram()
    stop = asyncio.Event()
    task = asyncio.create_task(
        run_telegram(
            _settings(test_database_url),
            committed_sessions,
            stop,
            worker_id="w",
            transport=httpx.ASGITransport(app=fake.app),
            retry_seconds=0.1,
            lock_check_seconds=0.05,
            connect=connect,
        )
    )
    await _wait_for(committed_sessions, "polling")
    first = opened[0]
    first.broken = True
    for _ in range(100):  # the runner drops the connection and takes the lock again
        if first.closed and len(opened) >= 2 and opened[1].ping_timeouts:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError(f"no reconnect: closed={first.closed}, opened={len(opened)}")
    assert first.ping_timeouts and set(first.ping_timeouts) == {LOCK_PING_TIMEOUT}
    await _wait_for(committed_sessions, "polling")
    stop.set()
    await asyncio.wait_for(task, 10)
    assert all(conn.closed for conn in opened)


async def test_a_401_met_by_the_sender_is_recorded(
    committed_sessions: async_sessionmaker[AsyncSession],
    test_database_url: str,
    clean_status: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    suffix = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Sender 401 {suffix}",
            owner_email=f"sender401{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        channel = await make_channel(db, org.owner_id)
        await queue_message(db, channel, "system", Message(title="Hello"), utcnow())
        await db.commit()
    fake = FakeTelegram()
    fake.fail("sendMessage", status=401, description="Unauthorized", times=100)
    stop = asyncio.Event()
    try:
        task = asyncio.create_task(
            run_telegram(
                _settings(test_database_url),
                committed_sessions,
                stop,
                worker_id="w",
                transport=httpx.ASGITransport(app=fake.app),
                retry_seconds=0.1,
            )
        )
        status = await _wait_for(committed_sessions, "unauthorized")
        assert FAKE_TOKEN not in (status.detail or "")
        await asyncio.wait_for(task, 10)  # the runner stops by itself until a restart
        assert FAKE_TOKEN not in caplog.text
    finally:
        stop.set()
        async with committed_sessions() as db:
            await purge_org(db, org)
            await db.commit()
