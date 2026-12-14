"""A TelegramChannel wired to an in-process FakeTelegram, for tests."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.telegram.adapter import TelegramChannel
from haltwatch_server.telegram.fake import FAKE_TOKEN, FakeTelegram


@asynccontextmanager
async def fake_channel(
    username: str = "haltwatch_test_bot",
) -> AsyncIterator[tuple[FakeTelegram, TelegramChannel]]:
    fake = FakeTelegram(username=username)
    channel = TelegramChannel(
        FAKE_TOKEN, "http://fake-telegram", transport=httpx.ASGITransport(app=fake.app)
    )
    await channel.start()
    try:
        yield fake, channel
    finally:
        await channel.close()


class SameSession:
    """Lets code that opens its own sessions run inside the test's rolled-back transaction."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    def __call__(self) -> "SameSession":
        return self

    async def __aenter__(self) -> AsyncSession:
        return self.db

    async def __aexit__(self, *exc: object) -> None:
        return None
