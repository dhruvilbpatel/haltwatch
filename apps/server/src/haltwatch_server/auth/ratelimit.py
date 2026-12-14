"""In-memory limits on sign-in and password attempts, kept by each API process. With several
workers, app.py divides each limit across them, rounding up."""

import math
import time
from collections import deque
from collections.abc import Callable

SWEEP_EVERY = 256


class LoginRateLimiter:
    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_failures = max_failures
        self._window = window_seconds
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._calls_since_sweep = 0

    @property
    def max_failures(self) -> int:
        return self._max_failures

    def _prune(self, key: str) -> deque[float] | None:
        failures = self._failures.get(key)
        if failures is None:
            return None
        cutoff = self._clock() - self._window
        while failures and failures[0] <= cutoff:
            failures.popleft()
        if not failures:
            del self._failures[key]
            return None
        return failures

    def _sweep(self) -> None:
        for key in list(self._failures):
            self._prune(key)

    def is_blocked(self, key: str) -> bool:
        failures = self._prune(key)
        return failures is not None and len(failures) >= self._max_failures

    def retry_after(self, key: str) -> int:
        """Whole seconds until the key stops being blocked; 0 if it isn't blocked."""
        failures = self._prune(key)
        if failures is None or len(failures) < self._max_failures:
            return 0
        # The key unblocks when enough of its oldest failures leave the window.
        unblocking = failures[len(failures) - self._max_failures]
        return max(1, math.ceil(unblocking + self._window - self._clock()))

    def record_failure(self, key: str) -> None:
        self._calls_since_sweep += 1
        if self._calls_since_sweep >= SWEEP_EVERY:
            self._calls_since_sweep = 0
            self._sweep()
        failures = self._prune(key)
        if failures is None:
            failures = self._failures[key] = deque()
        failures.append(self._clock())

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)


class OncePerWindow:
    """Allows one call per key per window; used to cap repetitive audit rows."""

    def __init__(
        self, window_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._window = window_seconds
        self._clock = clock
        self._last: dict[str, float] = {}
        self._calls_since_sweep = 0

    def allow(self, key: str) -> bool:
        now = self._clock()
        self._calls_since_sweep += 1
        if self._calls_since_sweep >= SWEEP_EVERY:
            self._calls_since_sweep = 0
            self._last = {k: t for k, t in self._last.items() if now - t < self._window}
        last = self._last.get(key)
        if last is not None and now - last < self._window:
            return False
        self._last[key] = now
        return True
