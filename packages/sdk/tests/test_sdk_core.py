import asyncio
import contextvars
import json
import math
import threading
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

import haltwatch
from haltwatch import api
from haltwatch.config import load_config
from haltwatch.fingerprint import fingerprint
from haltwatch.otlp import STATUS_ERROR, STATUS_OK, SpanRecord, encode_export
from haltwatch.usage import Usage, extract_usage


class RecordingSink:
    def __init__(self) -> None:
        self.runs: list[tuple[str, str | None, datetime]] = []
        self.spans: list[SpanRecord] = []

    def start_run(self, trace_id: str, trigger: str | None, started_at: datetime) -> None:
        self.runs.append((trace_id, trigger, started_at))

    def add_span(self, record: SpanRecord) -> None:
        self.spans.append(record)

    def by_name(self) -> dict[str, SpanRecord]:
        return {s.name: s for s in self.spans}


@pytest.fixture(autouse=True)
def sink() -> Iterator[RecordingSink]:
    recording = RecordingSink()
    api._set_sink(recording, "test-agent")
    yield recording
    api._set_sink(None)


@haltwatch.tool
def search(query: str, limit: int = 5) -> list[str]:
    return [query] * limit


def test_a_run_with_a_model_call_and_a_tool(sink: RecordingSink) -> None:
    with haltwatch.run(trigger="cron"):
        with haltwatch.model_call(provider="openai", model="gpt-4o") as call:
            call.set_usage(input_tokens=100, output_tokens=20, cached_input_tokens=10)
        search("refunds", limit=1)
    spans = sink.by_name()
    root, model, tool = (
        spans["invoke_agent test-agent"],
        spans["chat gpt-4o"],
        spans["execute_tool search"],
    )
    assert root.parent_span_id is None
    assert model.parent_span_id == root.span_id == tool.parent_span_id
    assert {s.trace_id for s in sink.spans} == {root.trace_id}
    assert root.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert root.attributes["gen_ai.agent.name"] == "test-agent"
    assert root.status_code == STATUS_OK
    assert model.attributes["gen_ai.usage.input_tokens"] == 100
    assert model.attributes["gen_ai.usage.cache_read.input_tokens"] == 10
    assert tool.attributes["gen_ai.tool.name"] == "search"
    assert len(str(tool.attributes["haltwatch.tool.input_fp"])) == 16
    [(trace_id, trigger, started_at)] = sink.runs
    assert (trace_id, trigger) == (root.trace_id, "cron")
    assert started_at.tzinfo is not None


def test_a_long_trigger_is_truncated_to_the_servers_limit(sink: RecordingSink) -> None:
    with haltwatch.run(trigger="x" * 250):
        pass
    [(_, trigger, _)] = sink.runs
    assert trigger == "x" * 100
    assert (
        sink.by_name()["invoke_agent test-agent"].attributes["haltwatch.run.trigger"] == "x" * 100
    )


def test_record_reads_an_openai_response(sink: RecordingSink) -> None:
    response = SimpleNamespace(
        model="gpt-4o-2024-08-06",
        usage=SimpleNamespace(
            prompt_tokens=50,
            completion_tokens=7,
            prompt_tokens_details=SimpleNamespace(cached_tokens=20),
        ),
    )
    with haltwatch.model_call("openai", "gpt-4o") as call:
        call.record(response)
    [span] = sink.spans
    assert span.attributes["gen_ai.usage.input_tokens"] == 50
    assert span.attributes["gen_ai.usage.output_tokens"] == 7
    assert span.attributes["gen_ai.usage.cache_read.input_tokens"] == 20
    assert span.attributes["gen_ai.response.model"] == "gpt-4o-2024-08-06"


@pytest.mark.parametrize(
    ("response", "usage"),
    [
        (  # Anthropic: cache reads and writes are reported apart from input_tokens
            SimpleNamespace(
                usage=SimpleNamespace(
                    input_tokens=10,
                    output_tokens=5,
                    cache_read_input_tokens=3,
                    cache_creation_input_tokens=2,
                )
            ),
            Usage(15, 5, 3),
        ),
        (  # OpenAI Responses API
            SimpleNamespace(
                usage=SimpleNamespace(
                    input_tokens=40,
                    output_tokens=8,
                    input_tokens_details=SimpleNamespace(cached_tokens=4),
                )
            ),
            Usage(40, 8, 4),
        ),
        (
            {"usage": {"prompt_tokens": 9, "completion_tokens": 1}},
            Usage(9, 1, None),
        ),  # LiteLLM dict
        (SimpleNamespace(usage=SimpleNamespace(prompt_tokens=True, completion_tokens=-1)), None),
        (SimpleNamespace(text="no usage"), None),
        (None, None),
    ],
)
def test_extract_usage(response: object, usage: Usage | None) -> None:
    assert extract_usage(response) == usage


def test_fingerprints_follow_arguments_not_call_style(sink: RecordingSink) -> None:
    search("a", 2)
    search(query="a", limit=2)
    search("a")  # the default limit is 5: different input
    first, second, third = (s.attributes["haltwatch.tool.input_fp"] for s in sink.spans)
    assert first == second != third


def test_methods_fingerprint_without_self(sink: RecordingSink) -> None:
    class Tools:
        @haltwatch.tool
        def lookup(self, key: str) -> str:
            return key

    Tools().lookup("k")
    Tools().lookup("k")
    assert len({s.attributes["haltwatch.tool.input_fp"] for s in sink.spans}) == 1


def test_arguments_that_are_not_json_still_work(sink: RecordingSink) -> None:
    @haltwatch.tool
    def odd(thing: object, data: bytes, tags: set[str]) -> str:
        return "ran"

    marker = object()
    assert odd(marker, b"\x00\xff", {"b", "a"}) == "ran"
    [span] = sink.spans
    assert len(str(span.attributes["haltwatch.tool.input_fp"])) == 16
    circular: list[Any] = []
    circular.append(circular)
    assert len(fingerprint(circular)) == 16


def test_exceptions_propagate_unchanged_and_mark_the_span(sink: RecordingSink) -> None:
    class Boom(Exception):
        pass

    error = Boom("backend down")

    @haltwatch.tool
    def failing() -> None:
        raise error

    with pytest.raises(Boom) as caught, haltwatch.run():
        failing()
    assert caught.value is error
    spans = sink.by_name()
    assert spans["execute_tool failing"].status_code == STATUS_ERROR
    assert (
        spans["execute_tool failing"].attributes["error.type"]
        == "test_exceptions_propagate_unchanged_and_mark_the_span.<locals>.Boom"
    )
    assert (
        spans["execute_tool failing"].status_message
        == spans["execute_tool failing"].attributes["error.type"]
    )
    assert spans["invoke_agent test-agent"].status_code == STATUS_ERROR


def test_async_code_nests_across_tasks(sink: RecordingSink) -> None:
    @haltwatch.tool
    async def fetch(n: int) -> int:
        await asyncio.sleep(0)
        return n

    @haltwatch.run(trigger="async")
    async def agent() -> list[int]:
        async with haltwatch.model_call("openai", "gpt-4o"):
            pass
        return list(await asyncio.gather(fetch(1), fetch(2)))

    assert asyncio.run(agent()) == [1, 2]
    root = sink.by_name()["invoke_agent test-agent"]
    children = [s for s in sink.spans if s is not root]
    assert len(children) == 3
    assert all(s.parent_span_id == root.span_id for s in children)


def test_bare_decorators_and_custom_names(sink: RecordingSink) -> None:
    @haltwatch.run
    def job() -> str:
        return named()

    @haltwatch.tool(name="custom-name")
    def named() -> str:
        return "ok"

    assert job() == "ok"
    assert set(sink.by_name()) == {"invoke_agent test-agent", "execute_tool custom-name"}


def test_tool_outside_a_run_gets_its_own_trace(sink: RecordingSink) -> None:
    search("x")
    search("y")
    assert all(s.parent_span_id is None for s in sink.spans)
    assert len({s.trace_id for s in sink.spans}) == 2


def test_new_threads_need_a_copied_context(sink: RecordingSink) -> None:
    with haltwatch.run():
        plain = threading.Thread(target=search, args=("plain",))
        plain.start()
        plain.join()
        ctx = contextvars.copy_context()
        copied = threading.Thread(target=ctx.run, args=(search, "copied"))
        copied.start()
        copied.join()
    root = sink.by_name()["invoke_agent test-agent"]
    tools = [s for s in sink.spans if s.name == "execute_tool search"]
    assert sorted(s.parent_span_id == root.span_id for s in tools) == [False, True]


def test_disabled_sdk_runs_the_code_and_records_nothing(
    sink: RecordingSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    api._set_sink(None)

    def explode(value: object) -> str:
        raise AssertionError("fingerprints must not be computed while disabled")

    monkeypatch.setattr(api, "fingerprint", explode)
    with haltwatch.run(), haltwatch.model_call("openai", "gpt-4o") as call:
        call.record(object())
    assert search("x", 1) == ["x"]
    assert sink.spans == []


def test_sdk_failures_never_reach_the_agent(sink: RecordingSink) -> None:
    class BrokenSink(RecordingSink):
        def add_span(self, record: SpanRecord) -> None:
            raise RuntimeError("sink broke")

    api._set_sink(BrokenSink(), "test-agent")
    before = haltwatch.stats()["internal_errors"]
    with haltwatch.run():
        assert search("x", 1) == ["x"]
    assert haltwatch.stats()["internal_errors"] == before + 2


def test_encode_export() -> None:
    records = [
        SpanRecord(
            trace_id="1" * 32,
            span_id="2" * 16,
            parent_span_id=None,
            name="root",
            start_ns=10,
            end_ns=20,
            attributes={"b": True, "i": 3, "f": 1.5, "nan": math.nan, "s": "x"},
            status_code=STATUS_ERROR,
            status_message="bad",
        ),
        SpanRecord(
            trace_id="1" * 32,
            span_id="3" * 16,
            parent_span_id="2" * 16,
            name="child",
            start_ns=11,
            end_ns=12,
        ),
    ]
    payload = encode_export(records, {"service.name": "bot"}, scope_version="0.1.0")
    json.dumps(payload, allow_nan=False)  # NaN must not reach the wire
    [resource] = payload["resourceSpans"]
    assert resource["resource"]["attributes"] == [
        {"key": "service.name", "value": {"stringValue": "bot"}}
    ]
    root, child = resource["scopeSpans"][0]["spans"]
    assert "parentSpanId" not in root and child["parentSpanId"] == "2" * 16
    assert root["startTimeUnixNano"] == "10" and root["status"] == {"code": 2, "message": "bad"}
    values = {a["key"]: a["value"] for a in root["attributes"]}
    assert values == {
        "b": {"boolValue": True},
        "i": {"intValue": "3"},
        "f": {"doubleValue": 1.5},
        "nan": {"stringValue": "nan"},
        "s": {"stringValue": "x"},
    }


def test_load_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HALTWATCH_URL", "https://haltwatch.example/")
    monkeypatch.setenv("HALTWATCH_API_KEY", "  ")
    config = load_config("  bot ")
    assert (config.agent, config.url, config.api_key) == ("bot", "https://haltwatch.example", None)
    explicit = load_config("bot", url="http://localhost:9000", api_key="hwk_key")
    assert (explicit.url, explicit.api_key) == ("http://localhost:9000", "hwk_key")


def test_load_config_failure_mode(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("HALTWATCH_FAILURE_MODE", raising=False)
    assert load_config("bot").failure_mode is None
    monkeypatch.setenv("HALTWATCH_FAILURE_MODE", "  FAIL-CLOSED ")
    assert load_config("bot").failure_mode == "fail_closed"
    assert load_config("bot", failure_mode="fail_open").failure_mode == "fail_open"
    monkeypatch.setenv("HALTWATCH_FAILURE_MODE", "closed")
    assert load_config("bot").failure_mode is None
    assert "failure_mode must be 'fail_open' or 'fail_closed'" in caplog.text


def test_an_invalid_failure_mode_argument_falls_back_to_the_environment(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("HALTWATCH_FAILURE_MODE", "fail_closed")
    assert load_config("bot", failure_mode="closed").failure_mode == "fail_closed"
    assert "failure_mode must be 'fail_open' or 'fail_closed'" in caplog.text
    monkeypatch.delenv("HALTWATCH_FAILURE_MODE")
    assert load_config("bot", failure_mode="closed").failure_mode is None  # then the default


def test_litellm_cache_fields_keep_prompt_tokens_inclusive() -> None:
    response = SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=1000,
            completion_tokens=5,
            cache_read_input_tokens=800,
            cache_creation_input_tokens=0,
        )
    )
    assert extract_usage(response) == Usage(1000, 5, 800)


def test_exception_text_is_never_sent(sink: RecordingSink) -> None:
    secret = "sk-secret-prompt-text"

    @haltwatch.tool
    def leaky(x: int) -> None:
        raise ValueError(secret)

    with pytest.raises(ValueError), haltwatch.run():
        leaky(1)
    assert len(sink.spans) == 2
    for span in sink.spans:
        assert span.status_code == STATUS_ERROR
        assert span.attributes["error.type"] == "ValueError"
        assert secret not in span.status_message
        assert secret not in json.dumps(span.attributes)


def test_generator_functions_are_returned_untraced(sink: RecordingSink) -> None:
    def gen(n: int) -> Iterator[int]:
        yield from range(n)

    async def agen(n: int) -> AsyncIterator[int]:
        for i in range(n):
            yield i

    wrapped_gen, wrapped_agen = haltwatch.tool(gen), haltwatch.run(agen)
    assert wrapped_gen is gen and wrapped_agen is agen

    async def collect() -> list[int]:
        return [i async for i in wrapped_agen(3)]

    assert list(wrapped_gen(3)) == [0, 1, 2]
    assert asyncio.run(collect()) == [0, 1, 2]
    assert sink.spans == []


def test_span_record_marks_errors_without_the_message() -> None:
    ok = api._span_record("chat m", {"a": 1}, "t" * 32, "s" * 16, None, 5, None)
    assert (ok.status_code, ok.status_message, ok.attributes) == (STATUS_OK, "", {"a": 1})
    assert ok.parent_span_id is None and ok.start_ns == 5 and ok.end_ns >= 5
    failed = api._span_record("chat m", {}, "t" * 32, "s" * 16, "p" * 16, 5, KeyError("secret"))
    assert (failed.status_code, failed.status_message) == (STATUS_ERROR, "KeyError")
    assert failed.attributes == {"error.type": "KeyError"}
    assert failed.parent_span_id == "p" * 16


def test_default_url_is_the_local_self_hosted_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HALTWATCH_URL", raising=False)
    assert load_config("bot").url == "http://localhost:8080"


def test_version_matches_the_package_metadata() -> None:
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    expected = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert haltwatch.__version__ == expected
