import pytest

from haltwatch_server.notify.channel import Action, Link, Message
from haltwatch_server.telegram.format import MAX_CALLBACK_BYTES, is_public_https, keyboard, to_html
from haltwatch_server.telegram.redact import redact, safe_error

TOKEN = "123456:TEST-token-for-fake-bot-api-000000"


def test_html_escapes_every_piece() -> None:
    msg = Message(
        title="Budget exceeded",
        lines=("a<b>&c · Production", "spent <b>₹201</b>"),
        severity="critical",
        path="/w/1/incidents/2",
    )
    html = to_html(msg)
    assert html.splitlines()[0] == "<b>Critical · Budget exceeded</b>"
    assert "a&lt;b&gt;&amp;c · Production" in html
    assert "spent &lt;b&gt;₹201&lt;/b&gt;" in html
    assert html.splitlines()[-1] == "Open Haltwatch → /w/1/incidents/2"


def test_title_without_severity() -> None:
    assert to_html(Message(title="Test <message>")).splitlines()[0] == "<b>Test &lt;message&gt;</b>"


def test_an_empty_title_is_plain_text() -> None:
    assert to_html(Message(title="", lines=("Linked to a@example.com.", "Bye"))) == (
        "Linked to a@example.com.\nBye"
    )


@pytest.mark.parametrize(
    ("url", "public"),
    [
        ("https://haltwatch.example/w/1", True),
        ("http://haltwatch.example/w/1", False),
        ("https://localhost:8080/w/1", False),
        ("https://127.0.0.1/w/1", False),
        ("https://[::1]/w/1", False),
        ("not a url", False),
        ("https://10.1.2.3/w/1", False),
        ("https://192.168.1.20:8443/w/1", False),
        ("https://172.16.0.1/w/1", False),
        ("https://169.254.10.1/w/1", False),
        ("https://0.0.0.0/w/1", False),
        ("https://[fd00::1]/w/1", False),
        ("https://[fe80::1]/w/1", False),
        ("https://app.localhost/w/1", False),
        ("https://haltwatch.local/w/1", False),
        ("https://haltwatch.lan/w/1", False),
        ("https://haltwatch.corp.internal/w/1", False),
        ("https://haltwatch.home.arpa/w/1", False),
        ("https://haltwatch/w/1", False),
        ("https://haltwatch.example.com:8443/w/1", True),
        ("https://203.0.113.9.nip.io/w/1", True),
        ("https://8.8.8.8/w/1", True),
    ],
)
def test_public_https(url: str, public: bool) -> None:
    assert is_public_https(url) is public


def test_keyboard_rows_and_link_button() -> None:
    msg = Message(
        title="x",
        link=Link("Open in Haltwatch", "https://haltwatch.example/w/1/incidents/2"),
        actions=(
            (Action("resume", "Resume", "a:" + "r" * 22), Action("kill", "Kill", "a:" + "k" * 22)),
        ),
    )
    markup = keyboard(msg)
    assert markup is not None
    rows = markup.inline_keyboard
    assert [b.text for b in rows[0]] == ["Resume", "Kill"]
    assert rows[0][0].callback_data == "a:" + "r" * 22
    assert rows[-1][0].url == "https://haltwatch.example/w/1/incidents/2"
    for row in rows:
        for button in row:
            if button.callback_data is not None:
                assert len(str(button.callback_data).encode()) <= MAX_CALLBACK_BYTES


def test_a_localhost_link_becomes_text() -> None:
    msg = Message(title="x", link=Link("Open in Haltwatch", "http://localhost:8080/w/1"))
    assert keyboard(msg) is None
    assert "Open in Haltwatch: http://localhost:8080/w/1" in to_html(msg)


def test_no_buttons_no_keyboard() -> None:
    assert keyboard(Message(title="x")) is None


def test_redact_removes_tokens() -> None:
    text = f"POST https://api.telegram.org/bot{TOKEN}/sendMessage failed"
    assert TOKEN not in redact(text, TOKEN)
    assert "<token>" in redact(text, TOKEN)
    # Even when the token isn't passed, anything shaped like a bot token goes.
    assert TOKEN not in redact(text)
    assert redact("nothing secret here") == "nothing secret here"


def test_safe_error_names_the_type_and_cuts_long_text() -> None:
    error = RuntimeError(f"boom {TOKEN} " + "x" * 1000)
    text = safe_error(error, TOKEN)
    assert text.startswith("RuntimeError: boom <token>")
    assert len(text) <= 500


def test_block_renders_in_a_pre_element() -> None:
    from haltwatch_server.notify.channel import Message
    from haltwatch_server.telegram.format import to_html

    assert "<pre>a&lt;b</pre>" in to_html(Message(title="t", block=("a<b",)))
