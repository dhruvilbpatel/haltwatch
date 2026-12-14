"""The body of one SSE stream: coalesced change events, pings and periodic access checks."""

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass

from haltwatch_server.live.hub import Subscription
from haltwatch_server.live.signals import format_event, merge

RETRY_MS = 3000


@dataclass(frozen=True)
class StreamTiming:
    coalesce: float = 1.0  # at most one event per this many seconds
    ping: float = 15.0  # a comment after this much silence keeps proxies from closing
    recheck: float = 60.0  # how often the session and membership are checked again


async def event_stream(
    subscription: Subscription,
    *,
    still_allowed: Callable[[], Awaitable[bool]],
    is_disconnected: Callable[[], Awaitable[bool]],
    timing: StreamTiming,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncGenerator[str, None]:
    try:
        yield f"retry: {RETRY_MS}\n\n"
        last_write = last_check = clock()
        last_event = float("-inf")
        while True:
            if clock() - last_check >= timing.recheck:
                if not await still_allowed():
                    return
                last_check = clock()
            if await is_disconnected():
                return
            now = clock()
            wait = min(timing.ping - (now - last_write), timing.recheck - (now - last_check))
            signal = await subscription.get(wait)
            if signal is None:
                if clock() - last_write >= timing.ping:
                    yield ": ping\n\n"
                    last_write = clock()
                continue
            hold = timing.coalesce - (clock() - last_event)
            if hold > 0:
                await asyncio.sleep(hold)
            merged = merge([signal, *subscription.drain()])
            if not (
                merged.resync
                or merged.all
                or merged.agents
                or merged.runs
                or merged.incidents
                or merged.approvals
                or merged.budgets
            ):
                continue  # an empty merge must never become an event
            yield format_event(merged)
            last_event = last_write = clock()
    finally:
        subscription.close()
