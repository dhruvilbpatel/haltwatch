import json
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

import haltwatch
from haltwatch import api
from haltwatch.config import Config
from haltwatch.exporter import Exporter, classify, current_framework, set_framework
from haltwatch.otlp import SpanRecord
from haltwatch.transport import Reply
from sdk_fakes import FakeServer

AGENT_REPLY = Reply(200, {}, b'{"agent_id": "agent-1", "name": "bot", "workspace_id": "w"}')
Handler = Callable[[str, dict[str, Any]], Reply]


class FakeTransport:
    def __init__(self, handler: Handler | None = None) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.handler = handler or self.default
        self.closed = False
        self._lock = threading.Lock()

    @staticmethod
    def default(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/agents":
            return AGENT_REPLY
        if path == "/v1/control":
            return Reply(200, {}, b'{"status": "active", "failure_mode": "fail_open"}')
        return Reply(200, {}, b"{}")

    def post(self, path: str, body: bytes, content_type: str = "application/json") -> Reply:
        payload = json.loads(body)
        with self._lock:
            self.requests.append((path, payload))
        return self.handler(path, payload)

    def close(self) -> None:
        self.closed = True

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]

    def span_batches(self) -> list[list[dict[str, Any]]]:
        return [
            p["resourceSpans"][0]["scopeSpans"][0]["spans"]
            for path, p in self.requests
            if path == "/v1/traces"
        ]

    def resources(self) -> list[dict[str, Any]]:
        return [
            {a["key"]: a["value"] for a in p["resourceSpans"][0]["resource"]["attributes"]}
            for path, p in self.requests
            if path == "/v1/traces"
        ]


def record(n: int) -> SpanRecord:
    return SpanRecord(
        trace_id="1" * 32,
        span_id=f"{n:016x}",
        parent_span_id=None,
        name=f"s{n}",
        start_ns=n,
        end_ns=n + 1,
    )


@pytest.fixture
def exporters() -> Iterator[list[Exporter]]:
    created: list[Exporter] = []
    yield created
    for exporter in created:
        exporter.shutdown(timeout=0.2)


@pytest.fixture
def make(exporters: list[Exporter]) -> Callable[..., Exporter]:
    def factory(transport: FakeTransport, **kwargs: Any) -> Exporter:
        options = {"flush_interval": 0.02, "min_backoff": 0.01, "max_backoff": 0.05} | kwargs
        exporter = Exporter(Config("bot", "http://haltwatch.test", "hwk_key"), transport, **options)
        exporter.start()
        exporters.append(exporter)
        return exporter

    return factory


@pytest.fixture(autouse=True)
def reset_sdk() -> Iterator[None]:
    yield
    haltwatch.shutdown(timeout=0.2)


def test_registers_then_sends_run_starts_then_spans(make: Callable[..., Exporter]) -> None:
    transport = FakeTransport()
    exporter = make(transport)
    exporter.start_run("a" * 32, "cron", datetime(2026, 10, 9, tzinfo=UTC))
    for n in range(3):
        exporter.add_span(record(n))
    assert exporter.flush(timeout=2)
    assert transport.paths()[:3] == ["/v1/agents", "/v1/runs", "/v1/traces"]
    assert transport.requests[0][1] == {
        "name": "bot",
        "framework": "python",
        "sdk_version": haltwatch.__version__,
    }
    assert transport.requests[1][1] == {
        "agent_id": "agent-1",
        "trace_id": "a" * 32,
        "trigger": "cron",
        "started_at": "2026-10-09T00:00:00+00:00",
    }
    [resource] = transport.resources()
    assert resource["haltwatch.agent.id"] == {"stringValue": "agent-1"}
    assert resource["service.name"] == {"stringValue": "bot"}
    assert "haltwatch.sdk.dropped_spans" not in resource


def test_batches_never_exceed_the_batch_size(make: Callable[..., Exporter]) -> None:
    transport = FakeTransport()
    exporter = make(transport, batch_size=200)
    for n in range(450):
        exporter.add_span(record(n))
    assert exporter.flush(timeout=2)
    sizes = [len(batch) for batch in transport.span_batches()]
    assert sum(sizes) == 450 and max(sizes) <= 200


def test_429_waits_for_retry_after_and_sends_once(make: Callable[..., Exporter]) -> None:
    calls = {"traces": 0}

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/traces":
            calls["traces"] += 1
            if calls["traces"] == 1:
                return Reply(429, {"Retry-After": "0"}, b"{}")
        return FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport)
    exporter.add_span(record(1))
    assert exporter.flush(timeout=2)
    delivered = [span["spanId"] for batch in transport.span_batches() for span in batch]
    assert delivered == [record(1).span_id, record(1).span_id]  # refused once, then accepted
    assert calls["traces"] == 2


def test_network_errors_are_retried(make: Callable[..., Exporter]) -> None:
    failures = {"left": 2}

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/traces" and failures["left"]:
            failures["left"] -= 1
            raise httpx.ConnectError("connection refused")
        return FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport)
    exporter.add_span(record(1))
    assert exporter.flush(timeout=2)
    assert failures["left"] == 0
    assert transport.paths().count("/v1/traces") == 3


def test_401_stops_the_exporter(make: Callable[..., Exporter]) -> None:
    def handler(path: str, payload: dict[str, Any]) -> Reply:
        return Reply(401) if path == "/v1/traces" else FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport)
    exporter.add_span(record(1))
    assert exporter.flush(timeout=2)
    sent = len(transport.requests)
    exporter.add_span(record(2))
    assert exporter.flush(timeout=0.2)
    time.sleep(0.1)
    assert len(transport.requests) == sent


def test_refused_batches_are_dropped_and_sending_continues(make: Callable[..., Exporter]) -> None:
    responses = iter([Reply(400, {}, b'{"error": {}}'), Reply(200, {}, b"{}")])

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        return next(responses) if path == "/v1/traces" else FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport, batch_size=1)
    exporter.add_span(record(1))
    exporter.add_span(record(2))
    assert exporter.flush(timeout=2)
    assert transport.paths().count("/v1/traces") == 2


def test_a_500_drops_the_batch_and_counts_it(make: Callable[..., Exporter]) -> None:
    responses = iter([Reply(500), Reply(200, {}, b"{}")])

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        return next(responses) if path == "/v1/traces" else FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport, batch_size=1)
    exporter.add_span(record(1))
    exporter.add_span(record(2))
    assert exporter.flush(timeout=2)
    assert exporter.dropped_spans == 1
    assert transport.paths().count("/v1/traces") == 2


def test_registration_keeps_retrying_through_a_500(make: Callable[..., Exporter]) -> None:
    replies = iter([Reply(500), AGENT_REPLY])

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        return next(replies) if path == "/v1/agents" else FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport)
    exporter.add_span(record(1))
    assert exporter.flush(timeout=2)
    assert transport.paths().count("/v1/agents") == 2
    assert transport.paths().count("/v1/traces") == 1


def test_a_full_queue_drops_the_oldest_and_reports_it(make: Callable[..., Exporter]) -> None:
    server_up = threading.Event()

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if not server_up.is_set():
            return Reply(503)
        return FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport, max_queue=5, flush_interval=60.0)  # nothing sends until flush()
    for n in range(8):
        exporter.add_span(record(n))
    assert exporter.dropped_spans == 3
    server_up.set()
    assert exporter.flush(timeout=2)
    delivered = [span["spanId"] for batch in transport.span_batches() for span in batch]
    assert delivered == [record(n).span_id for n in range(3, 8)]
    assert transport.resources()[0]["haltwatch.sdk.dropped_spans"] == {"intValue": "3"}


def test_flush_times_out_while_the_server_is_down(make: Callable[..., Exporter]) -> None:
    exporter = make(FakeTransport(lambda path, payload: Reply(503)))
    exporter.add_span(record(1))
    assert exporter.flush(timeout=0.2) is False


def test_a_refused_registration_disables_the_exporter(
    make: Callable[..., Exporter], caplog: pytest.LogCaptureFixture
) -> None:
    transport = FakeTransport(lambda path, payload: Reply(409, {}, b'{"error": {}}'))
    exporter = make(transport)
    exporter.add_span(record(1))
    assert exporter.flush(timeout=2)
    assert transport.paths() == ["/v1/agents"]
    assert "disabled" in caplog.text


def test_shutdown_stops_the_thread_and_closes_the_transport(make: Callable[..., Exporter]) -> None:
    transport = FakeTransport()
    exporter = make(transport)
    exporter.add_span(record(1))
    exporter.shutdown(timeout=2)
    assert not exporter.is_alive
    assert transport.closed
    assert transport.paths().count("/v1/traces") == 1


@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (200, "ok"),
        (202, "ok"),
        (401, "stop"),
        (408, "retry"),
        (429, "retry"),
        (502, "retry"),
        (503, "retry"),
        (504, "retry"),
        (500, "drop"),
        (501, "drop"),
        (507, "drop"),
        (400, "drop"),
        (413, "drop"),
        (422, "drop"),
    ],
)
def test_classify(status: int, outcome: str) -> None:
    assert classify(Reply(status)) == outcome


def test_init_end_to_end() -> None:
    transport = FakeTransport()
    haltwatch.init(agent="bot", api_key="hwk_key", transport=transport)

    @haltwatch.tool
    def lookup(key: str) -> str:
        return key

    with haltwatch.run(trigger="test"):
        assert lookup("k") == "k"
    assert haltwatch.flush(timeout=2)
    assert set(transport.paths()) - {"/v1/control"} == {"/v1/agents", "/v1/runs", "/v1/traces"}
    names = {span["name"] for batch in transport.span_batches() for span in batch}
    assert names == {"invoke_agent bot", "execute_tool lookup"}


def test_init_without_a_key_is_a_no_op(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("HALTWATCH_API_KEY", raising=False)
    haltwatch.init(agent="bot")
    assert api._exporter is None
    assert "HALTWATCH_API_KEY" in caplog.text
    with haltwatch.run():
        pass
    assert haltwatch.flush() is True


def test_a_forked_child_gets_a_fresh_exporter() -> None:
    transport = FakeTransport()
    haltwatch.init(agent="bot", api_key="hwk_key", transport=transport)
    with haltwatch.run():
        pass
    assert haltwatch.flush(timeout=2)
    parent = api._exporter
    assert parent is not None and parent.agent_id == "agent-1"
    api._after_fork()
    child = api._exporter
    assert child is not None and child is not parent
    assert child.agent_id == "agent-1" and child.is_alive
    parent.shutdown(timeout=0.2)


def test_activity_and_flush_do_not_cut_a_retry_after_short(make: Callable[..., Exporter]) -> None:
    stamps: list[float] = []

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/traces":
            stamps.append(time.monotonic())
            if len(stamps) == 1:
                return Reply(429, {"Retry-After": "0.5"}, b"{}")
        return FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport, batch_size=5, max_backoff=1.0)
    exporter.add_span(record(0))
    assert exporter.flush(timeout=0.05) is False or len(stamps) >= 1
    deadline = time.monotonic() + 2
    while not stamps and time.monotonic() < deadline:
        time.sleep(0.002)
    assert stamps
    window_end = stamps[0] + 0.3
    n = 1
    while time.monotonic() < window_end:
        exporter.start_run(f"{n:032x}", None, datetime(2026, 10, 9, tzinfo=UTC))
        exporter.add_span(record(n))
        if n == 20:
            assert exporter.flush(timeout=0.05) is False
        n += 1
        time.sleep(0.005)
    assert len(stamps) == 1  # nothing re-posted inside the Retry-After window
    assert exporter.flush(timeout=3)
    assert len(stamps) >= 2 and stamps[1] - stamps[0] >= 0.45


def test_retry_after_zero_is_floored_at_min_backoff(make: Callable[..., Exporter]) -> None:
    stamps: list[float] = []
    enough = threading.Event()

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/traces":
            stamps.append(time.monotonic())
            if len(stamps) >= 4:
                enough.set()
            return Reply(429, {"Retry-After": "0"}, b"{}")
        return FakeTransport.default(path, payload)

    exporter = make(FakeTransport(handler), min_backoff=0.05, max_backoff=0.05)
    exporter.add_span(record(1))
    assert enough.wait(timeout=3)
    gaps = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
    assert min(gaps) >= 0.045


@pytest.fixture
def plain_framework() -> Iterator[None]:
    set_framework("python", None)
    yield
    set_framework("python", None)
    haltwatch.shutdown(timeout=1.0)


def test_the_default_registration_is_plain_python(plain_framework: None) -> None:
    fake = FakeServer()
    haltwatch.init("bot", api_key="hwk_test", transport=fake)
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    [body] = fake.bodies("/v1/agents")
    assert body == {"name": "bot", "framework": "python", "sdk_version": haltwatch.__version__}


def test_a_framework_set_before_init_is_in_the_first_registration(plain_framework: None) -> None:
    assert set_framework("langgraph", "1.2.14") is True
    assert current_framework() == ("langgraph", "1.2.14")
    fake = FakeServer()
    haltwatch.init("bot", api_key="hwk_test", transport=fake)
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    [body] = fake.bodies("/v1/agents")
    assert (body["framework"], body["framework_version"]) == ("langgraph", "1.2.14")


def test_a_framework_change_after_registration_registers_again(plain_framework: None) -> None:
    fake = FakeServer()
    haltwatch.init("bot", api_key="hwk_test", transport=fake)
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    assert set_framework("pydantic-ai", "2.55.0") is True
    api._exporter.request_registration()  # type: ignore[union-attr]
    haltwatch.flush(timeout=2.0)
    bodies = fake.bodies("/v1/agents")
    assert len(bodies) == 2
    assert (bodies[-1]["framework"], bodies[-1]["framework_version"]) == ("pydantic-ai", "2.55.0")


def test_an_unchanged_framework_is_not_a_change(plain_framework: None) -> None:
    assert set_framework("langgraph", "1.2.14") is True
    assert set_framework("langgraph", "1.2.14") is False


def test_a_long_version_is_capped(plain_framework: None) -> None:
    set_framework("langgraph", "1." + "9" * 200)
    fake = FakeServer()
    haltwatch.init("bot", api_key="hwk_test", transport=fake)
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    assert len(fake.bodies("/v1/agents")[0]["framework_version"]) == 100


def test_an_empty_framework_version_is_not_sent(plain_framework: None) -> None:
    set_framework("langgraph", "")
    fake = FakeServer()
    haltwatch.init("bot", api_key="hwk_test", transport=fake)
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    [body] = fake.bodies("/v1/agents")
    assert body["framework"] == "langgraph" and "framework_version" not in body


def test_a_failed_reregistration_restores_the_flag_and_backs_off(
    make: Callable[..., Exporter], plain_framework: None
) -> None:
    stamps: list[float] = []

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/agents":
            stamps.append(time.monotonic())
            if len(stamps) == 2:
                return Reply(503)
        return FakeTransport.default(path, payload)

    exporter = make(FakeTransport(handler), min_backoff=0.2, max_backoff=0.2)
    exporter.add_span(record(1))
    assert exporter.flush(timeout=2)
    assert len(stamps) == 1
    set_framework("pydantic-ai", "2.55.0")
    exporter.request_registration()
    exporter.add_span(record(2))
    assert exporter.flush(timeout=3)
    assert len(stamps) == 3  # the 503 attempt, then another that registered
    assert stamps[2] - stamps[1] >= 0.19


def test_a_framework_reported_while_the_first_registration_is_in_flight_registers_again(
    make: Callable[..., Exporter], plain_framework: None
) -> None:
    # An adapter made right after init() (HaltwatchHooks, HaltwatchPlugin, crewai install())
    # can report its framework while the first registration, which read "python", is still
    # in flight: request_registration() then sees no agent ID yet. The framework must still
    # reach the server.
    in_flight, reported = threading.Event(), threading.Event()

    def handler(path: str, payload: dict[str, Any]) -> Reply:
        if path == "/v1/agents" and not in_flight.is_set():
            in_flight.set()
            reported.wait(timeout=2)
        return FakeTransport.default(path, payload)

    transport = FakeTransport(handler)
    exporter = make(transport)
    exporter.add_span(record(1))  # the exporter thread registers as "python"
    assert in_flight.wait(timeout=2)
    assert set_framework("openai-agents", "0.23.1") is True
    exporter.request_registration()
    reported.set()
    assert exporter.flush(timeout=2)
    bodies = [p for path, p in transport.requests if path == "/v1/agents"]
    assert [b["framework"] for b in bodies] == ["python", "openai-agents"]
    assert bodies[-1]["framework_version"] == "0.23.1"


def test_an_unreachable_server_warns_once_naming_the_url_setting(
    make: Callable[..., Exporter], caplog: pytest.LogCaptureFixture
) -> None:
    def down(path: str, payload: dict[str, Any]) -> Reply:
        raise ConnectionError("connection refused")

    transport = FakeTransport(down)
    exporter = make(transport)
    exporter.add_span(record(1))
    deadline = time.monotonic() + 2
    while transport.paths().count("/v1/agents") < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert transport.paths().count("/v1/agents") >= 3  # it keeps retrying
    warnings = [
        r for r in caplog.records if r.levelname == "WARNING" and "HALTWATCH_URL" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "http://haltwatch.test" in warnings[0].getMessage()
