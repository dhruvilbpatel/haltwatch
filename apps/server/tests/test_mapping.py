import json
import math
from datetime import UTC, datetime
from typing import Any

import pytest

from haltwatch_server.ingest.mapping import (
    MAX_ATTRIBUTES_BYTES,
    MAX_INT32,
    fingerprint_value,
    is_content_key,
    map_span,
)
from haltwatch_server.ingest.otlp import STATUS_ERROR, STATUS_OK, RawSpan

START_NS = 1_760_000_000_000_000_000


def raw(attributes: dict[str, Any] | None = None, **overrides: Any) -> RawSpan:
    values: dict[str, Any] = {
        "trace_id": "1" * 32,
        "span_id": "2" * 16,
        "parent_span_id": "3" * 16,
        "name": "span",
        "start_ns": START_NS,
        "end_ns": START_NS + 1_500_000_000,
        "status_code": 0,
        "status_message": "",
        "attributes": attributes or {},
    }
    values.update(overrides)
    return RawSpan(**values)


@pytest.mark.parametrize(
    ("attributes", "kind"),
    [
        ({"gen_ai.operation.name": "chat"}, "model"),
        ({"gen_ai.operation.name": "text_completion"}, "model"),
        ({"gen_ai.operation.name": "generate_content"}, "model"),
        ({"gen_ai.operation.name": "embeddings"}, "model"),
        ({"gen_ai.operation.name": "execute_tool"}, "tool"),
        ({"gen_ai.operation.name": "invoke_agent"}, "agent"),
        ({"gen_ai.operation.name": "create_agent"}, "agent"),
        ({"openinference.span.kind": "LLM"}, "model"),
        ({"openinference.span.kind": "embedding"}, "model"),
        ({"openinference.span.kind": "TOOL"}, "tool"),
        ({"openinference.span.kind": "CHAIN"}, "agent"),
        ({"gen_ai.operation.name": ["chat"]}, "other"),  # wrong type is not a crash
        ({}, "other"),
    ],
)
def test_kind(attributes: dict[str, Any], kind: str) -> None:
    assert map_span(raw(attributes)).kind == kind


def test_current_names() -> None:
    span = map_span(
        raw(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.provider.name": "openai",
                "gen_ai.request.model": "gpt-4o",
                "gen_ai.response.model": "gpt-4o-2024-08-06",
                "gen_ai.usage.input_tokens": 1200,
                "gen_ai.usage.output_tokens": 300,
                "gen_ai.usage.cache_read.input_tokens": 200,
            },
            status_code=STATUS_OK,
        )
    )
    assert (span.provider, span.model) == ("openai", "gpt-4o-2024-08-06")
    assert (span.tokens_in, span.tokens_out, span.cached_input_tokens) == (1200, 300, 200)
    assert span.status == "ok"
    assert span.duration_ms == 1500
    assert span.start_time == datetime(2025, 10, 9, 8, 53, 20, tzinfo=UTC)


def test_legacy_and_openinference_names() -> None:
    legacy = map_span(
        raw(
            {
                "gen_ai.system": "anthropic",
                "gen_ai.request.model": "claude-3-5-sonnet-20241022",
                "gen_ai.usage.prompt_tokens": 500,
                "gen_ai.usage.completion_tokens": "120",
            }
        )
    )
    assert (legacy.provider, legacy.tokens_in, legacy.tokens_out) == ("anthropic", 500, 120)
    oi = map_span(
        raw(
            {
                "openinference.span.kind": "LLM",
                "llm.provider": "openai",
                "llm.model_name": "gpt-4o-mini",
                "llm.token_count.prompt": 80,
                "llm.token_count.completion": 20,
                "llm.token_count.prompt_details.cache_read": 10,
            }
        )
    )
    assert (oi.provider, oi.model, oi.tokens_in, oi.tokens_out) == ("openai", "gpt-4o-mini", 80, 20)
    assert oi.cached_input_tokens == 10


def test_status_and_error_message() -> None:
    span = map_span(raw(status_code=STATUS_ERROR, status_message="x" * 900))
    assert span.status == "error"
    assert len(span.status_message) == 500
    assert map_span(raw()).status == "unset"


@pytest.mark.parametrize(
    "key",
    [
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.prompt",
        "gen_ai.prompt.0.content",
        "gen_ai.completion.0.content",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
        "input.value",
        "output.value",
        "llm.input_messages.0.message.content",
        "llm.output_messages.0.message.content",
    ],
)
def test_content_keys_are_stripped(key: str) -> None:
    assert is_content_key(key)
    span = map_span(raw({key: "secret prompt", "keep.me": 1}))
    assert key not in span.attributes
    assert span.attributes["keep.me"] == 1


def test_usage_keys_are_not_content() -> None:
    assert not is_content_key("gen_ai.usage.prompt_tokens")


def test_tool_fingerprint_from_arguments_is_canonical() -> None:
    a = map_span(
        raw(
            {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.call.arguments": '{"b": 1, "a": 2}',
            }
        )
    )
    b = map_span(
        raw(
            {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.call.arguments": '{"a":2,"b":1}'}
        )
    )
    assert a.tool_input_fp == b.tool_input_fp
    assert a.tool_input_fp is not None and len(a.tool_input_fp) == 16
    assert "gen_ai.tool.call.arguments" not in a.attributes


def test_tool_fingerprint_from_openinference_input_and_sdk_value() -> None:
    oi = map_span(
        raw({"openinference.span.kind": "TOOL", "tool.name": "lookup", "input.value": '{"id": 7}'})
    )
    assert oi.tool_name == "lookup"
    assert oi.tool_input_fp == fingerprint_value({"id": 7})
    sdk = map_span(
        raw(
            {"gen_ai.operation.name": "execute_tool", "haltwatch.tool.input_fp": "ABCDEF0123456789"}
        )
    )
    assert sdk.tool_input_fp == "abcdef0123456789"


def test_non_tool_spans_have_no_fingerprint() -> None:
    assert map_span(raw({"input.value": "hello"})).tool_input_fp is None


def test_long_values_are_cut_and_marked_truncated() -> None:
    span = map_span(raw({"note": "é" * 1000, "short": "ok"}))
    assert len(span.attributes["note"].encode()) <= 1024
    assert span.attributes["short"] == "ok"
    assert span.truncated


def test_large_nested_values_become_cut_json_text() -> None:
    span = map_span(raw({"blob": {"items": list(range(1000))}}))
    assert isinstance(span.attributes["blob"], str)
    assert span.truncated


def test_attribute_total_is_capped_by_dropping_the_largest() -> None:
    attributes = {f"k{i}": "v" * 1000 for i in range(30)} | {"small": 1}
    span = map_span(raw(attributes))
    assert len(json.dumps(span.attributes).encode()) <= MAX_ATTRIBUTES_BYTES + 100
    assert span.attributes["small"] == 1
    assert span.truncated


def test_values_postgres_cannot_store_are_sanitized() -> None:
    span = map_span(
        raw({"nan": math.nan, "inf": [math.inf], "nul": "a\x00b", "k\x00ey": 1}, name="na\x00me")
    )
    assert span.attributes["nan"] == "nan"
    assert span.attributes["inf"] == ["inf"]
    assert span.attributes["nul"] == "ab"
    assert span.attributes["key"] == 1
    assert span.name == "name"


def test_absurd_numbers_are_capped_or_rejected() -> None:
    span = map_span(
        raw(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.usage.input_tokens": 10**12,
                "gen_ai.usage.output_tokens": -5,
            },
            end_ns=START_NS + 40 * 24 * 3600 * 10**9,
        )
    )
    assert span.tokens_in == MAX_INT32
    assert span.tokens_out is None
    assert span.duration_ms == MAX_INT32
    with pytest.raises(ValueError):
        map_span(raw(start_ns=10**30, end_ns=10**30))


def test_long_and_empty_names() -> None:
    assert len(map_span(raw(name="n" * 500)).name) == 200
    assert map_span(raw(name="")).name == "unnamed"


def test_root_span() -> None:
    assert map_span(raw(parent_span_id=None)).is_root
    assert not map_span(raw()).is_root


@pytest.mark.parametrize(
    "ns", [-5, -(10**30), 10**30, 253_402_300_800 * 10**9, -(62_135_596_800 * 10**9) - 10**9]
)
def test_unrepresentable_timestamps_raise_value_error(ns: int) -> None:
    with pytest.raises(ValueError):
        map_span(raw(start_ns=ns, end_ns=START_NS))
    with pytest.raises(ValueError):
        map_span(raw(start_ns=START_NS, end_ns=ns))


def test_end_before_start_has_zero_duration() -> None:
    assert map_span(raw(end_ns=START_NS - 5_000_000_000)).duration_ms == 0


def test_hostile_attribute_values_never_crash() -> None:
    deep: Any = "x"
    for _ in range(5000):
        deep = [deep]
    span = map_span(
        raw(
            {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.usage.input_tokens": "²",
                "gen_ai.usage.output_tokens": "9" * 5000,
                "gen_ai.tool.call.arguments": deep,
                "big": 10**5000,
                "none": None,
                "surrogate": "a\ud800b",
                "nested": {"a": [math.nan, {"b": None}], 1: 2},
                "float_tokens": 1e300,
            }
        )
    )
    assert span.tokens_in is None
    assert span.tokens_out == MAX_INT32
    # Whether 5000 levels serialize depends on the interpreter's C stack (Linux yes, Windows
    # no); either way the span maps, with the same fingerprint as the value alone.
    assert span.tool_input_fp == fingerprint_value(deep)
    assert span.truncated
    assert span.attributes["none"] is None
    json.dumps(span.attributes)
    span.attributes["surrogate"].encode()
    assert map_span(raw({"gen_ai.usage.input_tokens": 1e300})).tokens_in == MAX_INT32


@pytest.mark.parametrize(
    "key",
    [
        "input\x00.value",
        "\x00output.value",
        "gen_ai.prompt\x00",
        "gen_ai.tool.call\x00.arguments",
        "llm.prompts",
        "llm.prompts.0.prompt.text",
        "llm.prompt_template.template",
        "llm.function_call",
        "retrieval.documents.0.document.content",
        "embedding.text",
        "embedding.embeddings.0.embedding.text",
        "reranker.input_documents.0.document.content",
        "reranker.output_documents.0.document.content",
        "tool.parameters",
        "pydantic_ai.all_messages",
        "tool_arguments",
        "tool_response",
        "final_result",
        "traceloop.entity.input",
        "traceloop.entity.output",
        "ai.prompt",
        "ai.prompt.messages",
        "ai.response.text",
        "ai.response.object",
        "ai.response.toolCalls",
        "ai.toolCall.args",
        "ai.toolCall.result",
        "langfuse.observation.input",
        "langfuse.observation.output",
        "mlflow.spanInputs",
        "mlflow.spanOutputs",
        " Input.Value",
        "OUTPUT.VALUE\t",
    ],
)
def test_more_content_keys_are_stripped(key: str) -> None:
    span = map_span(raw({key: "secret", "keep.me": 1}))
    assert span.attributes == {"keep.me": 1}


@pytest.mark.parametrize(
    "key",
    [
        "llm.token_count.prompt",
        "llm.model_name",
        "gen_ai.usage.prompt_tokens",
        "tool.name",
        "ai.usage.promptTokens",
    ],
)
def test_non_content_keys_survive(key: str) -> None:
    assert map_span(raw({key: 5})).attributes == {key: 5}


def test_substituted_values_mark_the_span_truncated() -> None:
    assert map_span(raw({"n": 10**40})).truncated
    deep: Any = 1
    for _ in range(40):
        deep = [deep]
    assert map_span(raw({"d": deep})).truncated
    assert not map_span(raw({"n": 10**20})).truncated


def test_unserializable_tool_input_has_no_fingerprint() -> None:
    assert fingerprint_value({"n": 10**5000}) is None
    assert fingerprint_value({1: "a", "b": 2}) is None
    span = map_span(
        raw({"gen_ai.operation.name": "execute_tool", "gen_ai.tool.call.arguments": [10**5000]})
    )
    assert span.tool_input_fp is None
