import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from haltwatch_server.live import hub as hub_module
from haltwatch_server.live.hub import ChangeHub, TooManyStreams
from haltwatch_server.live.signals import CHANNEL, RESYNC, Signal

WS = str(uuid.UUID("0190a000-0000-7000-8000-000000000001"))
OTHER_WS = str(uuid.UUID("0190a000-0000-7000-8000-000000000002"))


def payload(workspace: str, agent: str) -> str:
    return json.dumps({"w": workspace, "a": [agent], "r": []})


async def wait_until(
    condition: Callable[[], bool],
    timeout: float = 5.0,  # noqa: ASYNC109
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.02)


# --- in-process fan-out (no database) -------------------------------------------------


async def test_dispatch_reaches_only_that_workspaces_subscribers() -> None:
    hub = ChangeHub(None)
    mine, theirs = hub.subscribe(WS, "u1"), hub.subscribe(OTHER_WS, "u2")
    agent = str(uuid.uuid4())
    hub.dispatch(payload(WS, agent))
    assert await mine.get(1) == Signal(agents=frozenset({agent}))
    assert await theirs.get(0) is None


async def test_bad_payloads_are_dropped() -> None:
    hub = ChangeHub(None)
    sub = hub.subscribe(WS, "u1")
    hub.dispatch("garbage")
    assert await sub.get(0) is None


async def test_a_full_queue_drops_the_oldest_signal() -> None:
    hub = ChangeHub(None, queue_size=2)
    sub = hub.subscribe(WS, "u1")
    agents = [str(uuid.uuid4()) for _ in range(3)]
    for agent in agents:
        hub.dispatch(payload(WS, agent))
    assert sub.dropped == 1
    assert [next(iter(s.agents)) for s in sub.drain()] == agents[1:]


async def test_streams_per_user_are_capped_and_released() -> None:
    hub = ChangeHub(None, max_streams_per_user=2)
    first = hub.subscribe(WS, "u1")
    hub.subscribe(OTHER_WS, "u1")
    with pytest.raises(TooManyStreams):
        hub.subscribe(WS, "u1")
    hub.subscribe(WS, "u2")  # other users are unaffected
    first.close()
    first.close()  # idempotent: releases one slot, not two
    hub.subscribe(WS, "u1")
    with pytest.raises(TooManyStreams):
        hub.subscribe(WS, "u1")


async def test_closed_subscriptions_stop_receiving() -> None:
    hub = ChangeHub(None)
    sub = hub.subscribe(WS, "u1")
    sub.close()
    hub.dispatch(payload(WS, str(uuid.uuid4())))
    assert await sub.get(0) is None


async def test_broadcast_resync_reaches_everyone() -> None:
    hub = ChangeHub(None)
    subs = [hub.subscribe(WS, "u1"), hub.subscribe(OTHER_WS, "u2")]
    hub.broadcast_resync()
    for sub in subs:
        assert await sub.get(1) == RESYNC


async def test_get_returns_a_waiting_signal_even_with_zero_timeout() -> None:
    hub = ChangeHub(None)
    sub = hub.subscribe(WS, "u1")
    hub.broadcast_resync()
    assert await sub.get(0) == RESYNC


# --- against Postgres -----------------------------------------------------------------


@pytest.fixture
async def hub(test_database_url: str) -> AsyncIterator[ChangeHub]:
    name = f"haltwatch-live-test-{uuid.uuid4().hex[:8]}"
    live = ChangeHub.for_database(
        test_database_url, application_name=name, backoff_initial=0.05, health_interval=0.1
    )
    live.test_application_name = name  # type: ignore[attr-defined]
    await live.start()
    await wait_until(lambda: live.connected)
    yield live
    await live.stop()


async def notify(engine: AsyncEngine, body: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT pg_notify(:channel, :body)"), {"channel": CHANNEL, "body": body}
        )


async def test_committed_notifications_reach_subscribers(
    hub: ChangeHub, engine: AsyncEngine
) -> None:
    sub = hub.subscribe(WS, "u1")
    agent = str(uuid.uuid4())
    await notify(engine, payload(WS, agent))
    assert await sub.get(5) == Signal(agents=frozenset({agent}))


async def test_a_killed_connection_reconnects_and_sends_resync(
    hub: ChangeHub, engine: AsyncEngine
) -> None:
    sub = hub.subscribe(WS, "u1")
    name = hub.test_application_name  # type: ignore[attr-defined]
    async with engine.begin() as conn:
        killed = await conn.scalar(
            text(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                "WHERE application_name = :name"
            ),
            {"name": name},
        )
    assert killed == 1
    assert await sub.get(5) == RESYNC
    await wait_until(lambda: hub.connected)
    agent = str(uuid.uuid4())
    await notify(engine, payload(WS, agent))
    assert await sub.get(5) == Signal(agents=frozenset({agent}))


async def test_an_unreachable_database_keeps_retrying_quietly() -> None:
    attempts = 0

    async def refuse() -> None:
        nonlocal attempts
        attempts += 1
        raise OSError("connection refused")

    hub = ChangeHub(refuse, backoff_initial=0.01, backoff_max=0.02)
    await hub.start()
    await wait_until(lambda: attempts >= 3)
    assert hub.connected is False
    await hub.stop()


async def test_start_and_stop_without_a_database_are_no_ops() -> None:
    hub = ChangeHub(None)
    await hub.start()
    await hub.stop()
    assert hub.connected is False


async def test_empty_signals_are_not_delivered() -> None:
    hub = ChangeHub(None)
    sub = hub.subscribe(WS, "u1")
    hub.dispatch(json.dumps({"w": WS, "a": [], "r": []}))
    assert await sub.get(0) is None


class StubConnection:
    """A connection whose health check hangs and whose termination listener never fires."""

    def __init__(self) -> None:
        self.closed = False

    def add_termination_listener(self, _callback: Callable[..., None]) -> None:
        pass

    async def add_listener(self, _channel: str, _callback: Callable[..., None]) -> None:
        pass

    async def fetchval(self, _query: str) -> None:
        await asyncio.sleep(3600)

    async def close(self) -> None:
        self.closed = True

    def terminate(self) -> None:
        self.closed = True


async def test_a_hung_health_check_reconnects_resyncs_and_restarts_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connections: list[StubConnection] = []
    attempts = 0
    waits: list[float] = []

    async def recording_back_off(delay: float) -> None:
        waits.append(delay)
        await asyncio.sleep(delay)

    monkeypatch.setattr(hub_module, "_back_off", recording_back_off)

    async def connect() -> StubConnection:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise OSError("refused")  # two failed attempts grow the back-off to 0.2s
        conn = StubConnection()
        connections.append(conn)
        return conn

    hub = ChangeHub(connect, backoff_initial=0.05, backoff_max=1.0, health_interval=0.05)
    sub = hub.subscribe(WS, "u1")
    await hub.start()
    await wait_until(lambda: len(connections) >= 2)
    assert await sub.get(5) == RESYNC
    assert connections[0].closed
    await wait_until(lambda: hub.connected)
    await hub.stop()
    # Session 1 (the third attempt) reached LISTEN, so the wait after it restarted at the
    # minimum rather than continuing from the grown 0.2s.
    assert waits[:3] == [0.05, 0.1, 0.05]


# --- connection arguments and crashes -------------------------------------------------


class RecordingLog:
    """Stands in for the module's structlog logger and keeps what it was asked to log."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Callable[..., None]:
        def emit(event: str, **fields: Any) -> None:
            self.events.append((level, event, fields))

        return emit


async def test_url_query_options_become_connect_arguments_not_server_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_connect(*args: Any, **kwargs: Any) -> str:
        seen["args"], seen["kwargs"] = args, kwargs
        return "connection"

    monkeypatch.setattr(asyncpg, "connect", fake_connect)
    hub = ChangeHub.for_database(
        "postgresql+asyncpg://app:secret@db.example:5433/haltwatch?ssl=require",
        application_name="live-x",
    )
    assert hub._connect is not None
    assert await hub._connect() == "connection"
    kwargs = seen["kwargs"]
    assert not any("ssl=require" in str(arg) for arg in seen["args"])
    assert kwargs["ssl"] == "require"
    assert (kwargs["host"], kwargs["port"], kwargs["database"]) == ("db.example", 5433, "haltwatch")
    assert (kwargs["user"], kwargs["password"]) == ("app", "secret")
    assert kwargs["server_settings"] == {"application_name": "live-x"}
    assert kwargs["timeout"] == 10


class CrashingConnection(StubConnection):
    """A connection that can be neither closed nor terminated: the hub's loop dies."""

    async def fetchval(self, _query: str) -> None:
        raise OSError("connection lost")

    async def close(self) -> None:
        raise RuntimeError("close failed")

    def terminate(self) -> None:
        raise RuntimeError("terminate failed")


async def test_a_crashed_hub_is_logged_and_stop_does_not_reraise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded = RecordingLog()
    monkeypatch.setattr(hub_module, "log", recorded)

    async def connect() -> CrashingConnection:
        return CrashingConnection()

    hub = ChangeHub(connect, backoff_initial=0.01, health_interval=0.01)
    await hub.start()
    task = hub._task
    assert task is not None
    await wait_until(task.done)
    await asyncio.sleep(0)  # let the done-callback run
    crashes = [e for e in recorded.events if e[1] == "live_hub_crashed"]
    assert len(crashes) == 1 and crashes[0][0] == "error"
    assert crashes[0][2]["error"] == "RuntimeError"
    await hub.stop()  # the old crash is not raised again
