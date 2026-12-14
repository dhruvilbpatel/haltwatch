from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest

import haltwatch
from haltwatch import api
from sdk_fakes import FakeServer


@pytest.fixture
def server() -> Iterator[FakeServer]:
    fake = FakeServer()
    haltwatch.init("gated-bot", api_key="hwk_test", transport=fake, pause_timeout=1.0)
    yield fake
    haltwatch.shutdown(timeout=1.0)


def test_model_spans_carry_the_lease_and_the_run_releases_it(server: FakeServer) -> None:
    with haltwatch.run(), haltwatch.model_call("openai", "gpt-4o") as call:
        call.set_usage(input_tokens=1000, output_tokens=100)
    haltwatch.flush(timeout=2.0)
    model = next(s for s in server.spans() if s["name"] == "chat gpt-4o")
    assert model["attributes"]["haltwatch.lease.id"] == "lease-1"
    haltwatch.shutdown(timeout=1.0)  # sends the queued release
    assert server.bodies("/v1/control/release")[0]["lease_id"] == "lease-1"


def test_a_budget_stop_marks_the_run_stopped(server: FakeServer) -> None:
    server.set(
        deny={
            "reason": "budget_exceeded",
            "budget": {"period": "run", "limit": "1.00", "spent": "1.20", "currency": "INR"},
        }
    )
    with (
        pytest.raises(haltwatch.BudgetExceeded),
        haltwatch.run(),
        haltwatch.model_call("openai", "gpt-4o"),
    ):
        raise AssertionError("the model must not be called")
    haltwatch.flush(timeout=2.0)
    root = next(s for s in server.spans() if s["name"].startswith("invoke_agent"))
    assert root["attributes"]["haltwatch.run.outcome"] == "stopped"
    assert "run budget exhausted" in root["attributes"]["haltwatch.run.stop_reason"]


def test_a_killed_agent_never_starts_a_run(server: FakeServer) -> None:
    server.set(status="killed")
    api._controller.poll_once()  # type: ignore[union-attr]
    with pytest.raises(haltwatch.AgentKilled), haltwatch.run():
        raise AssertionError("the run must not start")
    haltwatch.flush(timeout=2.0)
    assert "/v1/runs" not in server.paths()


def test_gate_failures_never_crash_the_agent(
    server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("bug in the gate")

    monkeypatch.setattr(api._gate, "check", broken)
    with haltwatch.run(), haltwatch.model_call("openai", "gpt-4o") as call:
        call.set_usage(input_tokens=1, output_tokens=1)
    assert haltwatch.stats()["internal_errors"] >= 1


def test_a_401_on_a_control_call_disables_the_exporter_and_the_gate(server: FakeServer) -> None:
    server.set(status="killed")
    controller, exporter = api._controller, api._exporter
    assert controller is not None and exporter is not None
    controller.poll_once()
    server.set(unauthorized=True)
    controller.poll_once()
    assert controller.disabled and exporter.disabled
    with haltwatch.run():  # no-op mode: the last known kill no longer applies
        pass


def test_a_401_on_the_exporter_stops_the_controller(server: FakeServer) -> None:
    controller = api._controller
    assert controller is not None
    assert controller.wait_first_contact(2.0)
    polls = server.bodies("/v1/control")
    server.set(unauthorized=True)
    with haltwatch.run():
        pass
    haltwatch.flush(timeout=2.0)
    assert controller.disabled
    server.set(unauthorized=False, status="killed")
    lookup = haltwatch.tool(lambda: "ok")
    with haltwatch.run():  # the gate is a no-op now
        assert lookup() == "ok"
    assert server.bodies("/v1/control") == polls  # the controller never asked again


def test_control_requests_use_a_two_second_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[float] = []

    class Recording:
        def __init__(self, base_url: str, api_key: str, timeout: float = 5.0) -> None:
            made.append(timeout)

        def post(self, path: str, body: bytes, content_type: str = "application/json") -> Any:
            raise ConnectionError("offline")

        def close(self) -> None:
            return None

    monkeypatch.setattr(api, "HttpxTransport", Recording)
    haltwatch.init("timed-bot", url="http://haltwatch.invalid", api_key="hwk_test")
    try:
        assert made == [5.0, 2.0]  # the exporter, then the control thread
    finally:
        haltwatch.shutdown(timeout=0.5)


def test_a_forked_child_gets_its_own_controller_and_gate(server: FakeServer) -> None:
    parent_controller, parent_gate = api._controller, api._gate
    parent_exporter = api._exporter
    assert parent_controller is not None and parent_exporter is not None
    try:
        api._after_fork()  # what os.register_at_fork runs in the child
        assert api._controller is not None and api._controller is not parent_controller
        assert api._gate is not None and api._gate is not parent_gate
        assert api._controller.is_alive
        assert api._controller.wait_first_contact(2.0)
    finally:
        # In a real child these threads don't exist.
        parent_controller.stop(timeout=1.0)
        parent_exporter.shutdown(timeout=1.0)


def test_a_dated_response_model_charges_the_requested_price(server: FakeServer) -> None:
    server.set(lease_amount_usd="1")
    with haltwatch.run():
        with haltwatch.model_call("openai", "gpt-4o") as call:
            call.set_model("gpt-4o-2024-08-06")
            call.set_usage(input_tokens=10_000, output_tokens=0)
        with haltwatch.model_call("openai", "gpt-4o"):
            pass
    renewal = server.bodies("/v1/control/lease")[-1]
    assert Decimal(renewal["reported_consumed_usd"]) == Decimal("0.025")
