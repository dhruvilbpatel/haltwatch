import pytest
from telegram.error import BadRequest

from haltwatch_server.notify.channel import (
    Action,
    Message,
    MessageGone,
    PermanentError,
    PollingConflict,
    RateLimited,
    RecipientUnreachable,
    TransientError,
    Unauthorized,
)
from haltwatch_server.telegram.fake import FAKE_TOKEN
from telegram_helpers import fake_channel

MSG = Message(
    title="Budget exceeded",
    lines=("spender · Production",),
    severity="critical",
    actions=((Action("resume", "Resume", "a:abc"),),),
)


async def test_start_reads_the_username_and_deletes_the_webhook() -> None:
    async with fake_channel("my_bot") as (fake, channel):
        methods = [c.method for c in fake.calls]
        assert "getMe" in methods and "deleteWebhook" in methods  # initialize() also calls getMe
        assert channel.username == "my_bot"


async def test_send_edit_reply_answer() -> None:
    async with fake_channel() as (fake, channel):
        message_id = await channel.send("1001", MSG, silent=True)
        stored = fake.messages[("1001", int(message_id))]
        assert stored["text"].startswith("<b>Critical · Budget exceeded</b>")
        assert stored["disable_notification"] is True
        assert stored["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "a:abc"

        await channel.edit("1001", message_id, Message(title="Resolved"))
        assert fake.messages[("1001", int(message_id))]["text"] == "<b>Resolved</b>"
        assert fake.messages[("1001", int(message_id))]["reply_markup"] is None

        reply_id = await channel.reply("1001", message_id, Message(title="Recovered"), silent=False)
        assert fake.messages[("1001", int(reply_id))]["reply_to"] == int(message_id)

        fake.push_callback(1001, 1001, "a:abc", message_id=int(message_id))
        [update] = await channel.get_updates(None, 0)
        assert update.callback_query is not None
        await channel.answer(update.callback_query.id, "Resumed.")
        assert fake.answers[-1]["text"] == "Resumed."


async def test_not_modified_counts_as_success() -> None:
    async with fake_channel() as (fake, channel):
        message_id = await channel.send("1001", MSG, silent=False)
        fake.fail("editMessageText", status=400, description="Bad Request: message is not modified")
        await channel.edit("1001", message_id, MSG)


@pytest.mark.parametrize(
    ("method", "status", "description", "retry_after", "error"),
    [
        ("sendMessage", 429, "Too Many Requests: retry after 3", 3, RateLimited),
        ("sendMessage", 403, "Forbidden: bot was blocked by the user", None, RecipientUnreachable),
        ("sendMessage", 400, "Bad Request: chat not found", None, RecipientUnreachable),
        ("sendMessage", 400, "Bad Request: can't parse entities", None, PermanentError),
        ("sendMessage", 502, "Bad Gateway", None, TransientError),
        ("sendMessage", 401, "Unauthorized", None, Unauthorized),
        ("editMessageText", 400, "Bad Request: message to edit not found", None, MessageGone),
        ("editMessageText", 400, "Bad Request: message can't be edited", None, MessageGone),
        (
            "getUpdates",
            409,
            "Conflict: terminated by other getUpdates request",
            None,
            PollingConflict,
        ),
    ],
)
async def test_errors_are_mapped(
    method: str, status: int, description: str, retry_after: int | None, error: type[Exception]
) -> None:
    async with fake_channel() as (fake, channel):
        message_id = await channel.send("1001", MSG, silent=False)
        fake.fail(method, status=status, description=description, retry_after=retry_after)
        with pytest.raises(error) as raised:
            if method == "sendMessage":
                await channel.send("1001", MSG, silent=False)
            elif method == "editMessageText":
                await channel.edit("1001", message_id, MSG)
            else:
                await channel.get_updates(None, 0)
        assert FAKE_TOKEN not in str(raised.value)
        if isinstance(raised.value, RateLimited):
            assert raised.value.retry_after == 3


async def test_get_updates_honours_the_offset() -> None:
    async with fake_channel() as (fake, channel):
        first = fake.push_text(1001, 1001, "/help")
        fake.push_text(1001, 1001, "/start ABC")
        updates = await channel.get_updates(None, 0)
        assert [u.update_id for u in updates] == [first, first + 1]
        assert await channel.get_updates(first + 2, 0) == []


async def test_html_in_titles_and_lines_is_escaped_so_the_fake_accepts_it() -> None:
    msg = Message(title="a<b>&c", lines=("<b>₹201</b> & more",))
    async with fake_channel() as (fake, channel):
        message_id = await channel.send("1001", msg, silent=False)
        text = fake.messages[("1001", int(message_id))]["text"]
        assert "a&lt;b&gt;&amp;c" in text and "&lt;b&gt;₹201&lt;/b&gt; &amp; more" in text


async def test_the_fake_rejects_unescaped_html() -> None:
    async with fake_channel() as (_, channel):
        with pytest.raises(BadRequest, match="(?i)can't parse entities"):
            await channel.bot.send_message(chat_id=1001, text="a<b>&c", parse_mode="HTML")
