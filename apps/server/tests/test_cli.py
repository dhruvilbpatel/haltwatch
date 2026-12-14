from typing import Any

import pytest

from haltwatch_server import cli
from haltwatch_server.config import get_settings


def test_api_passes_the_worker_count_to_uvicorn(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: captured.update(kwargs))
    monkeypatch.setenv("HALTWATCH_API_WORKERS", "3")
    get_settings.cache_clear()
    try:
        assert cli.main(["api"]) == 0
    finally:
        get_settings.cache_clear()
    assert captured["workers"] == 3
    assert captured["factory"] is True
    assert captured["proxy_headers"] is False
    assert captured["timeout_graceful_shutdown"] == 5
    # JSON lines only: uvicorn's own lines go through the JSON formatter, and the middleware
    # logs each request (with its ID) instead of uvicorn's plain-text access log.
    assert captured["access_log"] is False
    formatters = captured["log_config"]["formatters"]
    assert formatters["json"]["()"] == "haltwatch_server.logging.JsonFormatter"
    assert captured["log_config"]["loggers"]["uvicorn"]["handlers"] == ["json"]
