"""The background exporter: registers the agent, then sends run starts and span batches.

One daemon thread per process. Enqueueing never blocks the agent. When the queue is full
the oldest spans are dropped and counted, and the count travels with the next batch.
"""

import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from haltwatch._version import __version__
from haltwatch.config import URL_ENV, Config
from haltwatch.otlp import AttributeValue, SpanRecord, encode_export
from haltwatch.transport import Reply, Transport

log = logging.getLogger("haltwatch")

MAX_QUEUE = 10_000
MAX_RUN_STARTS = 1_000
BATCH_SIZE = 200
FLUSH_INTERVAL = 1.0
MIN_BACKOFF = 1.0
MAX_BACKOFF = 60.0
MAX_FRAMEWORK_VERSION = 100  # the server's ShortText limit

_framework: tuple[str, str | None] = ("python", None)
_framework_lock = threading.Lock()


def set_framework(name: str, version: str | None) -> bool:
    """The framework this process reports at registration (an adapter sets it). True if it
    changed; the caller then asks a running exporter to register again."""
    global _framework
    with _framework_lock:
        changed = _framework != (name, version)
        _framework = (name, version)
        return changed


def current_framework() -> tuple[str, str | None]:
    with _framework_lock:
        return _framework


Outcome = Literal["ok", "retry", "drop", "stop"]


@dataclass(frozen=True)
class RunStart:
    trace_id: str
    trigger: str | None
    started_at: datetime


RETRYABLE_STATUSES = frozenset({408, 429, 502, 503, 504})


def classify(reply: Reply) -> Outcome:
    if 200 <= reply.status < 300:
        return "ok"
    if reply.status == 401:
        return "stop"  # wrong or revoked key: retrying can't help
    if reply.status in RETRYABLE_STATUSES:
        return "retry"
    # Includes 500 and 501: like OTLP, only "busy" and "gateway" errors are worth repeating.
    return "drop"  # the server refused this payload; sending it again won't change that


def _retry_after(reply: Reply | None) -> float | None:
    value = reply.header("retry-after") if reply is not None else None
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class Exporter:
    def __init__(
        self,
        config: Config,
        transport: Transport,
        *,
        max_queue: int = MAX_QUEUE,
        batch_size: int = BATCH_SIZE,
        flush_interval: float = FLUSH_INTERVAL,
        min_backoff: float = MIN_BACKOFF,
        max_backoff: float = MAX_BACKOFF,
        agent_id: str | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._max_queue = max_queue
        self._batch_size = batch_size
        self._flush_interval = flush_interval
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self._agent_id = agent_id
        self._reregister = False
        self._spans: deque[SpanRecord] = deque()
        self._runs: deque[RunStart] = deque()
        self._cond = threading.Condition()
        self._dropped = 0
        self._busy = False
        self._stopped = False
        self._closing = False
        self._flush_requested = False
        self._next_send = 0.0
        self._backoff = 0.0
        self._last_reply: Reply | None = None
        self._thread: threading.Thread | None = None
        self._register_lock = threading.Lock()
        self._register_retry_at = 0.0  # ensure_registered makes no request before this
        self._warned_unreachable = (
            False  # the first network failure logs a warning, later ones debug
        )
        self._register_backoff = 0.0
        self.on_stop: Callable[[], object] | None = None  # called once Haltwatch refuses us

    @property
    def config(self) -> Config:
        return self._config

    @property
    def agent_id(self) -> str | None:
        return self._agent_id

    @property
    def agent_name(self) -> str:
        return self._config.agent

    @property
    def dropped_spans(self) -> int:
        return self._dropped

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def disabled(self) -> bool:
        """True once Haltwatch refused this process (HTTP 401, or a refused registration)."""
        return self._stopped

    def ensure_registered(self) -> str | None:
        """The agent ID, registering now if needed. Safe to call from another thread;
        registration is an idempotent upsert, so a race with the exporter thread is harmless.

        A failed attempt (429, 503, other 5xx, network error) starts a backoff of its own:
        Retry-After, or doubling from min_backoff to max_backoff. Until it passes this returns
        None without a request, so the agent's threads never hammer registration."""
        if self._agent_id is not None or self._stopped:
            return self._agent_id
        with self._register_lock:
            if (
                self._agent_id is None
                and not self._stopped
                and time.monotonic() >= self._register_retry_at
                and self._register(on_retry=self._register_later)
            ):
                self._register_backoff = 0.0
        return self._agent_id

    def _register_later(self, reply: Reply | None) -> None:
        """Called with the register lock held: no caller retries before the backoff ends."""
        delay = _retry_after(reply)
        if delay is None:
            self._register_backoff = min(
                self._max_backoff, max(self._min_backoff, self._register_backoff * 2)
            )
            delay = self._register_backoff
        delay = max(self._min_backoff, min(delay, self._max_backoff))
        self._register_retry_at = time.monotonic() + delay

    def request_registration(self) -> None:
        """Register again on the exporter thread (the framework changed). The server's upsert
        is idempotent. Before the first registration there is nothing to do: it will carry
        the new framework anyway."""
        with self._cond:
            if self._stopped or self._agent_id is None:
                return
            self._reregister = True
            self._cond.notify_all()

    def disable(self) -> None:
        """Stop sending for good, as a 401 does. The caller has already logged why."""
        with self._cond:
            self._stopped = True
            self._spans.clear()
            self._runs.clear()
            self._cond.notify_all()

    def start(self) -> None:
        self._next_send = time.monotonic() + self._flush_interval
        self._thread = threading.Thread(target=self._loop, name="haltwatch-exporter", daemon=True)
        self._thread.start()

    # --- The sink interface, called from the agent's threads ---------------------------

    def start_run(self, trace_id: str, trigger: str | None, started_at: datetime) -> None:
        with self._cond:
            if self._stopped:
                return
            if len(self._runs) >= MAX_RUN_STARTS:
                self._runs.popleft()
            self._runs.append(RunStart(trace_id, trigger, started_at))
            self._cond.notify_all()

    def add_span(self, record: SpanRecord) -> None:
        with self._cond:
            if self._stopped:
                return
            if len(self._spans) >= self._max_queue:
                self._spans.popleft()
                self._dropped += 1
            self._spans.append(record)
            if len(self._spans) >= self._batch_size:
                self._cond.notify_all()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until everything queued has been sent or dropped. False on timeout."""
        deadline = time.monotonic() + timeout
        with self._cond:
            self._flush_requested = True
            self._cond.notify_all()
            while not self._stopped and (self._has_work() or self._busy):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            return True

    def shutdown(self, timeout: float = 5.0) -> None:
        self.flush(timeout)
        with self._cond:
            self._closing = True
            self._cond.notify_all()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        try:
            self._transport.close()
        except Exception:
            log.debug("closing the Haltwatch transport failed", exc_info=True)

    # --- The exporter thread ------------------------------------------------------------

    def _has_work(self) -> bool:
        return bool(self._spans or self._runs or self._reregister)

    def _ready(self) -> bool:
        if self._stopped or self._closing or self._flush_requested or self._runs:
            return True
        if self._reregister or len(self._spans) >= self._batch_size:
            return True
        return bool(self._spans) and time.monotonic() >= self._next_send

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._ready():
                    timeout = self._flush_interval
                    if self._spans:
                        timeout = max(0.0, self._next_send - time.monotonic())
                    self._cond.wait(timeout)
                if self._stopped or (self._closing and not self._has_work()):
                    self._cond.notify_all()
                    return
                if not self._has_work():
                    self._flush_requested = False
                    self._cond.notify_all()
                    continue
                self._busy = True
            try:
                delivered = self._send_pending()
            except Exception:
                log.debug("Haltwatch exporter error", exc_info=True)
                delivered = False
            with self._cond:
                self._busy = False
                self._next_send = time.monotonic() + self._flush_interval
                if delivered and not self._has_work():
                    self._flush_requested = False
                self._cond.notify_all()
                closing = self._closing
            if not delivered:
                if closing:
                    return  # shutting down and the server is unreachable: give up
                self._wait_backoff()

    def _wait_backoff(self) -> None:
        """Sleep out the server's Retry-After (or exponential backoff) in full.

        Agent activity and flush() notify the condition but must not cut the wait short;
        only shutdown or a stop ends it early.
        """
        delay = _retry_after(self._last_reply)
        if delay is None:
            self._backoff = min(self._max_backoff, max(self._min_backoff, self._backoff * 2))
            delay = self._backoff
        delay = max(self._min_backoff, min(delay, self._max_backoff))
        deadline = time.monotonic() + delay
        with self._cond:
            while not (self._stopped or self._closing):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)

    def _post(self, path: str, body: bytes) -> tuple[Outcome, Reply | None]:
        try:
            reply = self._transport.post(path, body)
        except Exception:
            if not self._warned_unreachable:
                self._warned_unreachable = True
                log.warning(
                    "Haltwatch can't reach %s; retrying in the background (set %s to your "
                    "Haltwatch server)",
                    self._config.url,
                    URL_ENV,
                )
            log.debug("Haltwatch request to %s failed", path, exc_info=True)
            return "retry", None
        return classify(reply), reply

    def _stop(self, message: str) -> None:
        """A 401 or a refused registration. disable() alone (the controller's 401) doesn't
        call on_stop, so the two never call each other in a loop."""
        log.error(message)
        self.disable()
        on_stop = self.on_stop
        if on_stop is not None:
            try:
                on_stop()
            except Exception:
                log.debug("stopping the Haltwatch control thread failed", exc_info=True)

    def _register(self, on_retry: Callable[[Reply | None], None] | None = None) -> bool:
        """One registration attempt. On a retryable failure, `on_retry` gets the reply; the
        exporter thread's default keeps it for its own Retry-After. Callers on other threads
        pass their own, so they never touch `_last_reply`."""
        framework, framework_version = current_framework()
        registration: dict[str, str] = {
            "name": self._config.agent,
            "framework": framework,
            "sdk_version": __version__,
        }
        if framework_version:
            registration["framework_version"] = framework_version[:MAX_FRAMEWORK_VERSION]
        body = json.dumps(registration).encode()
        outcome, reply = self._post("/v1/agents", body)
        if outcome == "drop" and reply is not None and reply.status >= 500:
            outcome = "retry"  # registration is idempotent, and nothing can be sent without it
        if outcome == "ok" and reply is not None:
            try:
                self._agent_id = str(reply.json()["agent_id"])
            except (ValueError, KeyError, TypeError):
                outcome = "retry"
            else:
                if current_framework() != (framework, framework_version):
                    # An adapter reported its framework while this request was in flight;
                    # its request_registration() saw no agent ID yet and did nothing.
                    with self._cond:
                        self._reregister = not self._stopped
                        self._cond.notify_all()
                return True
        if outcome == "retry":
            if on_retry is None:
                self._last_reply = reply
            else:
                on_retry(reply)
            return False
        status = reply.status if reply is not None else "?"
        self._stop(
            f"Haltwatch refused to register agent {self._config.agent!r} (HTTP {status}); "
            "Haltwatch is disabled for this process"
        )
        return False

    def _resource(self) -> dict[str, AttributeValue]:
        resource: dict[str, AttributeValue] = {
            "service.name": self._config.agent,
            "haltwatch.agent.id": self._agent_id or "",
            "telemetry.sdk.name": "haltwatch",
            "telemetry.sdk.language": "python",
            "telemetry.sdk.version": __version__,
        }
        if self._dropped:
            resource["haltwatch.sdk.dropped_spans"] = self._dropped
        return resource

    def _send_pending(self) -> bool:
        """Send everything queued. False means "retry later"."""
        if self._agent_id is None and not self._register():
            return False
        if self._reregister:
            with self._cond:
                self._reregister = False
            if not self._register():
                with self._cond:
                    self._reregister = not self._stopped
                return False
        while True:
            with self._cond:
                run = self._runs[0] if self._runs else None
            if run is None:
                break
            body = json.dumps(
                {
                    "agent_id": self._agent_id,
                    "trace_id": run.trace_id,
                    "trigger": run.trigger,
                    "started_at": run.started_at.isoformat(),
                }
            ).encode()
            outcome, reply = self._post("/v1/runs", body)
            if outcome == "retry":
                self._last_reply = reply
                return False
            if outcome == "stop":
                self._stop("Haltwatch rejected the API key (HTTP 401); Haltwatch is disabled")
                return False
            with self._cond:
                if self._runs and self._runs[0] is run:
                    self._runs.popleft()
        while True:
            with self._cond:
                count = min(self._batch_size, len(self._spans))
                batch = [self._spans.popleft() for _ in range(count)]
            if not batch:
                self._backoff = 0.0
                return True
            payload = encode_export(batch, self._resource(), scope_version=__version__)
            outcome, reply = self._post("/v1/traces", json.dumps(payload).encode())
            if outcome == "retry":
                with self._cond:
                    self._spans.extendleft(reversed(batch))
                    while len(self._spans) > self._max_queue:
                        self._spans.popleft()
                        self._dropped += 1
                self._last_reply = reply
                return False
            if outcome == "stop":
                self._stop("Haltwatch rejected the API key (HTTP 401); Haltwatch is disabled")
                return False
            if outcome == "drop":
                status = reply.status if reply is not None else "?"
                with self._cond:
                    self._dropped += len(batch)
                log.warning(
                    "Haltwatch refused %d spans (HTTP %s); dropping them", len(batch), status
                )
