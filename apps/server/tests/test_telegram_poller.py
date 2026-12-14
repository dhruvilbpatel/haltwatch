import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import NotificationChannel, User
from haltwatch_server.notify import linking
from haltwatch_server.telegram.poller import Poller, parse_update
from helpers import make_channel
from telegram_helpers import SameSession, fake_channel


async def _noop() -> None:
    return None


async def test_parse_updates() -> None:
    async with fake_channel() as (fake, tg):
        fake.push_text(1, 1, "/start ABCDE12345")
        fake.push_text(1, 1, "abcde-12345")
        fake.push_text(1, 1, "/unlink")
        fake.push_text(1, 1, "hello")
        fake.push_text(-5, 1, "/start ABCDE12345", chat_type="group")
        fake.push_callback(1, 1, "a:" + "x" * 22, message_id=100)
        fake.push_callback(1, 1, "u:0190a000-0000-7000-8000-000000000001", message_id=100)
        updates = await tg.get_updates(None, 0)
    parsed = [parse_update(u) for u in updates]
    assert [(p.kind, p.code, p.command) for p in parsed[:4]] == [
        ("link", "ABCDE12345", None),
        ("link", "abcde-12345", None),
        ("command", None, "unlink"),
        ("command", None, "text"),
    ]
    assert (
        parsed[4].kind == "link" and parsed[4].sender is not None and not parsed[4].sender.private
    )
    assert (parsed[5].kind, parsed[5].data) == ("tap", "x" * 22)
    assert parsed[6].kind == "unlink_tap"
    assert parsed[0].sender is not None and parsed[0].sender.label == "@tester"


async def test_linking_through_the_bot(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    user = await db.get(User, org.owner_id)
    assert user is not None
    code, _ = await linking.create_code(db, user, utcnow())
    async with fake_channel() as (fake, tg):
        poller = Poller(SameSession(db), tg, on_poll=_noop)
        fake.push_text(9001, 9001, f"/start {code}")
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        [answer] = fake.sent("sendMessage")
        assert answer["text"].startswith(f"Linked to {org.owner_email}.")
    channel = await db.scalar(
        select(NotificationChannel).where(NotificationChannel.user_id == org.owner_id)
    )
    assert channel is not None and channel.address == "9001"


async def test_failed_codes_are_limited(db: AsyncSession) -> None:
    async with fake_channel() as (fake, tg):
        poller = Poller(SameSession(db), tg, on_poll=_noop)
        for _ in range(6):
            fake.push_text(9002, 9002, "/start ZZZZZZZZZZ")
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        texts = [m["text"] for m in fake.sent("sendMessage")]
    assert texts[:5] == [linking.BAD_CODE] * 5
    assert texts[5] == linking.TOO_MANY


async def test_a_tap_is_answered(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=9003)
    async with fake_channel() as (fake, tg):
        poller = Poller(SameSession(db), tg, on_poll=_noop)
        fake.push_callback(9003, 9003, "a:" + "q" * 22, message_id=100)
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        assert fake.answers[-1]["text"] == "This button is out of date."


async def test_unlink_confirmation_button(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=9004)
    async with fake_channel() as (fake, tg):
        poller = Poller(SameSession(db), tg, on_poll=_noop)
        fake.push_text(9004, 9004, "/unlink")
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        [prompt] = fake.sent("sendMessage")
        data = prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert data == f"u:{channel.id}"
        fake.push_callback(9004, 9004, data, message_id=100)
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        assert fake.answers[-1]["text"] == "Unlinked."
    await db.refresh(channel)
    assert channel.unlinked_at is not None


async def test_run_stops_when_asked(db: AsyncSession) -> None:
    polled: list[bool] = []

    async def on_poll() -> None:
        polled.append(True)

    async with fake_channel() as (_, tg):
        stop = asyncio.Event()
        poller = Poller(SameSession(db), tg, on_poll=on_poll, timeout=0.1)
        task = asyncio.create_task(poller.run(stop))
        await asyncio.sleep(0.3)
        stop.set()
        await asyncio.wait_for(task, 5)
    assert polled


async def test_ordinary_text_is_not_a_link_attempt() -> None:
    texts = ["hello world", "thanks a lot", "what is this", "ABCDE-12345", "abcde12345", "hi"]
    async with fake_channel() as (fake, tg):
        for text in texts:
            fake.push_text(1, 1, text)
        updates = await tg.get_updates(None, 0)
    kinds = [parse_update(u).kind for u in updates]
    assert kinds == ["command", "command", "command", "link", "link", "command"]
