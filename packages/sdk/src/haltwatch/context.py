"""The current span, carried in a contextvar so nesting works across threads and asyncio.

New threads start with an empty context: run work in them with
`contextvars.copy_context().run(...)` to keep it inside the current run.
"""

import secrets
from contextvars import ContextVar, Token
from dataclasses import dataclass


@dataclass(frozen=True)
class SpanContext:
    trace_id: str
    span_id: str


_current: ContextVar[SpanContext | None] = ContextVar("haltwatch_current_span", default=None)


def current() -> SpanContext | None:
    return _current.get()


def push(ctx: SpanContext) -> Token[SpanContext | None]:
    return _current.set(ctx)


def pop(token: Token[SpanContext | None]) -> None:
    _current.reset(token)


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)
