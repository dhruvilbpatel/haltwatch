"""Token buckets per key, in memory, so each API process keeps its own. Throughput limits
(control, approvals, ingest) are per process; app.py splits the security ones across the
workers with per_process and per_process_count."""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

SWEEP_EVERY = 256


def per_process(limit: float, workers: int) -> float:
    """A rate shared by `workers` processes: each one's part."""
    return limit / workers


def per_process_count(limit: int, workers: int) -> int:
    """A count shared by `workers` processes, rounded up: one worker keeps the full limit."""
    return math.ceil(limit / workers)


@dataclass
class _Bucket:
    tokens: float
    updated: float


class TokenBucketLimiter:
    def __init__(
        self,
        rate: float,
        capacity: float,
        *,
        idle_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rate = rate
        self._capacity = capacity
        self._idle = idle_seconds
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._calls_since_sweep = 0

    @property
    def rate(self) -> float:
        return self._rate

    @property
    def capacity(self) -> float:
        return self._capacity

    def take(self, key: str, amount: int = 1) -> float:
        """Take `amount` tokens. Returns 0.0 if allowed, else the seconds to wait.

        A refused take uses nothing. Amounts above the capacity are clamped to it, so a
        single maximum-size request can always go through on a full bucket.
        """
        now = self._clock()
        self._maybe_sweep(now)
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = _Bucket(tokens=self._capacity, updated=now)
        else:
            elapsed = max(0.0, now - bucket.updated)
            bucket.tokens = min(self._capacity, bucket.tokens + elapsed * self._rate)
            bucket.updated = now
        needed = min(float(amount), self._capacity)
        if bucket.tokens >= needed:
            bucket.tokens -= needed
            return 0.0
        return (needed - bucket.tokens) / self._rate

    def _maybe_sweep(self, now: float) -> None:
        self._calls_since_sweep += 1
        if self._calls_since_sweep < SWEEP_EVERY:
            return
        self._calls_since_sweep = 0
        cutoff = now - self._idle
        for key in [k for k, b in self._buckets.items() if b.updated < cutoff]:
            del self._buckets[key]


def retry_after_seconds(wait: float) -> int:
    return max(1, math.ceil(wait))
