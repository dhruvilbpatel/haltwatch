import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable

from haltwatch_server.live.hub import ChangeHub
from haltwatch_server.live.stream import StreamTiming, event_stream

Check = Callable[[], Awaitable[bool]]

WS = str(uuid.UUID("0190a000-0000-7000-8000-000000000001"))
FAST = StreamTiming(coalesce=0.05, ping=0.2, recheck=3600)


def payload(agent: str) -> str:
    return json.dumps({"w": WS, "a": [agent], "r": []})


async def allowed() -> bool:
    return True


async def connected() -> bool:
    return False


def open_stream(
    hub: ChangeHub,
    timing: StreamTiming = FAST,
    still_allowed: Check = allowed,
    is_disconnected: Check = connected,
) -> AsyncGenerator[str, None]:
    subscription = hub.subscribe(WS, "u1")
    return event_stream(
        subscription,
        still_allowed=still_allowed,
        is_disconnected=is_disconnected,
        timing=timing,
    )


async def next_chunk(stream: AsyncGenerator[str, None], timeout: float = 2.0) -> str:  # noqa: ASYNC109
    return await asyncio.wait_for(anext(stream), timeout)


async def test_starts_with_the_retry_hint() -> None:
    stream = open_stream(ChangeHub(None))
    assert await next_chunk(stream) == "retry: 3000\n\n"
    await stream.aclose()


async def test_signals_close_together_become_one_event() -> None:
    hub = ChangeHub(None)
    stream = open_stream(hub)
    await next_chunk(stream)
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    hub.dispatch(payload(first))
    first_event = await next_chunk(stream)  # the first event goes out at once
    assert first in first_event
    hub.dispatch(payload(first))
    hub.dispatch(payload(second))
    merged = await next_chunk(stream)  # held for the rest of the coalesce window
    data = json.loads(merged.split("data: ", 1)[1])
    assert sorted(data["agents"]) == sorted({first, second})
    await stream.aclose()


async def test_idle_streams_get_a_ping() -> None:
    stream = open_stream(ChangeHub(None))
    await next_chunk(stream)
    assert await next_chunk(stream, timeout=1) == ": ping\n\n"
    await stream.aclose()


async def test_resync_is_sent_as_its_own_event() -> None:
    hub = ChangeHub(None)
    stream = open_stream(hub)
    await next_chunk(stream)
    hub.dispatch(payload(str(uuid.uuid4())))
    hub.broadcast_resync()
    chunk = await next_chunk(stream)
    assert chunk == "event: resync\ndata: {}\n\n"
    await stream.aclose()


async def test_the_stream_ends_when_access_is_gone_and_frees_its_slot() -> None:
    hub = ChangeHub(None, max_streams_per_user=1)
    checks = 0

    async def revoked() -> bool:
        nonlocal checks
        checks += 1
        return False

    timing = StreamTiming(coalesce=0.05, ping=5, recheck=0.1)
    stream = open_stream(hub, timing, still_allowed=revoked)
    chunks = [chunk async for chunk in stream]
    assert chunks == ["retry: 3000\n\n"]
    assert checks == 1
    hub.subscribe(WS, "u1")  # the slot was released


async def test_the_stream_ends_when_the_client_is_gone() -> None:
    hub = ChangeHub(None, max_streams_per_user=1)

    async def gone() -> bool:
        return True

    stream = open_stream(hub, is_disconnected=gone)
    chunks = [chunk async for chunk in stream]
    assert chunks == ["retry: 3000\n\n"]
    hub.subscribe(WS, "u1")  # the slot was released


async def test_a_budgets_only_signal_reaches_the_stream() -> None:
    hub = ChangeHub(None)
    stream = open_stream(hub)
    await next_chunk(stream)
    hub.dispatch(json.dumps({"w": WS, "a": [], "r": [], "b": True}))
    event = await next_chunk(stream)
    assert event.startswith("event: changes")
    data = json.loads(event.split("data: ", 1)[1])
    assert data["budgets"] is True
    assert not data["agents"]
    assert not data["runs"]
    await stream.aclose()


async def test_an_incidents_only_signal_reaches_the_stream() -> None:
    hub = ChangeHub(None)
    stream = open_stream(hub)
    await next_chunk(stream)
    incident = str(uuid.uuid4())
    hub.dispatch(json.dumps({"w": WS, "a": [], "r": [], "i": [incident]}))
    event = await next_chunk(stream)
    assert event.startswith("event: changes")
    data = json.loads(event.split("data: ", 1)[1])
    assert data["incidents"] == [incident]
    assert not data["agents"]
    assert not data["runs"]
    await stream.aclose()
