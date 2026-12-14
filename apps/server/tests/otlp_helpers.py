"""Building OTLP/JSON exports for tests."""

import json
import secrets
import time
from typing import Any


def NOW_NS() -> int:  # noqa: N802 - reads like a constant at call sites
    return time.time_ns()


def attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        encoded: dict[str, Any] = {"boolValue": value}
    elif isinstance(value, int):
        encoded = {"intValue": str(value)}
    elif isinstance(value, float):
        encoded = {"doubleValue": value}
    else:
        encoded = {"stringValue": str(value)}
    return {"key": key, "value": encoded}


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def span(
    trace_id: str,
    *,
    span_id: str | None = None,
    parent: str | None = None,
    name: str = "span",
    start_ns: int | None = None,
    duration_ms: int = 100,
    attributes: dict[str, Any] | None = None,
    status: int = 0,
    message: str = "",
) -> dict[str, Any]:
    start = start_ns if start_ns is not None else NOW_NS() - 60 * 10**9
    out: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id or new_span_id(),
        "name": name,
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(start + duration_ms * 10**6),
        "attributes": [attr(k, v) for k, v in (attributes or {}).items()],
        "status": {"code": status, "message": message},
    }
    if parent is not None:
        out["parentSpanId"] = parent
    return out


def model_span(
    trace_id: str,
    *,
    parent: str | None,
    model: str = "gpt-4o",
    tokens_in: int = 1000,
    tokens_out: int = 100,
    extra: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    attributes = {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "openai",
        "gen_ai.request.model": model,
        "gen_ai.usage.input_tokens": tokens_in,
        "gen_ai.usage.output_tokens": tokens_out,
    } | (extra or {})
    return span(trace_id, parent=parent, name=f"chat {model}", attributes=attributes, **kwargs)


def tool_span(
    trace_id: str,
    *,
    parent: str | None,
    tool: str = "search",
    arguments: str = '{"q": 1}',
    **kwargs: Any,
) -> dict[str, Any]:
    attributes = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": tool,
        "gen_ai.tool.call.arguments": arguments,
    }
    return span(
        trace_id, parent=parent, name=f"execute_tool {tool}", attributes=attributes, **kwargs
    )


def export(*spans: dict[str, Any], resource: dict[str, Any] | None = None) -> dict[str, Any]:
    resource = {"service.name": "otel-agent"} if resource is None else resource
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [attr(k, v) for k, v in resource.items()]},
                "scopeSpans": [{"scope": {"name": "test"}, "spans": list(spans)}],
            }
        ]
    }


def body(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode()
