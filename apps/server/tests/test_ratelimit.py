from haltwatch_server.auth.ratelimit import SWEEP_EVERY, LoginRateLimiter, OncePerWindow
from haltwatch_server.ratelimit.bucket import per_process, per_process_count


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_checking_an_unknown_key_creates_no_entry() -> None:
    limiter = LoginRateLimiter()
    assert limiter.is_blocked("nobody") is False
    assert limiter._failures == {}


def test_stale_keys_are_swept_even_if_never_visited_again() -> None:
    clock = FakeClock()
    limiter = LoginRateLimiter(clock=clock)
    for i in range(10):
        limiter.record_failure(f"user{i}")
    clock.now += 61
    for _ in range(SWEEP_EVERY):
        limiter.record_failure("busy")
    assert set(limiter._failures) == {"busy"}


def test_blocks_after_five_failures_and_recovers_after_the_window() -> None:
    clock = FakeClock()
    limiter = LoginRateLimiter(clock=clock)
    for _ in range(4):
        limiter.record_failure("k")
    assert limiter.is_blocked("k") is False
    limiter.record_failure("k")
    assert limiter.is_blocked("k") is True
    clock.now += 61
    assert limiter.is_blocked("k") is False
    assert "k" not in limiter._failures


def test_retry_after_counts_down_to_the_oldest_blocking_failure() -> None:
    clock = FakeClock()
    limiter = LoginRateLimiter(max_failures=3, window_seconds=60, clock=clock)
    assert limiter.retry_after("k") == 0
    limiter.record_failure("k")  # t=1000
    clock.now += 10
    limiter.record_failure("k")  # t=1010
    clock.now += 10
    limiter.record_failure("k")  # t=1020, now blocked
    assert limiter.is_blocked("k")
    assert limiter.retry_after("k") == 40  # the t=1000 failure leaves the window at 1060
    clock.now += 39.5
    assert limiter.retry_after("k") == 1  # never 0 while blocked
    clock.now += 1
    assert not limiter.is_blocked("k")
    assert limiter.retry_after("k") == 0


def test_once_per_window_allows_one_call_per_key_per_window() -> None:
    clock = FakeClock()
    gate = OncePerWindow(window_seconds=60, clock=clock)
    assert gate.allow("a") is True
    assert gate.allow("a") is False
    assert gate.allow("b") is True
    clock.now += 60
    assert gate.allow("a") is True


def test_once_per_window_forgets_old_keys() -> None:
    clock = FakeClock()
    gate = OncePerWindow(window_seconds=60, clock=clock)
    for i in range(10):
        gate.allow(f"key{i}")
    clock.now += 61
    for _ in range(SWEEP_EVERY):
        gate.allow("busy")
    assert set(gate._last) == {"busy"}


def test_security_limits_split_across_processes_round_up() -> None:
    assert per_process_count(5, 1) == 5
    assert per_process_count(5, 2) == 3
    assert per_process_count(30, 4) == 8
    assert per_process(20, 2) == 10
