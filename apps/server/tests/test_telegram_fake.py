import pytest


def test_fake_main_binds_the_configured_host(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn

    from haltwatch_server.telegram import fake

    captured: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: captured.update(kwargs))
    monkeypatch.setenv("FAKE_TELEGRAM_HOST", "0.0.0.0")
    fake.main()
    assert captured["host"] == "0.0.0.0"
