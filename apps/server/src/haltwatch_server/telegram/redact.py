"""Keep the bot token out of logs and stored errors.

The Bot API puts the token in the URL path, so httpx and python-telegram-bot errors can
contain it."""

import re

_TOKEN_SHAPE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")


def redact(text: str, token: str | None = None) -> str:
    if token:
        text = text.replace(token, "<token>")
    return _TOKEN_SHAPE.sub("<token>", text)


def safe_error(exc: BaseException, token: str | None = None, limit: int = 500) -> str:
    return redact(f"{type(exc).__name__}: {exc}", token)[:limit]
