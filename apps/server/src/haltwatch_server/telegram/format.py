"""Message → Telegram HTML and inline keyboards."""

import html
import ipaddress
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from haltwatch_server.notify.channel import Message

MAX_CALLBACK_BYTES = 64  # Telegram's limit on callback data
SEVERITY_WORD = {"info": "Info", "warning": "Warning", "critical": "Critical"}
_LOCAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa")


def is_public_https(url: str) -> bool:
    """Telegram rejects URL buttons it can't open: only https to a host the internet can
    reach. Private, link-local, loopback and unspecified addresses, local-only names and
    names without a dot (a self-hosted HALTWATCH_PUBLIC_URL) become a text line instead."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    if parts.scheme != "https" or not host:
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # A name, not an address.
        return "." in host and not f".{host}".endswith(_LOCAL_SUFFIXES)
    return not (
        address.is_private
        or address.is_link_local
        or address.is_loopback
        or address.is_unspecified
        or address.is_reserved
        or address.is_multicast
    )


def to_html(msg: Message) -> str:
    """A bold title line (with the severity word when there is one), then one line per fact.
    A message with an empty title is plain text: the bot's chat replies use that."""
    title = msg.title
    if msg.severity is not None:
        title = f"{SEVERITY_WORD[msg.severity]} · {title}"
    lines = [f"<b>{html.escape(title)}</b>"] if title else []
    lines += [html.escape(line) for line in msg.lines]
    if msg.block:
        lines.append("<pre>" + "\n".join(html.escape(line) for line in msg.block) + "</pre>")
    lines += [html.escape(line) for line in msg.after]
    if msg.link is not None and not is_public_https(msg.link.url):
        lines.append(html.escape(f"{msg.link.label}: {msg.link.url}"))
    elif msg.link is None and msg.path is not None:
        lines.append(html.escape(f"Open Haltwatch → {msg.path}"))
    return "\n".join(lines)


def keyboard(msg: Message) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    for row in msg.actions:
        buttons = []
        for action in row:
            if len(action.data.encode()) > MAX_CALLBACK_BYTES:
                raise ValueError(f"Callback data for {action.kind} is too long")
            buttons.append(InlineKeyboardButton(action.label, callback_data=action.data))
        if buttons:
            rows.append(buttons)
    if msg.link is not None and is_public_https(msg.link.url):
        rows.append([InlineKeyboardButton(msg.link.label, url=msg.link.url)])
    return InlineKeyboardMarkup(rows) if rows else None
