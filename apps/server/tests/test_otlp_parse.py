import json
from pathlib import Path

import pytest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.trace.v1.trace_pb2 import Status

from haltwatch_server.ingest.otlp import (
    REMOTE_PARENT_FLAGS,
    STATUS_ERROR,
    STATUS_OK,
    STATUS_UNSET,
    OtlpParseError,
    parse_json,
    parse_protobuf,
)

FIXTURES = Path(__file__).parent / "fixtures" / "otlp"


def load(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_current_genai_fixture() -> None:
    [resource] = parse_json(load("genai_current.json"))
    assert resource.attributes["gen_ai.agent.name"] == "support-bot"
    assert resource.invalid_spans == 0
    root, chat, tool = resource.spans
    assert root.trace_id == "5b8efff798038103d269b633813fc60c"  # lower-cased
    assert root.span_id == "eee19b7ec3c1b174"
    assert root.parent_span_id is None
    assert root.status_code == STATUS_OK
    assert chat.parent_span_id == "eee19b7ec3c1b174"
    assert chat.attributes["gen_ai.usage.input_tokens"] == 1200
    assert chat.attributes["gen_ai.usage.output_tokens"] == 300  # a JSON number works too
    assert chat.status_code == STATUS_UNSET
    assert chat.scope_name == "opentelemetry.instrumentation.openai_v2"
    assert tool.status_code == STATUS_ERROR
    assert tool.status_message == "search backend timed out"
    assert chat.end_ns - chat.start_ns == 2_000_000_000


def test_legacy_fixture_with_nested_values_and_named_status() -> None:
    [resource] = parse_json(load("genai_legacy.json"))
    [span] = resource.spans
    assert span.start_ns == 1760000100000000000
    assert span.status_code == STATUS_OK
    assert span.attributes["model_request_parameters"] == {"temperature": 0.2, "stop": ["END"]}


def test_openinference_fixture() -> None:
    [resource] = parse_json(load("openinference.json"))
    assert [s.name for s in resource.spans] == ["AgentExecutor", "ChatOpenAI", "lookup"]
    assert resource.spans[1].attributes["llm.token_count.prompt"] == 80


def test_malformed_spans_are_counted_not_raised() -> None:
    [resource] = parse_json(load("n8n.json"))
    assert len(resource.spans) == 1
    assert resource.invalid_spans == 1
    assert resource.span_count == 2
    assert resource.spans[0].attributes["n8n.execution.id"] == 9001


def span_json(**overrides: object) -> dict[str, object]:
    span: dict[str, object] = {
        "traceId": "1" * 32,
        "spanId": "2" * 16,
        "name": "s",
        "startTimeUnixNano": "100",
        "endTimeUnixNano": "200",
    }
    span.update(overrides)
    return span


def body_with(*spans: dict[str, object]) -> bytes:
    return json.dumps(
        {"resourceSpans": [{"resource": {}, "scopeSpans": [{"spans": list(spans)}]}]}
    ).encode()


@pytest.mark.parametrize(
    "overrides",
    [
        {"traceId": "0" * 32},  # all-zero trace id
        {"spanId": "xyz"},
        {"parentSpanId": "not-hex-at-all!!"},
        {"startTimeUnixNano": "soon"},
        {"startTimeUnixNano": None},
        {"traceId": 12345},
        {"traceId": "1" * 31 + "\n"},  # `$` would accept a trailing newline
        {"spanId": "1" * 15 + "\n"},
        {"parentSpanId": "1" * 15 + "\n"},
    ],
)
def test_bad_ids_and_times_make_a_span_invalid(overrides: dict[str, object]) -> None:
    [resource] = parse_json(body_with(span_json(**overrides)))
    assert resource.spans == [] and resource.invalid_spans == 1


def test_zero_or_empty_parent_means_root() -> None:
    [resource] = parse_json(
        body_with(span_json(parentSpanId=""), span_json(spanId="3" * 16, parentSpanId="0" * 16))
    )
    assert [s.parent_span_id for s in resource.spans] == [None, None]


def test_end_before_start_is_clamped() -> None:
    [resource] = parse_json(body_with(span_json(startTimeUnixNano="500", endTimeUnixNano="100")))
    assert resource.spans[0].end_ns == 500


def test_bad_attribute_value_becomes_none() -> None:
    attrs = [
        {"key": "n", "value": {"intValue": "12x"}},
        {"key": "ok", "value": {"boolValue": True}},
    ]
    [resource] = parse_json(body_with(span_json(attributes=attrs)))
    assert resource.spans[0].attributes == {"n": None, "ok": True}


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"resourceSpans": {}}',
        b'{"resourceSpans": [1]}',
        b'{"resourceSpans": [{"scopeSpans": "x"}]}',
        # A short id: pytest puts the test id in an environment variable, and Windows caps
        # those at 32,767 characters.
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="nested-100k-deep"),
    ],
)
def test_bodies_that_are_not_otlp_raise(body: bytes) -> None:
    with pytest.raises(OtlpParseError):
        parse_json(body)


def test_empty_export_is_fine() -> None:
    assert parse_json(b"{}") == []


def test_protobuf_matches_json() -> None:
    request = ExportTraceServiceRequest()
    resource_spans = request.resource_spans.add()
    resource_spans.resource.attributes.append(
        KeyValue(key="service.name", value=AnyValue(string_value="pb-agent"))
    )
    scope_spans = resource_spans.scope_spans.add()
    scope_spans.scope.name = "pb"
    span = scope_spans.spans.add()
    span.trace_id = bytes.fromhex("1" * 32)
    span.span_id = bytes.fromhex("2" * 16)
    span.parent_span_id = bytes.fromhex("3" * 16)
    span.name = "chat"
    span.start_time_unix_nano = 100
    span.end_time_unix_nano = 200
    span.status.code = Status.STATUS_CODE_ERROR
    span.status.message = "bad"
    span.attributes.append(KeyValue(key="gen_ai.usage.input_tokens", value=AnyValue(int_value=5)))
    span.attributes.append(KeyValue(key="flag", value=AnyValue(bool_value=True)))
    broken = scope_spans.spans.add()
    broken.trace_id = b"\x01\x02"
    broken.span_id = bytes.fromhex("4" * 16)

    [parsed] = parse_protobuf(request.SerializeToString())
    assert parsed.attributes == {"service.name": "pb-agent"}
    assert parsed.invalid_spans == 1
    [raw] = parsed.spans
    assert (raw.trace_id, raw.span_id, raw.parent_span_id) == ("1" * 32, "2" * 16, "3" * 16)
    assert (raw.start_ns, raw.end_ns, raw.status_code) == (100, 200, STATUS_ERROR)
    assert raw.status_message == "bad" and raw.scope_name == "pb"
    assert raw.attributes == {"gen_ai.usage.input_tokens": 5, "flag": True}


def test_garbage_protobuf_raises() -> None:
    with pytest.raises(OtlpParseError):
        parse_protobuf(b"\xff\xff\xff\xff")


def test_huge_double_value_becomes_none() -> None:
    attrs = [{"key": "d", "value": {"doubleValue": 10**400}}]
    [resource] = parse_json(body_with(span_json(attributes=attrs)))
    assert resource.spans[0].attributes == {"d": None}


def _json_export(flags: object, parent: str | None = "1111111111111111") -> bytes:
    span: dict[str, object] = {
        "traceId": "a" * 32,
        "spanId": "b" * 16,
        "name": "entry",
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000001000000000",
    }
    if parent is not None:
        span["parentSpanId"] = parent
    if flags is not None:
        span["flags"] = flags
    return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}).encode()


@pytest.mark.parametrize(
    ("flags", "remote"),
    [
        (0x300, True),  # has-is-remote and is-remote
        ("768", True),  # a numeric string works too
        (0x100, False),  # known to be local
        (0x200, False),  # is-remote without has-is-remote is meaningless
        (0x301, True),  # the sampled bit doesn't matter
        (None, False),
        ("junk", False),
        (True, False),
    ],
)
def test_json_flags_mark_a_remote_parent(flags: object, remote: bool) -> None:
    [resource] = parse_json(_json_export(flags))
    [span] = resource.spans
    assert span.parent_is_remote is remote


def test_a_root_span_is_never_remote() -> None:
    [resource] = parse_json(_json_export(0x300, parent=None))
    assert resource.spans[0].parent_is_remote is False


def test_protobuf_flags_mark_a_remote_parent() -> None:
    request = ExportTraceServiceRequest()
    pb_span = request.resource_spans.add().scope_spans.add().spans.add()
    pb_span.trace_id = bytes.fromhex("a" * 32)
    pb_span.span_id = bytes.fromhex("b" * 16)
    pb_span.parent_span_id = bytes.fromhex("1" * 16)
    pb_span.start_time_unix_nano = 1_700_000_000_000_000_000
    pb_span.end_time_unix_nano = 1_700_000_001_000_000_000
    pb_span.flags = REMOTE_PARENT_FLAGS
    [resource] = parse_protobuf(request.SerializeToString())
    assert resource.spans[0].parent_is_remote is True
    pb_span.flags = 0
    [resource] = parse_protobuf(request.SerializeToString())
    assert resource.spans[0].parent_is_remote is False
