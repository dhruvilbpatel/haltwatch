import gzip

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from haltwatch_server.api.errors import install_error_handlers
from haltwatch_server.errors import (
    AppError,
    PayloadTooLargeError,
    RateLimitedError,
    UnsupportedMediaTypeError,
)
from haltwatch_server.ratelimit.body import read_body
from haltwatch_server.ratelimit.bucket import TokenBucketLimiter, retry_after_seconds


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_bucket_allows_a_burst_up_to_capacity() -> None:
    limiter = TokenBucketLimiter(rate=10, capacity=100, clock=FakeClock())
    assert limiter.take("k", 100) == 0.0
    assert limiter.take("k", 1) > 0.0


def test_refused_take_takes_nothing_and_says_how_long_to_wait() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(rate=10, capacity=100, clock=clock)
    limiter.take("k", 95)
    assert limiter.take("k", 25) == pytest.approx(2.0)  # needs 20 more tokens at 10/s
    assert limiter.take("k", 5) == 0.0  # the refused take used nothing


def test_bucket_refills_over_time_up_to_capacity() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(rate=10, capacity=100, clock=clock)
    limiter.take("k", 100)
    clock.now += 3
    assert limiter.take("k", 30) == 0.0
    clock.now += 1000
    assert limiter.take("k", 100) == 0.0
    assert limiter.take("k", 1) > 0.0


def test_keys_have_separate_buckets() -> None:
    limiter = TokenBucketLimiter(rate=1, capacity=1, clock=FakeClock())
    assert limiter.take("a") == 0.0
    assert limiter.take("b") == 0.0
    assert limiter.take("a") > 0.0


def test_amount_above_capacity_is_clamped_to_capacity() -> None:
    limiter = TokenBucketLimiter(rate=1, capacity=10, clock=FakeClock())
    assert limiter.take("k", 50) == 0.0
    assert limiter.take("k", 1) > 0.0


def test_idle_buckets_are_evicted() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(rate=1, capacity=10, idle_seconds=60, clock=clock)
    limiter.take("old", 1)
    clock.now += 61
    for n in range(300):  # triggers a sweep
        limiter.take(f"new-{n}", 1)
    assert "old" not in limiter._buckets


def test_retry_after_is_whole_seconds_and_at_least_one() -> None:
    assert retry_after_seconds(0.01) == 1
    assert retry_after_seconds(1.2) == 2
    assert retry_after_seconds(7.0) == 7


def test_app_error_carries_retry_after() -> None:
    error = RateLimitedError("slow down", retry_after=3)
    assert error.retry_after == 3 and error.status_code == 429


def make_request(body: bytes, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": "POST", "path": "/", "headers": raw_headers}
    chunks = [body[i : i + 65536] for i in range(0, len(body), 65536)] or [b""]

    async def receive() -> dict[str, object]:
        if chunks:
            chunk = chunks.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    return Request(scope, receive)


async def test_read_body_returns_a_plain_body() -> None:
    assert await read_body(make_request(b"hello")) == b"hello"


async def test_read_body_refuses_a_body_over_the_limit() -> None:
    with pytest.raises(PayloadTooLargeError):
        await read_body(make_request(b"x" * 101), limit=100)


async def test_read_body_refuses_a_declared_length_over_the_limit() -> None:
    request = make_request(b"x", {"Content-Length": "999999"})
    with pytest.raises(PayloadTooLargeError):
        await read_body(request, limit=100)


async def test_read_body_decompresses_gzip() -> None:
    body = gzip.compress(b'{"resourceSpans": []}')
    request = make_request(body, {"Content-Encoding": "gzip"})
    assert await read_body(request) == b'{"resourceSpans": []}'


async def test_read_body_refuses_a_gzip_bomb() -> None:
    body = gzip.compress(b"\0" * 2000)
    request = make_request(body, {"Content-Encoding": "gzip"})
    with pytest.raises(PayloadTooLargeError):
        await read_body(request, limit=1000)


async def test_read_body_rejects_broken_gzip() -> None:
    request = make_request(b"not gzip at all", {"Content-Encoding": "gzip"})
    with pytest.raises(AppError, match="gzip"):
        await read_body(request)


async def test_read_body_rejects_other_encodings() -> None:
    request = make_request(b"x", {"Content-Encoding": "br"})
    with pytest.raises(UnsupportedMediaTypeError):
        await read_body(request)


async def test_handler_sends_retry_after_header() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/slow")
    async def slow() -> None:
        raise RateLimitedError(retry_after=7)

    @app.get("/plain")
    async def plain() -> None:
        raise PayloadTooLargeError()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        limited = await client.get("/slow")
        plain_response = await client.get("/plain")
    assert limited.status_code == 429 and limited.headers["Retry-After"] == "7"
    assert plain_response.status_code == 413 and "Retry-After" not in plain_response.headers
