"""Encoding spans as OTLP/JSON, so the SDK needs no OpenTelemetry packages."""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

AttributeValue = str | int | float | bool
STATUS_UNSET, STATUS_OK, STATUS_ERROR = 0, 1, 2
SPAN_KIND_INTERNAL = 1


@dataclass(frozen=True)
class SpanRecord:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    start_ns: int
    end_ns: int
    attributes: dict[str, AttributeValue] = field(default_factory=dict)
    status_code: int = STATUS_UNSET
    status_message: str = ""


def _any_value(value: AttributeValue) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value} if math.isfinite(value) else {"stringValue": str(value)}
    return {"stringValue": str(value)}


def _attributes(values: Mapping[str, AttributeValue]) -> list[dict[str, Any]]:
    return [{"key": key, "value": _any_value(value)} for key, value in values.items()]


def _span(record: SpanRecord) -> dict[str, Any]:
    status: dict[str, Any] = {"code": record.status_code}
    if record.status_message:
        status["message"] = record.status_message
    out: dict[str, Any] = {
        "traceId": record.trace_id,
        "spanId": record.span_id,
        "name": record.name,
        "kind": SPAN_KIND_INTERNAL,
        "startTimeUnixNano": str(record.start_ns),
        "endTimeUnixNano": str(record.end_ns),
        "attributes": _attributes(record.attributes),
        "status": status,
    }
    if record.parent_span_id:
        out["parentSpanId"] = record.parent_span_id
    return out


def encode_export(
    records: Sequence[SpanRecord],
    resource: Mapping[str, AttributeValue],
    *,
    scope_version: str,
) -> dict[str, Any]:
    """An OTLP ExportTraceServiceRequest as JSON-ready data."""
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attributes(resource)},
                "scopeSpans": [
                    {
                        "scope": {"name": "haltwatch", "version": scope_version},
                        "spans": [_span(record) for record in records],
                    }
                ],
            }
        ]
    }
