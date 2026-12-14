"""The control thread: polls Haltwatch for pause and kill, acknowledges commands, sends lease
releases, and requests leases for the gate. It never raises."""

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from haltwatch.lease import MAX_LEASE_MODELS
from haltwatch.rules import Rules, parse_rules
from haltwatch.transport import Reply, Transport

log = logging.getLogger("haltwatch")

POLL_INTERVAL = 5.0
HOLD_POLL_INTERVAL = 2.0
FAIL_CLOSED_AFTER = 15.0
MIN_BACKOFF = 1.0
MAX_BACKOFF = 60.0
MAX_MODEL_NAME = 200  # the server's limit on a model name in a lease request
BUSY_STATUSES = frozenset({429, 503})
STATUSES = frozenset({"active", "paused", "killed", "archived"})


@dataclass(frozen=True)
class ControlState:
    status: str = "active"
    cause: str | None = None
    reason: str | None = None
    failure_mode: str = "fail_open"
    latest_command_id: str | None = None
    rules_version: int = 0

    @staticmethod
    def parse(data: Any) -> "ControlState | None":
        if not isinstance(data, dict) or data.get("status") not in STATUSES:
            return None
        failure_mode = data.get("failure_mode")
        version = data.get("rules_version", 0)

        def text(key: str) -> str | None:
            value = data.get(key)
            return str(value) if value is not None else None

        return ControlState(
            status=str(data["status"]),
            cause=text("cause"),
            reason=text("reason"),
            failure_mode="fail_closed" if failure_mode == "fail_closed" else "fail_open",
            latest_command_id=text("latest_command_id"),
            rules_version=version
            if isinstance(version, int) and not isinstance(version, bool)
            else 0,
        )


def _retry_after(reply: Reply) -> float | None:
    value = reply.header("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


def _lease_models(models: Any) -> list[str]:
    """The first MAX_LEASE_MODELS distinct valid names (callers list the most recent first).
    A blank or over-long name would make the server refuse the whole request, so it's dropped."""
    if not isinstance(models, list):
        return []
    names = (str(m).strip() for m in models)
    valid = (n for n in names if 0 < len(n) <= MAX_MODEL_NAME)
    return list(dict.fromkeys(valid))[:MAX_LEASE_MODELS]


class Controller:
    def __init__(
        self,
        transport: Transport,
        agent_id: Callable[[], str | None],
        *,
        poll_interval: float = POLL_INTERVAL,
        hold_poll_interval: float = HOLD_POLL_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        min_backoff: float = MIN_BACKOFF,
        max_backoff: float = MAX_BACKOFF,
        on_unauthorized: Callable[[], None] | None = None,
        failure_mode: str = "fail_open",
    ) -> None:
        """`failure_mode`: the mode assumed until the first successful poll, after which the
        dashboard's mode always applies. Before first contact only the gate's rules step reads
        it (the other fail-closed checks need a contact first)."""
        self._transport = transport
        self._agent_id = agent_id
        self._poll_interval = poll_interval
        self.hold_poll_interval = hold_poll_interval
        self._clock = clock
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self._on_unauthorized = on_unauthorized
        self._cond = threading.Condition()
        self._state = ControlState(failure_mode=failure_mode)
        self._last_contact: float | None = None
        self._contacted = threading.Event()
        self._rules: Rules | None = None
        self._rules_ready = threading.Event()
        self._rules_due = False
        self._acked: str | None = None
        self._ack_due = False  # a command we learned about (poll or lease) isn't acknowledged
        self._holding = 0
        self._stopped = False
        self._disabled = False
        self._backoff = 0.0  # the last backoff delay; 0 after a success
        self._backoff_until: float | None = None  # no control calls before this clock time
        self._releases: deque[tuple[str, Decimal]] = deque()
        self._thread: threading.Thread | None = None

    # --- read by the gate ---------------------------------------------------------------

    @property
    def state(self) -> ControlState:
        with self._cond:
            return self._state

    @property
    def disabled(self) -> bool:
        return self._disabled

    @property
    def contacted(self) -> bool:
        return self._contacted.is_set()

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stale(self) -> bool:
        with self._cond:
            last = self._last_contact
        return last is None or self._clock() - last > FAIL_CLOSED_AFTER

    @property
    def rules(self) -> Rules | None:
        with self._cond:
            return self._rules

    def agent_id(self) -> str | None:
        try:
            return self._agent_id()
        except Exception:
            log.debug("Haltwatch agent registration failed", exc_info=True)
            return None

    def wait_first_contact(self, timeout: float) -> bool:
        """The first control reply, and then the rules it names."""
        deadline = self._clock() + timeout
        if not self._contacted.wait(timeout):
            return False
        self._rules_ready.wait(max(0.0, deadline - self._clock()))
        return True

    def request_rules_refresh(self) -> None:
        """An approval reply named a newer rules version: fetch at the next loop turn."""
        with self._cond:
            self._rules_due = True
            self._cond.notify_all()

    def call(self, path: str, payload: dict[str, Any]) -> Reply | None:
        """A request whose busy answers the caller handles itself (approvals). A 401 still
        disables Haltwatch; any other status is returned as is."""
        if self._disabled:
            return None
        try:
            reply = self._transport.post(path, json.dumps(payload).encode())
        except Exception:
            log.debug("Haltwatch request to %s failed", path, exc_info=True)
            return None
        if reply.status == 401:
            self._disable()
            return None
        return reply

    def wait_for_change(self, timeout: float) -> None:
        with self._cond:
            self._cond.wait(timeout)

    def begin_hold(self) -> None:
        with self._cond:
            self._holding += 1
            self._cond.notify_all()  # poll at the faster pace right away

    def end_hold(self) -> None:
        with self._cond:
            self._holding = max(0, self._holding - 1)

    # --- talking to Haltwatch ------------------------------------------------------------

    def _backing_off(self) -> bool:
        with self._cond:
            until = self._backoff_until
        return until is not None and self._clock() < until

    def _back_off(self, reply: Reply) -> None:
        """A 429 or 503: wait out Retry-After, or an exponential backoff, before any call."""
        delay = _retry_after(reply)
        with self._cond:
            if delay is None:
                self._backoff = min(self._max_backoff, max(self._min_backoff, self._backoff * 2))
                delay = self._backoff
            delay = max(self._min_backoff, min(delay, self._max_backoff))
            self._backoff_until = self._clock() + delay

    def disable(self) -> bool:
        """Stop for good without logging: the exporter was refused and has said why.
        True if this call disabled the controller."""
        with self._cond:
            already = self._disabled
            self._disabled = True
            self._releases.clear()
            self._cond.notify_all()
        return not already

    def _disable(self) -> None:
        """A 401: the key is wrong or revoked. Stop control and the exporter, logging once."""
        if not self.disable():
            return
        log.error("Haltwatch rejected the API key (HTTP 401); Haltwatch is disabled")
        if self._on_unauthorized is not None:
            try:
                self._on_unauthorized()
            except Exception:
                log.debug("stopping the Haltwatch exporter failed", exc_info=True)

    def _post(self, path: str, payload: dict[str, Any], *, final: bool = False) -> Reply | None:
        """None when Haltwatch didn't answer usefully. `final` ignores the backoff: the one
        last attempt made while shutting down."""
        if self._disabled or (not final and self._backing_off()):
            return None
        try:
            reply = self._transport.post(path, json.dumps(payload).encode())
        except Exception:
            log.debug("Haltwatch control request to %s failed", path, exc_info=True)
            return None
        if reply.status == 401:
            self._disable()
            return None
        if reply.status in BUSY_STATUSES:
            self._back_off(reply)
            return None
        if not 200 <= reply.status < 300:
            log.debug("Haltwatch refused a control request to %s (HTTP %s)", path, reply.status)
            return None
        with self._cond:
            self._backoff = 0.0
            self._backoff_until = None
        return reply

    def apply(self, data: Any) -> None:
        state = ControlState.parse(data)
        if state is None:
            return
        with self._cond:
            self._last_contact = self._clock()
            if state != self._state:
                self._state = state
                self._cond.notify_all()
            latest = state.latest_command_id
            if latest is not None and latest != self._acked:
                # Learned from a lease reply too: wake the loop so it acknowledges at once.
                self._ack_due = True
                self._cond.notify_all()
        self._contacted.set()

    def _poll(
        self, agent_id: str, ack: str | None, *, final: bool = False, shutdown: bool = False
    ) -> bool:
        payload: dict[str, Any] = {"agent_id": agent_id, "ack": ack}
        if shutdown:
            payload["shutdown"] = True
        reply = self._post("/v1/control", payload, final=final)
        if reply is None:
            return False
        try:
            self.apply(reply.json())
        except ValueError:
            return False
        if ack is not None:
            with self._cond:
                self._acked = ack
                self._ack_due = self._state.latest_command_id not in (None, ack)
        return True

    def _refresh_rules(self, agent_id: str, *, final: bool) -> None:
        with self._cond:
            wanted = self._state.rules_version
            current = self._rules
            due = self._rules_due
            self._rules_due = False
        if current is not None and current.version == wanted and not due:
            self._rules_ready.set()
            return
        if wanted == 0 and not due:
            with self._cond:
                self._rules = Rules(0, ())
            self._rules_ready.set()
            return
        reply = self._post("/v1/control/rules", {"agent_id": agent_id}, final=final)
        if reply is None:
            return
        try:
            fresh = parse_rules(reply.json())
        except ValueError:
            fresh = None
        if fresh is None:
            log.debug("Haltwatch sent rules it couldn't read; keeping the old ones")
            return
        with self._cond:
            self._rules = fresh
        self._rules_ready.set()

    def poll_once(self, *, final: bool = False, shutdown: bool = False) -> bool:
        if self._disabled or (not final and self._backing_off()):
            return False  # checked before agent_id(), which may register over the network
        agent_id = self._agent_id()
        if not agent_id:
            return False
        if not self._poll(agent_id, self._acked, final=final, shutdown=shutdown):
            return False
        latest = self.state.latest_command_id
        if latest is not None and latest != self._acked:
            # acknowledge the new command at once
            self._poll(agent_id, latest, final=final, shutdown=shutdown)
        self._refresh_rules(agent_id, final=final)
        return True

    def request_lease(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        """Called from the agent's threads. None when Haltwatch can't answer, including while
        backing off after a 429 or 503."""
        if self._disabled or self._backing_off():
            return None  # checked before agent_id(), which may register over the network
        agent_id = self._agent_id()
        if not agent_id:
            return None
        body = {"agent_id": agent_id, **payload, "models": _lease_models(payload.get("models"))}
        reply = self._post("/v1/control/lease", body)
        if reply is None:
            return None
        try:
            data = reply.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        self.apply(data.get("control"))
        return data

    def queue_release(self, lease_id: str, consumed_usd: Decimal) -> None:
        with self._cond:
            if self._disabled:
                return
            self._releases.append((lease_id, consumed_usd))
            self._cond.notify_all()

    def _send_releases(self, *, final: bool = False) -> None:
        while not self._disabled and (final or not self._backing_off()):
            with self._cond:
                if not self._releases:
                    return
                lease_id, consumed = self._releases.popleft()
            # A failed release only means the lease expires on its own after 5 minutes.
            self._post(
                "/v1/control/release",
                {
                    "lease_id": lease_id,
                    "reported_consumed_usd": str(consumed),
                    "reason": "run_ended",
                },
                final=final,
            )

    # --- the thread ---------------------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="haltwatch-control", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0, *, clean: bool = True) -> None:
        """`clean=False` (the process died on an uncaught exception) still acknowledges but
        does not say shutdown, so the agent shows dead, not stopped."""
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout)
        try:
            self._send_releases(final=True)
            if self._contacted.is_set():
                # A clean exit: the agent shows "stopped", not dead. This also
                # acknowledges a command seen in a lease reply just before exiting.
                self.poll_once(final=True, shutdown=clean)
        except Exception:
            log.debug("Haltwatch release on shutdown failed", exc_info=True)

    def _loop(self) -> None:
        while True:
            with self._cond:
                if self._stopped or self._disabled:
                    return
            try:
                self._send_releases()
                self.poll_once()
            except Exception:
                log.debug("Haltwatch control loop error", exc_info=True)
            with self._cond:
                if self._stopped or self._disabled:
                    return
                interval = self.hold_poll_interval if self._holding else self._poll_interval
                if self._backoff_until is not None:
                    interval = max(interval, self._backoff_until - self._clock())
                self._cond.wait(interval)
