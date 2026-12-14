"""The channel-neutral message model and the interface every channel implements.

Nothing in notify/ imports a channel package; a channel adapter (telegram/, later slack/)
turns these messages into its own format and its own events into the inbound types here.
"""

from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal, Protocol

ActionKind = Literal[
    "resume",
    "resume_confirm",
    "pause",
    "kill",
    "kill_confirm",
    "cancel",
    "acknowledge",
    "unlink",
    "approve",
    "deny",
]
Severity = Literal["info", "warning", "critical"]
Style = Literal["default", "primary", "danger"]

ACTION_PREFIX = "a:"  # callback data of an incident action: a:<token>
UNLINK_PREFIX = "u:"  # callback data of the unlink confirmation: u:<channel id>


@dataclass(frozen=True)
class Action:
    kind: ActionKind
    label: str
    data: str  # opaque callback data; the adapter puts it in the button as is
    style: Style = "default"


@dataclass(frozen=True)
class Link:
    label: str
    url: str


@dataclass(frozen=True)
class Message:
    title: str  # plain text; adapters escape
    lines: tuple[str, ...] = ()
    block: tuple[str, ...] = ()  # preformatted lines (an approval's arguments), after `lines`
    after: tuple[str, ...] = ()  # plain lines after the block
    severity: Severity | None = None
    link: Link | None = None
    path: str | None = None  # shown as text when there is no usable link
    actions: tuple[tuple[Action, ...], ...] = field(default=())  # rows of buttons

    def to_json(self) -> dict[str, Any]:
        """For `notifications.body`. Stored messages never carry buttons."""
        return {
            "title": self.title,
            "lines": list(self.lines),
            "block": list(self.block),
            "after": list(self.after),
            "severity": self.severity,
            "link": {"label": self.link.label, "url": self.link.url} if self.link else None,
            "path": self.path,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Message":
        link = data.get("link")
        severity = data.get("severity")
        return cls(
            title=str(data.get("title", "")),
            lines=tuple(str(line) for line in data.get("lines") or ()),
            block=tuple(str(x) for x in data.get("block") or ()),
            after=tuple(str(x) for x in data.get("after") or ()),
            severity=severity if severity in ("info", "warning", "critical") else None,
            link=Link(str(link["label"]), str(link["url"])) if isinstance(link, dict) else None,
            path=data.get("path") if isinstance(data.get("path"), str) else None,
        )


@dataclass(frozen=True)
class ChatSender:
    """Who sent an inbound message or tap, as the channel identifies them."""

    type: str
    address: str  # Telegram: the chat ID
    external_user_id: str  # Telegram: the user ID
    label: str | None
    private: bool


class Channel(Protocol):
    type: ClassVar[str]

    async def send(self, address: str, msg: Message, *, silent: bool) -> str:
        """Send a new message; returns the channel's message ID."""
        ...

    async def reply(self, address: str, parent_id: str, msg: Message, *, silent: bool) -> str: ...

    async def edit(self, address: str, message_id: str, msg: Message) -> None: ...

    async def answer(self, tap_ref: str, text: str) -> None:
        """The short notice shown to the person who tapped a button."""
        ...


class ChannelError(Exception):
    """A channel call failed. The message is already free of secrets."""


class RateLimited(ChannelError):
    def __init__(self, retry_after: float) -> None:
        super().__init__(f"Rate limited; retry after {retry_after:g} s")
        self.retry_after = retry_after


class RecipientUnreachable(ChannelError):
    """The user blocked the bot, never started it, or the chat no longer exists."""


class MessageGone(ChannelError):
    """The message to edit no longer exists or can't be edited."""


class TransientError(ChannelError):
    """Timeouts, network errors, 5xx: worth retrying."""


class PermanentError(ChannelError):
    """The request itself is wrong (a 400): retrying won't help."""


class Unauthorized(ChannelError):
    """The bot token was rejected."""


class PollingConflict(ChannelError):
    """Another process is polling this bot."""
