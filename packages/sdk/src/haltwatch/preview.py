"""The redacted argument preview an approver sees.

Secret-looking keys are masked at any depth; strings, lists, nesting and the whole preview
are capped. Building it never raises into the agent."""

import dataclasses
import datetime
import decimal
import enum
import json
import logging
import pathlib
import re
import uuid
from collections.abc import Callable
from itertools import islice
from types import ModuleType
from typing import Any, Literal

log = logging.getLogger("haltwatch")

MASK = "••••••"
MAX_PREVIEW_BYTES = 1000
MAX_TEXT = 200
MAX_KEYS = 200  # an entry costs at least ~6 bytes, so more than ~170 can never fit in 1 KB
_SUMMARY_WRAPPER = len('{"summary": ""}')
_SURROGATES = re.compile("[\ud800-\udfff]")
MAX_DEPTH = 3
MAX_KEY_SCAN = 1000
MAX_ITEMS = 20
SECRET_KEY = re.compile(
    r"(?i)(pass(wd|word)?|secret|token|api[_-]?key|apikey|auth(orization)?|cookie|session|"
    r"private[_-]?key|credential)"
)
TOO_LARGE = {"…": "arguments too large to preview"}
UNAVAILABLE = {"…": "preview unavailable"}
Summary = Callable[..., Any] | Literal[False] | None
_warned: set[str] = set()
# Stdlib value types shown as their text, like a string.
TEXT_TYPES = (
    datetime.date,
    datetime.time,
    datetime.timedelta,
    decimal.Decimal,
    uuid.UUID,
    pathlib.PurePath,
)


def _clean(text: str) -> str:
    """Replace lone surrogates, which can't be encoded as UTF-8."""
    return _SURROGATES.sub("\ufffd", text)


def _cut(text: str, limit: int = MAX_TEXT) -> str:
    return _clean(text if len(text) <= limit else text[: limit - 1] + "…")


def _cut_bytes(text: str, budget: int) -> str:
    """Cut `text` on a character boundary so its JSON-escaped UTF-8 form fits `budget` bytes,
    ending in "…" when cut."""

    def cost(ch: str) -> int:
        return len(json.dumps(ch, ensure_ascii=False)[1:-1].encode())

    text = _clean(text[: budget + 1])  # every character costs at least one byte
    total = sum(cost(ch) for ch in text)
    if total <= budget:
        return text
    keep, used, marker = 0, 0, cost("…")
    for ch in text:
        used += cost(ch)
        if used + marker > budget:
            break
        keep += 1
    return text[:keep] + "…"


def _name(value: Any) -> str:
    return f"<{type(value).__name__}>"


def _object(value: Any, depth: int) -> Any:
    """Any other object: a few stdlib value types as their text; a dataclass, a pydantic-like
    model or an object with a plain __dict__ walked as a dict (so keys are masked and the caps
    apply); anything else only its type name. Never its repr, which may print a secret."""
    try:
        if isinstance(value, enum.Enum):
            return _cut(f"{type(value).__name__}.{value.name}")
        if isinstance(value, TEXT_TYPES):
            return _cut(str(value))
        if isinstance(value, (type, ModuleType)) or callable(value):
            return _name(value)
        kind = type(value)
        if kind.__name__.startswith("Secret") and callable(getattr(kind, "get_secret_value", None)):
            return MASK  # pydantic's SecretStr and SecretBytes, without importing pydantic
        if depth >= MAX_DEPTH:  # walked as a dict it would show "…": don't read its fields
            return "…"
        if dataclasses.is_dataclass(value):
            fields = islice(dataclasses.fields(value), MAX_KEYS)
            return _value({f.name: getattr(value, f.name, None) for f in fields}, depth)
        dump = getattr(type(value), "model_dump", None)
        if callable(dump):
            data = value.model_dump()
            return _value(data, depth) if isinstance(data, dict) else _name(value)
        attrs = getattr(value, "__dict__", None)
        if isinstance(attrs, dict):
            return _value(attrs, depth)
    except Exception:
        pass
    return _name(value)


def _is_named_tuple(value: Any) -> bool:
    return (
        isinstance(value, tuple)
        and hasattr(value, "_fields")
        and callable(getattr(value, "_asdict", None))
    )


def _named_tuple(value: Any, depth: int) -> Any:
    """A named tuple (such as SQLAlchemy's engine.URL) walked as a dict, so its field names
    show and secret ones are masked."""
    if depth >= MAX_DEPTH:
        return "…"
    try:
        data = value._asdict()
        if isinstance(data, dict):
            return _value(data, depth)
    except Exception:
        pass
    return _name(value)


def _nested(value: Any) -> bool:
    """A list inside a list is a level of its own; a named tuple is a dict, which isn't."""
    return isinstance(value, (list, tuple, set, frozenset)) and not _is_named_tuple(value)


def _value(value: Any, depth: int) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _cut(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        if depth >= MAX_DEPTH:
            return "…"
        out_dict = {}
        for k, v in islice(value.items(), MAX_ITEMS if depth else MAX_KEYS):
            full = str(k)
            key = full[:MAX_KEY_SCAN]  # keys can be huge; bound the work they cause
            # A key too long to scan is masked: it may hide a secret word past the window.
            secret = len(full) > MAX_KEY_SCAN or SECRET_KEY.search(key)
            out_dict[_cut(key)] = MASK if secret else _value(v, depth + 1)
        if depth and len(value) > MAX_ITEMS:
            out_dict["…"] = f"{len(value) - MAX_ITEMS} more"
        return out_dict
    if _is_named_tuple(value):
        return _named_tuple(value, depth)
    if isinstance(value, (list, tuple, set, frozenset)):
        if depth >= MAX_DEPTH:
            return "…"
        items = list(islice(value, MAX_ITEMS + 1))
        total = len(value)
        # A list is not a level of its own (so a dict inside it keeps its place), but lists
        # inside lists do count, which keeps the recursion bounded.
        out = [_value(v, depth + 1 if _nested(v) else depth) for v in items[:MAX_ITEMS]]
        if total > MAX_ITEMS:
            out.append(f"… {total - MAX_ITEMS} more")
        return out
    return _object(value, depth)


def _size(preview: dict[str, Any]) -> int:
    return len(json.dumps(preview, ensure_ascii=False).encode())


def _shrink(preview: dict[str, Any]) -> dict[str, Any]:
    """Cut values, last key first, until the preview fits."""
    keys = list(preview)
    for limit in (80, 20, 0):
        for key in reversed(keys):
            if _size(preview) <= MAX_PREVIEW_BYTES:
                return preview
            value = preview[key]
            if value == MASK:
                continue
            text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
            preview[key] = _cut(text, limit) if limit else "…"
    return preview if _size(preview) <= MAX_PREVIEW_BYTES else dict(TOO_LARGE)


def build_preview(arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        if len(arguments) > MAX_KEYS:  # can't fit; don't spend time on it
            return dict(TOO_LARGE)
        preview = _value(arguments, 0)
        if not isinstance(preview, dict):
            return dict(UNAVAILABLE)
        return _shrink(preview) if _size(preview) > MAX_PREVIEW_BYTES else preview
    except Exception:
        log.debug("Haltwatch couldn't build an argument preview", exc_info=True)
        return dict(UNAVAILABLE)


def summary_preview(summary: Summary, arguments: dict[str, Any], tool_name: str) -> dict[str, Any]:
    if summary is False:
        return {}
    if summary is not None:
        try:
            text = summary(**arguments)
            if isinstance(text, str):
                return {"summary": _cut_bytes(text, MAX_PREVIEW_BYTES - _SUMMARY_WRAPPER)}
        except Exception:
            pass
        if tool_name not in _warned:
            _warned.add(tool_name)
            log.warning(
                "The summary for tool %r failed or didn't return text; using the default preview",
                tool_name,
            )
    return build_preview(arguments)
