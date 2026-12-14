import atexit
import logging
import os
import signal
import sys
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from haltwatch import exporter as exporter_module
from haltwatch.config import Config
from haltwatch.control import Controller, ControlState
from haltwatch.exporter import Exporter
from sdk_fakes import FakeServer


def controller(
    server: FakeServer, *, agent: str | None = "agent-1", clock: object = None
) -> Controller:
    kwargs = {"poll_interval": 0.02, "hold_poll_interval": 0.01}
    if clock is not None:
        kwargs["clock"] = clock  # type: ignore[assignment]
    return Controller(server, lambda: agent, **kwargs)  # type: ignore[arg-type]


def wait_until(condition: object, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():  # type: ignore[operator]
            return
        time.sleep(0.005)
    raise AssertionError("condition never became true")


def test_parse_state() -> None:
    state = ControlState.parse(
        {"status": "paused", "cause": "budget", "failure_mode": "fail_closed"}
    )
    assert state is not None and (state.status, state.cause, state.failure_mode) == (
        "paused",
        "budget",
        "fail_closed",
    )
    assert ControlState.parse({"status": "weird"}) is None
    assert ControlState.parse("nope") is None


def test_poll_applies_state_and_acks_a_new_command_at_once() -> None:
    server = FakeServer()
    server.set(status="paused", latest_command_id="cmd-1")
    control = controller(server)
    assert control.poll_once()
    assert control.contacted and control.state.status == "paused"
    bodies = server.bodies("/v1/control")
    assert bodies[0] == {"agent_id": "agent-1", "ack": None}
    assert bodies[1] == {"agent_id": "agent-1", "ack": "cmd-1"}  # acknowledged right away
    control.poll_once()
    assert server.bodies("/v1/control")[-1]["ack"] == "cmd-1"


def test_no_agent_id_means_no_request() -> None:
    server = FakeServer()
    assert not controller(server, agent=None).poll_once()
    assert server.paths() == []


def test_401_disables_control() -> None:
    server = FakeServer()
    server.set(unauthorized=True)
    control = controller(server)
    assert not control.poll_once()
    assert control.disabled


def test_stale_after_fifteen_seconds_without_contact() -> None:
    now = [100.0]
    server = FakeServer()
    control = controller(server, clock=lambda: now[0])
    assert control.stale()  # never contacted
    control.poll_once()
    assert not control.stale()
    now[0] += 16
    assert control.stale()


def test_thread_polls_and_sends_releases() -> None:
    server = FakeServer()
    control = controller(server)
    control.start()
    try:
        assert control.wait_first_contact(2.0)
        control.queue_release("lease-7", Decimal("0.0042"))
        wait_until(lambda: server.bodies("/v1/control/release"))
        assert server.bodies("/v1/control/release")[0] == {
            "lease_id": "lease-7",
            "reported_consumed_usd": "0.0042",
            "reason": "run_ended",
        }
        server.set(status="killed")
        wait_until(lambda: control.state.status == "killed")
    finally:
        control.stop()


def test_a_command_seen_in_a_lease_reply_is_acknowledged_on_stop() -> None:
    server = FakeServer()
    control = controller(server)
    server.set(status="killed", latest_command_id="cmd-9", deny={"reason": "killed"})
    control.request_lease({"trace_id": "t" * 32, "models": []})
    control.stop()  # never started: stop still sends the acknowledgement
    assert server.bodies("/v1/control")[-1] == {
        "agent_id": "agent-1",
        "ack": "cmd-9",
        "shutdown": True,
    }


def test_stop_sends_a_shutdown_poll_after_contact() -> None:
    server = FakeServer()
    control = controller(server)
    assert control.poll_once()
    control.stop()
    bodies = server.bodies("/v1/control")
    assert bodies[0] == {"agent_id": "agent-1", "ack": None}
    assert bodies[-1] == {"agent_id": "agent-1", "ack": None, "shutdown": True}


def test_an_unclean_stop_still_polls_but_does_not_say_shutdown() -> None:
    server = FakeServer()
    control = controller(server)
    assert control.poll_once()
    control.stop(clean=False)
    assert server.bodies("/v1/control")[-1] == {"agent_id": "agent-1", "ack": None}


def test_an_uncaught_exception_marks_the_exit_unclean(monkeypatch: pytest.MonkeyPatch) -> None:
    from haltwatch import api

    seen: list[type[BaseException]] = []
    monkeypatch.setattr(sys, "excepthook", lambda kind, *_: seen.append(kind))
    monkeypatch.setattr(api, "_hooks_installed", False)
    monkeypatch.setattr(api, "_crashed", False)
    monkeypatch.setattr(atexit, "register", lambda _fn: None)
    monkeypatch.setattr(os, "register_at_fork", lambda **_kw: None, raising=False)  # not on Windows
    monkeypatch.setattr(api, "_install_sigterm_exit", lambda: None)
    api._install_process_hooks()
    sys.excepthook(ValueError, ValueError("boom"), None)
    assert api._crashed and seen == [ValueError]
    server = FakeServer()
    control = controller(server)
    assert control.poll_once()
    monkeypatch.setattr(api, "_controller", control)
    api.shutdown()
    assert "shutdown" not in server.bodies("/v1/control")[-1]


def test_ctrl_c_is_a_clean_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from haltwatch import api

    seen: list[type[BaseException]] = []
    monkeypatch.setattr(sys, "excepthook", lambda kind, *_: seen.append(kind))
    monkeypatch.setattr(api, "_hooks_installed", False)
    monkeypatch.setattr(api, "_crashed", False)
    monkeypatch.setattr(atexit, "register", lambda _fn: None)
    monkeypatch.setattr(os, "register_at_fork", lambda **_kw: None, raising=False)  # not on Windows
    monkeypatch.setattr(api, "_install_sigterm_exit", lambda: None)
    api._install_process_hooks()
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert not api._crashed and seen == [KeyboardInterrupt]
    server = FakeServer()
    control = controller(server)
    assert control.poll_once()
    monkeypatch.setattr(api, "_controller", control)
    api.shutdown()
    assert server.bodies("/v1/control")[-1].get("shutdown") is True


def test_a_crash_inside_try_finally_shutdown_is_unclean(monkeypatch: pytest.MonkeyPatch) -> None:
    from haltwatch import api

    monkeypatch.setattr(api, "_crashed", False)
    server = FakeServer()
    control = controller(server)
    assert control.poll_once()
    monkeypatch.setattr(api, "_controller", control)
    with pytest.raises(ValueError):
        try:
            raise ValueError("boom")
        finally:
            api.shutdown()  # runs before sys.excepthook would see the crash
    assert "shutdown" not in server.bodies("/v1/control")[-1]


def test_shutdown_inside_ctrl_c_or_exit_stays_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    from haltwatch import api

    monkeypatch.setattr(api, "_crashed", False)
    for error in (KeyboardInterrupt(), SystemExit(0)):
        server = FakeServer()
        control = controller(server)
        assert control.poll_once()
        monkeypatch.setattr(api, "_controller", control)
        with pytest.raises(type(error)):
            try:
                raise error
            finally:
                api.shutdown()
        assert server.bodies("/v1/control")[-1].get("shutdown") is True


def test_sigterm_becomes_a_clean_exit_only_over_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from haltwatch import api

    installed: list[object] = []
    monkeypatch.setattr(signal, "signal", lambda _sig, handler: installed.append(handler))
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_DFL)
    api._install_sigterm_exit()
    assert installed == [api._exit_on_sigterm]
    with pytest.raises(SystemExit) as exit_info:
        api._exit_on_sigterm(signal.SIGTERM, None)
    assert exit_info.value.code == 143

    installed.clear()
    monkeypatch.setattr(signal, "getsignal", lambda _sig: lambda *_a: None)  # the agent's own
    api._install_sigterm_exit()
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_IGN)
    api._install_sigterm_exit()
    assert installed == []


def test_sigterm_is_left_alone_off_the_main_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from haltwatch import api

    installed: list[object] = []
    monkeypatch.setattr(signal, "signal", lambda _sig, handler: installed.append(handler))
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_DFL)
    worker = threading.Thread(target=api._install_sigterm_exit)
    worker.start()
    worker.join()
    assert installed == []


def test_stop_without_contact_sends_nothing() -> None:
    server = FakeServer()
    control = controller(server)
    control.stop()
    assert server.bodies("/v1/control") == []


def test_request_lease_applies_the_control_state() -> None:
    server = FakeServer()
    server.set(status="paused", deny={"reason": "paused"})
    control = controller(server)
    data = control.request_lease({"trace_id": "t" * 32, "models": []})
    assert data is not None and data["verdict"] == "deny"
    assert control.state.status == "paused"
    server.set(down=True)
    assert control.request_lease({"trace_id": "t" * 32, "models": []}) is None


def throttled(server: FakeServer, now: list[float], **options: float) -> Controller:
    return Controller(server, lambda: "agent-1", clock=lambda: now[0], **options)  # type: ignore[arg-type]


def test_503_honours_retry_after_for_every_control_call() -> None:
    now = [100.0]
    server = FakeServer()
    server.set(busy=503, retry_after="2")
    control = throttled(server, now)
    assert not control.poll_once()
    assert len(server.paths()) == 1
    now[0] += 1.9
    assert not control.poll_once()  # still backing off: no request at all
    assert control.request_lease({"trace_id": "t" * 32, "models": []}) is None
    assert len(server.paths()) == 1
    server.set(busy=None)
    now[0] += 0.2
    assert control.poll_once()
    assert server.paths() == ["/v1/control", "/v1/control"]


def test_429_without_retry_after_backs_off_exponentially_up_to_a_cap() -> None:
    now = [0.0]
    server = FakeServer()
    server.set(busy=429)
    control = throttled(server, now, min_backoff=1.0, max_backoff=8.0)

    def attempts_after(seconds: float) -> int:
        now[0] += seconds
        before = len(server.paths())
        control.poll_once()
        return len(server.paths()) - before

    assert attempts_after(0) == 1  # backoff 1 s
    assert attempts_after(0.9) == 0
    assert attempts_after(0.2) == 1  # backoff 2 s
    assert attempts_after(1.9) == 0
    assert attempts_after(0.2) == 1  # backoff 4 s
    assert attempts_after(4.1) == 1  # backoff 8 s
    assert attempts_after(8.1) == 1  # still 8 s: capped
    assert attempts_after(7.9) == 0
    server.set(busy=None)
    assert attempts_after(0.2) == 1  # success resets the backoff
    server.set(busy=429)
    assert attempts_after(0) == 1
    assert attempts_after(1.1) == 1  # back to 1 s


def test_a_huge_retry_after_is_capped() -> None:
    now = [0.0]
    server = FakeServer()
    server.set(busy=503, retry_after="3600")
    control = throttled(server, now, max_backoff=60.0)
    control.poll_once()
    server.set(busy=None)
    now[0] += 60.1
    assert control.poll_once()


def test_the_thread_does_not_hammer_a_busy_server_and_keeps_releases() -> None:
    server = FakeServer()
    server.set(busy=503)
    control = Controller(
        server, lambda: "agent-1", poll_interval=0.01, hold_poll_interval=0.01, min_backoff=0.3
    )
    control.start()
    try:
        wait_until(lambda: server.paths())
        control.queue_release("lease-7", Decimal("0.0042"))
        time.sleep(0.15)
        assert server.paths() == ["/v1/control"]  # one attempt, then it waits out the backoff
        server.set(busy=None)
        wait_until(lambda: server.bodies("/v1/control/release"))
        assert control.wait_first_contact(2.0)
    finally:
        control.stop()


def test_lease_models_are_capped_at_twenty() -> None:
    server = FakeServer()
    control = controller(server)
    models = [f"m{i}" for i in range(25)]
    control.request_lease({"trace_id": "t" * 32, "models": ["m0", *models]})
    assert server.bodies("/v1/control/lease")[0]["models"] == models[:20]


def wired(server: FakeServer) -> tuple[Controller, Exporter]:
    exporter = Exporter(Config("bot", "http://haltwatch.test", "hwk_key"), server)
    control = Controller(
        server,
        exporter.ensure_registered,
        poll_interval=0.01,
        hold_poll_interval=0.01,
        on_unauthorized=exporter.disable,
    )
    return control, exporter


def test_401_on_a_lease_stops_the_controller_and_the_exporter(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = FakeServer()
    control, exporter = wired(server)
    assert exporter.ensure_registered() == "agent-1"
    server.set(unauthorized=True)
    with caplog.at_level(logging.ERROR, logger="haltwatch"):
        assert control.request_lease({"trace_id": "t" * 32, "models": []}) is None
        assert control.disabled and exporter.disabled
        assert not control.poll_once()
        assert control.request_lease({"trace_id": "t" * 32, "models": []}) is None
    assert len(server.bodies("/v1/control/lease")) == 1
    assert server.bodies("/v1/control") == []
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1


def test_401_on_a_poll_or_release_ends_the_thread_and_the_exporter() -> None:
    server = FakeServer()
    control, exporter = wired(server)
    control.start()
    try:
        assert control.wait_first_contact(2.0)
        server.set(unauthorized=True)
        control.queue_release("lease-1", Decimal("0"))
        wait_until(lambda: not control.is_alive)
        assert control.disabled and exporter.disabled
        count = len(server.paths())
        time.sleep(0.05)
        assert len(server.paths()) == count  # nothing more is sent
    finally:
        control.stop()


def test_a_failed_registration_backs_off_lease_requests_and_polls() -> None:
    server = FakeServer()
    server.set(busy=503, retry_after="2")
    control, exporter = wired(server)
    for _ in range(5):
        assert control.request_lease({"trace_id": "t" * 32, "models": []}) is None
        assert not control.poll_once()
    assert server.paths() == ["/v1/agents"]  # one attempt, then Retry-After is honoured
    assert exporter._last_reply is None  # the exporter thread's backoff hint is untouched


def test_registration_backs_off_exponentially_without_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fake clock: a real sleep is flaky where time.monotonic ticks every 15.6 ms (Windows).
    now = [100.0]
    monkeypatch.setattr(exporter_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
    server = FakeServer()
    server.set(down=True)
    exporter = Exporter(Config("bot", "http://haltwatch.test", "hwk_key"), server, min_backoff=0.05)
    assert exporter.ensure_registered() is None
    assert exporter.ensure_registered() is None
    assert server.paths() == ["/v1/agents"]
    now[0] += 0.049
    assert exporter.ensure_registered() is None  # still backing off
    assert server.paths() == ["/v1/agents"]
    now[0] += 0.002
    server.set(down=False)
    assert exporter.ensure_registered() == "agent-1"
    assert server.paths() == ["/v1/agents", "/v1/agents"]


def test_a_control_backoff_does_not_even_ask_for_the_agent_id() -> None:
    now = [0.0]
    asked: list[int] = []
    server = FakeServer()

    def agent_id() -> str:
        asked.append(1)
        return "agent-1"

    control = Controller(server, agent_id, clock=lambda: now[0])
    server.set(busy=503, retry_after="2")
    control.poll_once()
    assert len(asked) == 1
    control.poll_once()
    control.request_lease({"trace_id": "t" * 32, "models": []})
    assert len(asked) == 1


def test_lease_models_drop_names_the_server_would_refuse() -> None:
    server = FakeServer()
    control = controller(server)
    control.request_lease({"trace_id": "t" * 32, "models": [" ", "x" * 201, " gpt-4o ", "gpt-4o"]})
    assert server.bodies("/v1/control/lease")[0]["models"] == ["gpt-4o"]
