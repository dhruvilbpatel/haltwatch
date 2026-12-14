import tempfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from haltwatch_server.config import Settings

HALTWATCH_VARS = [
    "HALTWATCH_API_HOST",
    "HALTWATCH_API_PORT",
    "HALTWATCH_SESSION_TTL_HOURS",
    "HALTWATCH_COOKIE_SECURE",
    "HALTWATCH_LOG_LEVEL",
    "HALTWATCH_API_DOCS",
    "HALTWATCH_WORKER_HEARTBEAT_FILE",
    "HALTWATCH_TRUSTED_PROXIES",
    "HALTWATCH_DASHBOARD_DIST",
    "HALTWATCH_TELEGRAM_BOT_TOKEN",
    "HALTWATCH_TELEGRAM_API_URL",
    "HALTWATCH_PUBLIC_URL",
    "HALTWATCH_API_WORKERS",
    "HALTWATCH_CONTROL_RATE",
    "HALTWATCH_APPROVAL_RATE",
    "HALTWATCH_INGEST_RATE",
]


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for var in [*HALTWATCH_VARS, "DATABASE_URL", "TEST_DATABASE_URL"]:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_defaults(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db")
    assert settings.test_database_url is None
    assert settings.api_host == "127.0.0.1"
    assert settings.api_port == 8080
    assert settings.session_ttl_hours == 168
    assert settings.cookie_secure is True
    assert settings.log_level == "INFO"
    assert settings.api_docs is True
    assert settings.worker_heartbeat_file == Path(tempfile.gettempdir()) / "haltwatch-worker.alive"


def test_reads_environment_variables(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h/main")
    clean_env.setenv("TEST_DATABASE_URL", "postgresql+asyncpg://u:p@h/main_test")
    clean_env.setenv("HALTWATCH_API_PORT", "9000")
    clean_env.setenv("HALTWATCH_COOKIE_SECURE", "false")
    clean_env.setenv("HALTWATCH_API_DOCS", "false")
    settings = Settings(_env_file=None)
    assert settings.database_url.endswith("/main")
    assert settings.test_database_url is not None
    assert settings.api_port == 9000
    assert settings.cookie_secure is False
    assert settings.api_docs is False


def test_rejects_non_positive_session_ttl(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HALTWATCH_SESSION_TTL_HOURS", "0")
    with pytest.raises(ValueError):
        Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db")


def test_m2b_settings(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HALTWATCH_TRUSTED_PROXIES", "10.0.0.0/8")
    clean_env.setenv("HALTWATCH_DASHBOARD_DIST", "/app/dashboard")
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db")
    assert settings.trusted_proxies == "10.0.0.0/8"
    assert settings.dashboard_dist == Path("/app/dashboard")
    defaults = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://u:p@h/db",
        trusted_proxies="",
        dashboard_dist=None,
    )
    assert defaults.trusted_proxies == "" and defaults.dashboard_dist is None


def test_telegram_settings_default_off(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://x/y")
    assert settings.telegram_bot_token is None
    assert settings.telegram_api_url == "https://api.telegram.org"
    assert settings.public_url is None


def test_telegram_token_is_secret(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HALTWATCH_TELEGRAM_BOT_TOKEN", "123456:TEST-token-for-fake-bot-api-000000")
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://x/y")
    assert settings.telegram_bot_token is not None
    assert "TEST-token" not in repr(settings)
    assert settings.telegram_bot_token.get_secret_value().startswith("123456:")


def test_empty_telegram_values_mean_off(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HALTWATCH_TELEGRAM_BOT_TOKEN", "")
    clean_env.setenv("HALTWATCH_PUBLIC_URL", " ")
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://x/y")
    assert settings.telegram_bot_token is None and settings.public_url is None


def test_empty_telegram_api_url_means_default(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("HALTWATCH_TELEGRAM_API_URL", "")
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://x/y")
    assert settings.telegram_api_url == "https://api.telegram.org"


def test_worker_and_rate_defaults(clean_env: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db")
    assert settings.api_workers == 1
    assert settings.control_rate == 20
    assert settings.approval_rate == 10
    assert settings.ingest_rate == 500


@pytest.mark.parametrize("value", ["0", "-1", "17", "abc"])
def test_bad_worker_counts_fail_at_startup(clean_env: pytest.MonkeyPatch, value: str) -> None:
    clean_env.setenv("HALTWATCH_API_WORKERS", value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db")


@pytest.mark.parametrize(
    "var", ["HALTWATCH_CONTROL_RATE", "HALTWATCH_APPROVAL_RATE", "HALTWATCH_INGEST_RATE"]
)
@pytest.mark.parametrize("value", ["0", "-5"])
def test_rates_must_be_positive(clean_env: pytest.MonkeyPatch, var: str, value: str) -> None:
    clean_env.setenv(var, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="postgresql+asyncpg://u:p@h/db")
