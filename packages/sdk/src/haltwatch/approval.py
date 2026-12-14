"""Asking a human: create a request, poll it every 2 s, give up at a local
deadline. Never raises; the gate turns the outcome into an exception."""

import asyncio
import json
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from haltwatch.control import Controller
from haltwatch.transport import Reply

UNREACHABLE = "Haltwatch can't be reached; tools that need approval are denied"
TIMED_OUT = "No answer from Haltwatch before the approval timed out; denied"
RULES_UNKNOWN = "Haltwatch can't be reached and this agent's tool rules aren't loaded yet"
KILLED_REASON = "Denied: the agent was killed"  # the server's reason, as in the SDK-local kill
FINAL = frozenset({"approved", "denied", "expired"})
BUSY = frozenset({429, 503})
MAX_RETRY_WAIT = 5.0
MAX_EXPIRES_IN = 3600.0  # the longest rule timeout (60 min); bounds a bad reply's wait
ASYNC_STEP = 0.25  # how often an async wait looks for a kill


@dataclass(frozen=True)
class Outcome:
    status: Literal["approved", "denied", "expired", "unreachable"]
    request_id: str | None
    reason: str | None
    wait_ms: int
    killed: bool = False  # denied because the agent was killed (here or on the server)


def _retry_after(reply: Reply, default: float, floor: float) -> float:
    """The reply's Retry-After in seconds, never below `floor`; `default` if it's missing
    or not a finite number."""
    try:
        value = float(reply.header("retry-after") or default)
    except ValueError:
        value = default
    return max(floor, value if math.isfinite(value) else default)


def _data(reply: Reply | None) -> dict[str, Any] | None:
    if reply is None or not 200 <= reply.status < 300:
        return None
    try:
        data = reply.json()
    except (ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("status"), str) else None


class ApprovalFlow:
    def __init__(
        self,
        controller: Controller,
        *,
        poll: float = 2.0,
        grace: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._controller = controller
        self._poll = poll
        self._min_pause = poll / 4  # a busy answer's Retry-After never polls faster than this
        self._grace = grace
        self._clock = clock

    # --- shared ---------------------------------------------------------------------

    def _body(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        agent_id = self._controller.agent_id()
        if not agent_id:
            return None
        return {"agent_id": agent_id, "call_key": str(uuid.uuid4()), **payload}

    def _note_version(self, data: dict[str, Any]) -> None:
        version = data.get("rules_version")
        rules = self._controller.rules
        if isinstance(version, int) and (rules is None or version > rules.version):
            self._controller.request_rules_refresh()

    def _final(self, data: dict[str, Any], started: float) -> Outcome | None:
        self._note_version(data)
        status = data["status"]
        if status not in FINAL:
            return None
        reason = str(data["reason"]) if data.get("reason") else None
        return Outcome(
            status,
            str(data["id"]) if data.get("id") else None,
            reason,
            int((self._clock() - started) * 1000),
            killed=status == "denied" and reason == KILLED_REASON,
        )

    def _unreachable(self, started: float, request_id: str | None, reason: str) -> Outcome:
        return Outcome("unreachable", request_id, reason, int((self._clock() - started) * 1000))

    def _deadline(self, data: dict[str, Any]) -> float:
        """Measured from the create's reply, however long the create took."""
        expires = data.get("expires_in_s")
        seconds = float(expires) if isinstance(expires, (int, float)) else 0.0
        if not math.isfinite(seconds):
            seconds = 0.0
        return self._clock() + min(max(0.0, seconds), MAX_EXPIRES_IN) + self._grace

    def _stopped(self) -> bool:
        """Killed (the wait ends with AgentKilled) or disabled by a 401 (no answer can come)."""
        return self._controller.disabled or self._controller.state.status == "killed"

    def _stop_outcome(self, started: float, request_id: str) -> Outcome:
        if self._controller.state.status == "killed":
            wait_ms = int((self._clock() - started) * 1000)
            return Outcome("denied", request_id, KILLED_REASON, wait_ms, killed=True)
        return self._unreachable(started, request_id, UNREACHABLE)

    def _start(self, data: dict[str, Any] | None, started: float) -> Outcome | tuple[str, float]:
        """The create's reply: a final outcome, or the pending request's ID and the local
        deadline for its answer."""
        if data is None or (data["status"] not in FINAL and not data.get("id")):
            return self._unreachable(started, None, UNREACHABLE)
        done = self._final(data, started)
        return done if done is not None else (str(data["id"]), self._deadline(data))

    # --- sync -----------------------------------------------------------------------

    def _create(self, body: dict[str, Any]) -> dict[str, Any] | None:
        reply = self._controller.call("/v1/control/approvals", body)
        if reply is not None and reply.status in BUSY:
            time.sleep(min(MAX_RETRY_WAIT, _retry_after(reply, 1.0, self._min_pause)))
            reply = self._controller.call("/v1/control/approvals", body)  # same call_key
        return _data(reply)

    def _wait(self, until: float) -> bool:
        """Sleep on the controller's condition until `until`, waking at once on a kill.
        True if the wait was cut short by a kill or a 401."""
        while not self._stopped():
            left = until - self._clock()
            if left <= 0:
                return False
            self._controller.wait_for_change(left)
        return True

    def run(self, payload: dict[str, Any]) -> Outcome:
        started = self._clock()
        body = self._body(payload)
        if body is None:
            return self._unreachable(started, None, UNREACHABLE)
        start = self._start(self._create(body), started)
        if isinstance(start, Outcome):
            return start
        request_id, deadline = start
        path, poll_body = f"/v1/control/approvals/{request_id}", {"agent_id": body["agent_id"]}
        pause = self._poll
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return self._unreachable(started, request_id, TIMED_OUT)
            if self._wait(self._clock() + min(remaining, pause)):
                return self._stop_outcome(started, request_id)
            reply = self._controller.call(path, poll_body)
            pause = self._poll
            if reply is not None and reply.status in BUSY:
                pause = _retry_after(reply, self._poll, self._min_pause)
                continue
            polled = _data(reply)
            if polled is not None and (done := self._final(polled, started)) is not None:
                return done

    # --- async ----------------------------------------------------------------------

    async def _await(self, until: float) -> bool:
        while not self._stopped():
            left = until - self._clock()
            if left <= 0:
                return False
            await asyncio.sleep(min(left, ASYNC_STEP))
        return True

    async def arun(self, payload: dict[str, Any]) -> Outcome:
        started = self._clock()
        body = await asyncio.to_thread(self._body, payload)
        if body is None:
            return self._unreachable(started, None, UNREACHABLE)
        start = self._start(await asyncio.to_thread(self._create, body), started)
        if isinstance(start, Outcome):
            return start
        request_id, deadline = start
        path, poll_body = f"/v1/control/approvals/{request_id}", {"agent_id": body["agent_id"]}
        pause = self._poll
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return self._unreachable(started, request_id, TIMED_OUT)
            if await self._await(self._clock() + min(remaining, pause)):
                return self._stop_outcome(started, request_id)
            reply = await asyncio.to_thread(self._controller.call, path, poll_body)
            pause = self._poll
            if reply is not None and reply.status in BUSY:
                pause = _retry_after(reply, self._poll, self._min_pause)
                continue
            polled = _data(reply)
            if polled is not None and (done := self._final(polled, started)) is not None:
                return done
