"""Every log line is JSON, and request lines carry the request ID (found by the
acceptance run: uvicorn's start-up and access lines were plain text)."""

import io
import json
import logging
import logging.config
import sys
from collections.abc import Iterator

import httpx
import pytest
import structlog
from fastapi import FastAPI
from structlog.testing import capture_logs

from haltwatch_server.api import errors
from haltwatch_server.logging import JsonFormatter, configure_logging, uvicorn_log_config


@pytest.fixture
def uvicorn_output() -> Iterator[io.StringIO]:
    """Uvicorn's loggers as `haltwatch api` configures them, writing to a buffer."""
    logging.config.dictConfig(uvicorn_log_config("INFO"))
    [handler] = logging.getLogger("uvicorn").handlers
    assert isinstance(handler, logging.StreamHandler)
    buffer = io.StringIO()
    handler.setStream(buffer)
    try:
        yield buffer
    finally:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logger = logging.getLogger(name)
            logger.handlers.clear()
            logger.propagate = True
            logger.setLevel(logging.NOTSET)


def test_uvicorn_lines_are_json(uvicorn_output: io.StringIO) -> None:
    logging.getLogger("uvicorn.error").info("Started server process [%d]", 56)
    [line] = uvicorn_output.getvalue().splitlines()
    data = json.loads(line)
    assert data["event"] == "Started server process [56]"
    assert data["level"] == "info"
    assert data["logger"] == "uvicorn.error"
    assert data["timestamp"].endswith("Z")


def test_a_standard_library_line_carries_the_bound_request_id() -> None:
    record = logging.LogRecord("sqlalchemy", logging.WARNING, __file__, 1, "slow", None, None)
    structlog.contextvars.bind_contextvars(request_id="req-42")
    try:
        data = json.loads(JsonFormatter().format(record))
    finally:
        structlog.contextvars.unbind_contextvars("request_id")
    assert data["request_id"] == "req-42"
    assert "request_id" not in json.loads(JsonFormatter().format(record))


async def test_each_request_logs_one_line_with_its_request_id(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fresh logger: the module's own may be cached already (cache_logger_on_first_use), and
    # a cached logger bypasses capture_logs.
    monkeypatch.setattr(errors, "log", structlog.get_logger("test"))
    with capture_logs() as logs:
        response = await client.get("/healthz?token=not-logged", headers={"X-Request-ID": "abc-1"})
    assert response.status_code == 200
    [line] = [entry for entry in logs if entry["event"] == "request"]
    assert line["request_id"] == "abc-1"
    assert line["method"] == "GET"
    assert line["path"] == "/healthz"
    assert line["status"] == 200
    assert line["duration_ms"] >= 0
    assert "not-logged" not in json.dumps(line)


class Writes:
    """A stdout that records each write() call."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def write(self, text: str) -> int:
        self.calls.append(text)
        return len(text)

    def flush(self) -> None:
        return None


def test_a_structlog_line_is_one_write_with_its_newline() -> None:
    """Two API workers share stdout; unbuffered, a line written in two parts (text, then
    newline) can interleave with the other worker's line."""
    real, recorder = sys.stdout, Writes()
    sys.stdout = recorder  # type: ignore[assignment]
    try:
        configure_logging("INFO")
        structlog.get_logger("one-write").info("request", path="/healthz")
    finally:
        sys.stdout = real
        configure_logging("INFO")
    [line] = recorder.calls
    assert line.endswith("\n")
    assert json.loads(line)["event"] == "request"


async def test_an_unhandled_error_still_logs_its_request_line(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 500 handler runs outside the request middleware; with uvicorn's access log off,
    the middleware's line is the only record of the request."""

    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    app.add_api_route("/boom", boom)
    monkeypatch.setattr(errors, "log", structlog.get_logger("test"))
    with capture_logs() as logs:
        response = await client.get("/boom", headers={"X-Request-ID": "boom-1"})
    assert response.status_code == 500
    [line] = [entry for entry in logs if entry["event"] == "request"]
    assert line["request_id"] == "boom-1"
    assert line["status"] == 500
    assert line["path"] == "/boom"
    assert line["duration_ms"] >= 0
