"""Reading token usage from model responses, without importing any provider SDK."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None = None


def _get(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _first(*values: Any) -> int | None:
    for value in values:
        counted = _count(value)
        if counted is not None:
            return counted
    return None


def extract_usage(response: object) -> Usage | None:
    """Usage from OpenAI (Chat and Responses), Anthropic and LiteLLM responses, as objects
    or dicts. Input tokens always include cached ones."""
    usage = _get(response, "usage")
    if usage is None:
        return None
    output = _first(_get(usage, "completion_tokens"), _get(usage, "output_tokens"))
    cache_read = _count(_get(usage, "cache_read_input_tokens"))
    cache_write = _count(_get(usage, "cache_creation_input_tokens"))
    if (cache_read is not None or cache_write is not None) and _count(
        _get(usage, "prompt_tokens")
    ) is None:
        # Anthropic counts cache reads and writes separately from input_tokens.
        base = _count(_get(usage, "input_tokens"))
        if base is None and output is None:
            return None
        total = (base or 0) + (cache_read or 0) + (cache_write or 0)
        return Usage(total, output, cache_read)
    inputs = _first(_get(usage, "prompt_tokens"), _get(usage, "input_tokens"))
    if inputs is None and output is None:
        return None
    cached = _first(
        cache_read,
        _get(_get(usage, "prompt_tokens_details"), "cached_tokens"),
        _get(_get(usage, "input_tokens_details"), "cached_tokens"),
    )
    return Usage(inputs, output, cached)
