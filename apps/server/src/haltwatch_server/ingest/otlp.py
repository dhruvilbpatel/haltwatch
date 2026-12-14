"""Parsing OTLP trace exports (JSON or protobuf) into plain dataclasses.

Nothing here touches the database. A malformed span is counted, never raised: one bad span
must not fail a whole export. A body that isn't an OTLP export at all raises OtlpParseError.
"""

import base64
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import Span as PbSpan

STATUS_UNSET, STATUS_OK, STATUS_ERROR = 0, 1, 2
STATUS_NAMES = {"STATUS_CODE_UNSET": 0, "STATUS_CODE_OK": 1, "STATUS_CODE_ERROR": 2}
HEX = re.compile(r"^[0-9a-fA-F]+$")
# W3C span flags: bit 8 says the is-remote bit is known, bit 9 says the parent is remote.
REMOTE_PARENT_FLAGS = 0x300


class OtlpParseError(Exception):
    """The body is not an OTLP trace export."""


@dataclass(frozen=True)
class RawSpan:
    trace_id: str  # 32 lowercase hex characters
    span_id: str  # 16 lowercase hex characters
    parent_span_id: str | None
    name: str
    start_ns: int
    end_ns: int
    status_code: int
    status_message: str
    attributes: dict[str, Any] = field(default_factory=dict)
    scope_name: str = ""
    parent_is_remote: bool = False


@dataclass(frozen=True)
class ResourceSpans:
    attributes: dict[str, Any]
    spans: list[RawSpan]
    invalid_spans: int = 0

    @property
    def span_count(self) -> int:
        return len(self.spans) + self.invalid_spans


def _hex_id(value: Any, length: int) -> str | None:
    """A lower-cased hex ID of the given length, or None if malformed or all zeros."""
    if not isinstance(value, str) or len(value) != length or not HEX.fullmatch(value):
        return None
    value = value.lower()
    return None if value.strip("0") == "" else value


def _parent_id(value: Any) -> tuple[bool, str | None]:
    """(valid, parent ID). Missing, empty or all-zero parents mean a root span."""
    if value is None or value == "":
        return True, None
    if isinstance(value, str) and len(value) == 16 and HEX.fullmatch(value):
        value = value.lower()
        return True, (None if value.strip("0") == "" else value)
    return False, None


def _to_int(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("booleans are not integers")
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, (int, str)):
        return int(value)
    raise ValueError(f"not an integer: {value!r}")


def _status_code(value: Any) -> int:
    if isinstance(value, str):
        return STATUS_NAMES.get(value, STATUS_UNSET)
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1, 2):
        return value
    return STATUS_UNSET


def _remote_parent(flags: Any, parent_id: str | None) -> bool:
    """Whether the parent span lives in another service (both flag bits set)."""
    if parent_id is None or flags is None or isinstance(flags, bool):
        return False
    try:
        value = _to_int(flags)
    except (TypeError, ValueError):
        return False
    return value & REMOTE_PARENT_FLAGS == REMOTE_PARENT_FLAGS


# --- JSON -----------------------------------------------------------------------------


def _json_value(value: Any) -> Any:
    if not isinstance(value, dict):
        return None
    if "stringValue" in value:
        return str(value["stringValue"])
    if "boolValue" in value:
        return bool(value["boolValue"])
    if "intValue" in value:
        return _to_int(value["intValue"])
    if "doubleValue" in value:
        return float(value["doubleValue"])
    if "arrayValue" in value:
        items = (value["arrayValue"] or {}).get("values") or []
        return [_json_value(item) for item in items] if isinstance(items, list) else None
    if "kvlistValue" in value:
        return _json_attributes((value["kvlistValue"] or {}).get("values"))
    if "bytesValue" in value:
        return str(value["bytesValue"])
    return None


def _json_attributes(items: Any) -> dict[str, Any]:
    attributes: dict[str, Any] = {}
    if not isinstance(items, list):
        return attributes
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str):
            continue
        try:
            attributes[item["key"]] = _json_value(item.get("value"))
        except (TypeError, ValueError, AttributeError, OverflowError):
            attributes[item["key"]] = None
    return attributes


def _json_span(obj: Any, scope_name: str) -> RawSpan | None:
    if not isinstance(obj, dict):
        return None
    trace_id = _hex_id(obj.get("traceId"), 32)
    span_id = _hex_id(obj.get("spanId"), 16)
    parent_ok, parent_id = _parent_id(obj.get("parentSpanId"))
    if trace_id is None or span_id is None or not parent_ok:
        return None
    try:
        start = _to_int(obj.get("startTimeUnixNano"))
        end = _to_int(obj.get("endTimeUnixNano", start))
    except (TypeError, ValueError):
        return None
    status = obj.get("status")
    status = status if isinstance(status, dict) else {}
    return RawSpan(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_id,
        name=str(obj.get("name") or ""),
        start_ns=start,
        end_ns=max(start, end),
        status_code=_status_code(status.get("code", STATUS_UNSET)),
        status_message=str(status.get("message") or ""),
        attributes=_json_attributes(obj.get("attributes")),
        scope_name=scope_name,
        parent_is_remote=_remote_parent(obj.get("flags"), parent_id),
    )


def _json_list(value: Any, name: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise OtlpParseError(f"{name} must be a list")
    return value


def _json_resource(item: Any) -> ResourceSpans:
    if not isinstance(item, dict):
        raise OtlpParseError("Each resourceSpans entry must be an object")
    resource = item.get("resource")
    attributes = _json_attributes(resource.get("attributes")) if isinstance(resource, dict) else {}
    spans: list[RawSpan] = []
    invalid = 0
    for scope_spans in _json_list(item.get("scopeSpans"), "scopeSpans"):
        if not isinstance(scope_spans, dict):
            raise OtlpParseError("Each scopeSpans entry must be an object")
        scope = scope_spans.get("scope")
        scope_name = str(scope.get("name") or "") if isinstance(scope, dict) else ""
        for obj in _json_list(scope_spans.get("spans"), "spans"):
            span = _json_span(obj, scope_name)
            if span is None:
                invalid += 1
            else:
                spans.append(span)
    return ResourceSpans(attributes=attributes, spans=spans, invalid_spans=invalid)


def parse_json(body: bytes) -> list[ResourceSpans]:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise OtlpParseError("Body is not valid JSON") from exc
    if not isinstance(data, dict):
        raise OtlpParseError("Expected a JSON object with resourceSpans")
    try:
        return [
            _json_resource(item) for item in _json_list(data.get("resourceSpans"), "resourceSpans")
        ]
    except RecursionError as exc:
        raise OtlpParseError("Attributes are nested too deeply") from exc


# --- Protobuf -------------------------------------------------------------------------


def _pb_value(value: AnyValue) -> Any:
    kind = value.WhichOneof("value")
    if kind == "string_value":
        return value.string_value
    if kind == "bool_value":
        return value.bool_value
    if kind == "int_value":
        return value.int_value
    if kind == "double_value":
        return value.double_value
    if kind == "array_value":
        return [_pb_value(item) for item in value.array_value.values]
    if kind == "kvlist_value":
        return _pb_attributes(value.kvlist_value.values)
    if kind == "bytes_value":
        return base64.b64encode(value.bytes_value).decode("ascii")
    return None


def _pb_attributes(items: Iterable[KeyValue]) -> dict[str, Any]:
    return {item.key: _pb_value(item.value) for item in items}


def _pb_span(span: PbSpan, scope_name: str) -> RawSpan | None:
    trace_id = _hex_id(span.trace_id.hex(), 32)
    span_id = _hex_id(span.span_id.hex(), 16)
    parent_ok, parent_id = _parent_id(span.parent_span_id.hex())
    if trace_id is None or span_id is None or not parent_ok:
        return None
    start = span.start_time_unix_nano
    end = span.end_time_unix_nano or start
    return RawSpan(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_id,
        name=span.name,
        start_ns=start,
        end_ns=max(start, end),
        status_code=_status_code(int(span.status.code)),
        status_message=span.status.message,
        attributes=_pb_attributes(span.attributes),
        scope_name=scope_name,
        parent_is_remote=_remote_parent(span.flags, parent_id),
    )


def parse_protobuf(body: bytes) -> list[ResourceSpans]:
    request = ExportTraceServiceRequest()
    try:
        request.ParseFromString(body)
    except (DecodeError, RecursionError) as exc:
        raise OtlpParseError("Body is not a valid OTLP protobuf export") from exc
    result: list[ResourceSpans] = []
    for resource_spans in request.resource_spans:
        spans: list[RawSpan] = []
        invalid = 0
        for scope_spans in resource_spans.scope_spans:
            for pb_span in scope_spans.spans:
                span = _pb_span(pb_span, scope_spans.scope.name)
                if span is None:
                    invalid += 1
                else:
                    spans.append(span)
        result.append(
            ResourceSpans(
                attributes=_pb_attributes(resource_spans.resource.attributes),
                spans=spans,
                invalid_spans=invalid,
            )
        )
    return result
