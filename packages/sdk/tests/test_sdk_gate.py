import asyncio
import threading
import time
from collections.abc import Iterator
from decimal import Decimal

import pytest

from haltwatch.control import Controller
from haltwatch.errors import AgentKilled, AgentPaused, BudgetExceeded, HaltwatchUnavailable
from haltwatch.gate import Gate
from sdk_fakes import FakeServer

TRACE = "a" * 32


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


@pytest.fixture
def controller(server: FakeServer) -> Iterator[Controller]:
    control = Controller(server, lambda: "agent-1", poll_interval=0.02, hold_poll_interval=0.01)
    control.start()
    assert control.wait_first_contact(2.0)
    yield control
    control.stop()


def gate(controller: Controller, **kwargs: object) -> Gate:
    return Gate(controller, first_contact_wait=1.0, **kwargs)  # type: ignore[arg-type]


def later(seconds: float, action: object) -> None:
    threading.Timer(seconds, action).start()  # type: ignore[arg-type]


def test_killed_raises_everywhere(server: FakeServer, controller: Controller) -> None:
    server.set(status="killed", reason="enough")
    controller.poll_once()
    g = gate(controller)
    for kind in ("run", "tool", "model"):
        with pytest.raises(AgentKilled, match="Killed by Haltwatch: enough"):
            g.check(kind, TRACE, "gpt-4o")


def test_pause_holds_until_resume(server: FakeServer, controller: Controller) -> None:
    server.set(status="paused")
    controller.poll_once()
    later(0.2, lambda: server.set(status="active"))
    started = time.monotonic()
    assert gate(controller).check("tool") is None
    assert time.monotonic() - started >= 0.15


def test_kill_during_a_hold_raises(server: FakeServer, controller: Controller) -> None:
    server.set(status="paused")
    controller.poll_once()
    later(0.1, lambda: server.set(status="killed"))
    with pytest.raises(AgentKilled):
        gate(controller).check("run")


def test_pause_timeout_and_raise_mode(server: FakeServer, controller: Controller) -> None:
    server.set(status="paused", reason="checking")
    controller.poll_once()
    with pytest.raises(AgentPaused, match="too long"):
        gate(controller, pause_timeout=0.1).check("tool")
    started = time.monotonic()
    with pytest.raises(AgentPaused, match="Paused by Haltwatch: checking"):
        gate(controller, on_pause="raise").check("tool")
    assert time.monotonic() - started < 0.1


def test_async_hold_then_resume(server: FakeServer, controller: Controller) -> None:
    server.set(status="paused")
    controller.poll_once()

    async def main() -> None:
        later(0.15, lambda: server.set(status="active"))
        await gate(controller).acheck("model", TRACE, "gpt-4o")

    asyncio.run(main())


def test_model_calls_use_the_lease_and_renew_when_spent(
    server: FakeServer, controller: Controller
) -> None:
    g = gate(controller)
    assert g.check("model", TRACE, "gpt-4o") == "lease-1"
    [first] = server.bodies("/v1/control/lease")
    assert first == {"agent_id": "agent-1", "trace_id": TRACE, "models": ["gpt-4o"]}
    g.after_model(TRACE, "gpt-4o", 1000, 100, 0)  # $0.0035 of the $0.01 lease
    assert g.check("model", TRACE, "gpt-4o") == "lease-1"  # served locally
    g.after_model(TRACE, "gpt-4o", 10_000, 0, 0)  # $0.025: one call past the balance
    assert g.check("model", TRACE, "gpt-4o") == "lease-2"
    renewal = server.bodies("/v1/control/lease")[-1]
    assert renewal["release_lease_id"] == "lease-1"
    assert Decimal(renewal["reported_consumed_usd"]) == Decimal("0.0285")


def test_unpriced_models_cost_nothing_and_renew_once(
    server: FakeServer, controller: Controller
) -> None:
    g = gate(controller)
    g.check("model", TRACE, "mystery")
    g.after_model(TRACE, "mystery", 1_000_000, 1_000_000, 0)
    g.check("model", TRACE, "mystery")
    assert len(server.bodies("/v1/control/lease")) == 1


def test_budget_refusal_raises_or_holds(server: FakeServer, controller: Controller) -> None:
    server.set(
        deny={
            "reason": "budget_exceeded",
            "budget": {"period": "run", "limit": "5.00", "spent": "5.10", "currency": "INR"},
        }
    )
    with pytest.raises(BudgetExceeded, match="run budget exhausted \\(5.10 of 5.00 INR\\)"):
        gate(controller).check("model", TRACE, "gpt-4o")
    server.set(status="paused", deny={"reason": "budget_exceeded"})
    later(0.15, lambda: server.set(status="active", deny=None))
    assert gate(controller).check("model", "b" * 32, "gpt-4o") is not None


def test_unreachable_spent_lease_hits_the_local_cap(
    server: FakeServer, controller: Controller
) -> None:
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    g.after_model(TRACE, "gpt-4o", 10_000, 0, 0)
    server.set(down=True)
    with pytest.raises(HaltwatchUnavailable, match="budget unknown"):
        g.check("model", TRACE, "gpt-4o")
    assert g.check("tool") is None  # tools carry on


def test_unreachable_with_an_unlimited_lease_carries_on(
    server: FakeServer, controller: Controller
) -> None:
    server.set(lease_amount_usd=None)
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    server.set(down=True)
    g.after_model(TRACE, "gpt-4o", 10_000_000, 0, 0)
    assert g.check("model", TRACE, "gpt-4o") is not None


def test_fail_closed_refuses_once_contact_is_stale(server: FakeServer) -> None:
    now = [0.0]
    control = Controller(server, lambda: "agent-1", clock=lambda: now[0])
    server.set(failure_mode="fail_closed")
    control.poll_once()
    g = Gate(control, first_contact_wait=0.0, clock=lambda: now[0])
    assert g.check("tool") is None
    now[0] = 16.0
    with pytest.raises(HaltwatchUnavailable):
        g.check("tool")


def test_end_run_queues_the_release(server: FakeServer, controller: Controller) -> None:
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    g.after_model(TRACE, "gpt-4o", 1000, 100, 0)
    g.end_run(TRACE)
    deadline = time.monotonic() + 2
    while not server.bodies("/v1/control/release") and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.bodies("/v1/control/release")[0]["reported_consumed_usd"] == "0.0035"


def test_before_first_contact_the_gate_is_fail_open(server: FakeServer) -> None:
    server.set(down=True)
    control = Controller(server, lambda: "agent-1")  # never contacted: stale() is True
    g = Gate(control, first_contact_wait=0.05)
    started = time.monotonic()
    assert g.check("tool") is None
    assert g.check("model", TRACE, "gpt-4o") is None  # no lease, nothing known: carry on
    assert time.monotonic() - started < 1.0  # waited for first contact only once


def test_fail_closed_never_refuses_a_run_start(server: FakeServer) -> None:
    now = [0.0]
    control = Controller(server, lambda: "agent-1", clock=lambda: now[0])
    server.set(failure_mode="fail_closed")
    control.poll_once()
    now[0] = 16.0
    assert Gate(control, first_contact_wait=0.0, clock=lambda: now[0]).check("run") is None


def test_a_paused_fail_closed_agent_holds_while_unreachable(server: FakeServer) -> None:
    now = [0.0]
    control = Controller(server, lambda: "agent-1", clock=lambda: now[0], hold_poll_interval=0.01)
    server.set(status="paused", failure_mode="fail_closed")
    control.poll_once()
    now[0] = 16.0
    g = Gate(control, first_contact_wait=0.0, pause_timeout=1.0, clock=lambda: now[0])
    later(0.05, lambda: now.__setitem__(0, 20.0))  # the pause outlasts pause_timeout
    with pytest.raises(AgentPaused, match="too long"):
        g.check("tool")


def test_a_lease_skipped_by_a_backoff_counts_as_unreachable(server: FakeServer) -> None:
    now = [0.0]
    control = Controller(server, lambda: "agent-1", clock=lambda: now[0])
    server.set(failure_mode="fail_closed")
    control.poll_once()
    server.set(busy=503, retry_after="30")
    control.poll_once()  # starts a 30 s backoff
    server.set(busy=None)
    g = Gate(control, first_contact_wait=0.0, clock=lambda: now[0])
    assert g.check("model", TRACE, "gpt-4o") is None  # not stale yet: carries on unleased
    assert server.bodies("/v1/control/lease") == []  # the backoff skipped the request
    now[0] = 16.0
    with pytest.raises(HaltwatchUnavailable):
        g.check("model", TRACE, "gpt-4o")


def test_fail_open_carries_on_through_a_backoff(server: FakeServer) -> None:
    control = Controller(server, lambda: "agent-1")
    control.poll_once()
    server.set(busy=429, retry_after="30")
    control.poll_once()
    server.set(busy=None)
    assert Gate(control, first_contact_wait=0.0).check("model", TRACE, "gpt-4o") is None


def test_a_disabled_controller_makes_the_gate_a_no_op(server: FakeServer) -> None:
    control = Controller(server, lambda: "agent-1")
    server.set(status="killed")
    control.poll_once()
    server.set(unauthorized=True)
    control.poll_once()  # 401: disabled
    assert control.disabled
    g = Gate(control, first_contact_wait=0.0)
    assert g.check("run") is None
    assert g.check("model", TRACE, "gpt-4o") is None


def test_lease_requests_name_the_most_recent_models_first(
    server: FakeServer, controller: Controller
) -> None:
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    g.check("model", TRACE, "mystery")  # not in the lease: renews, naming it
    g.check("model", TRACE, "gpt-4o")
    g.check("model", "b" * 32, "gpt-4o")  # a new run's lease
    requests = server.bodies("/v1/control/lease")
    assert [r["models"] for r in requests] == [
        ["gpt-4o"],
        ["mystery", "gpt-4o"],
        ["gpt-4o", "mystery"],
    ]


def test_concurrent_renewals_of_one_run_ask_once(
    server: FakeServer, controller: Controller
) -> None:
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    g.after_model(TRACE, "gpt-4o", 10_000, 0, 0)  # spent: the next check renews
    barrier = threading.Barrier(8)
    results: list[str | None] = []

    def call() -> None:
        barrier.wait()
        results.append(g.check("model", TRACE, "gpt-4o"))

    threads = [threading.Thread(target=call) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["lease-2"] * 8
    assert len(server.bodies("/v1/control/lease")) == 2


def test_concurrent_spend_is_never_lost(server: FakeServer, controller: Controller) -> None:
    server.set(lease_amount_usd="1000")
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")

    def spend() -> None:
        for _ in range(500):
            g.after_model(TRACE, "gpt-4o", 1000, 0, 0)  # $0.0025 each

    threads = [threading.Thread(target=spend) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    g.end_run(TRACE)
    deadline = time.monotonic() + 2
    while not server.bodies("/v1/control/release") and time.monotonic() < deadline:
        time.sleep(0.01)
    consumed = server.bodies("/v1/control/release")[0]["reported_consumed_usd"]
    assert Decimal(consumed) == Decimal("5")


def test_a_dated_response_model_is_charged_and_renews_naming_it(
    server: FakeServer, controller: Controller
) -> None:
    server.set(lease_amount_usd="1")
    g = gate(controller)
    assert g.check("model", TRACE, "gpt-4o") == "lease-1"
    g.after_model(TRACE, "gpt-4o-2024-08-06", 10_000, 0, 0, requested="gpt-4o")
    assert g.check("model", TRACE, "gpt-4o") == "lease-2"  # renewed although $0.975 is left
    renewal = server.bodies("/v1/control/lease")[-1]
    assert Decimal(renewal["reported_consumed_usd"]) == Decimal("0.025")
    assert renewal["models"] == ["gpt-4o", "gpt-4o-2024-08-06"]


def test_a_stop_inside_the_guarded_rule_step_is_raised_not_denied(
    server: FakeServer, controller: Controller, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.set(
        rules_version=1,
        rules=[{"pattern": "send_email", "action": "approve", "timeout_s": 600}],
    )
    controller.poll_once()
    g = gate(controller)

    def killed(*args: object, **kwargs: object) -> None:
        raise AgentKilled("Killed by Haltwatch")

    async def akilled(*args: object, **kwargs: object) -> None:
        raise AgentKilled("Killed by Haltwatch")

    monkeypatch.setattr(g._approvals, "run", killed)
    monkeypatch.setattr(g._approvals, "arun", akilled)
    with pytest.raises(AgentKilled):
        g.tool_rule("send_email", TRACE, "fp", dict)
    with pytest.raises(AgentKilled):
        asyncio.run(g.atool_rule("send_email", TRACE, "fp", dict))


def test_remaining_usd_falls_as_the_run_spends(server: FakeServer, controller: Controller) -> None:
    server.set(lease_remaining_usd="0.50", lease_amount_usd="1")
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    assert g.remaining_usd(TRACE) == Decimal("0.50")
    g.after_model(TRACE, "gpt-4o", 40_000, 0, 0)  # 40,000 x $2.5 per million = $0.10
    assert g.remaining_usd(TRACE) == Decimal("0.40")
    g.after_model(TRACE, "gpt-4o", 400_000, 0, 0)  # $1.00: past the budget, floored
    assert g.remaining_usd(TRACE) == Decimal(0)


def test_remaining_after_a_renewal_uses_the_newest_lease(
    server: FakeServer, controller: Controller
) -> None:
    server.set(lease_remaining_usd="0.50")  # the $0.01 lease renews after the first call
    g = gate(controller)
    g.check("model", TRACE, "gpt-4o")
    g.after_model(TRACE, "gpt-4o", 40_000, 0, 0)  # $0.10
    server.set(lease_remaining_usd="0.40")  # the server counted the reported $0.10
    assert g.check("model", TRACE, "gpt-4o") == "lease-2"
    assert g.remaining_usd(TRACE) == Decimal("0.40")


def test_remaining_is_none_without_a_lease_or_budget(
    server: FakeServer, controller: Controller
) -> None:
    g = gate(controller)
    assert g.remaining_usd(TRACE) is None  # no lease
    g.check("model", TRACE, "gpt-4o")
    assert g.remaining_usd(TRACE) is None  # the server sent no remaining budget
    g.end_run(TRACE)
    assert g.remaining_usd(TRACE) is None


def test_after_model_charges_cache_writes(server: FakeServer, controller: Controller) -> None:
    server.set(lease_amount_usd="1")
    g = gate(controller)
    g.check("model", TRACE, "claude-haiku-5-5")
    g.after_model(TRACE, "claude-haiku-5-5", 1000, 100, 300, cache_write=200)
    # 500 x 0.1 + 300 x 0.01 + 200 x 0.125 + 100 x 0.5, per million
    assert g._leases[TRACE].consumed_usd == Decimal("0.000128")
