"""Runtime settings, read from environment variables and a local .env file."""

import tempfile
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_PRICES_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)

DEFAULT_FX_URL = "https://api.frankfurter.dev/v1/latest?base=USD"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(validation_alias="DATABASE_URL")
    test_database_url: str | None = Field(default=None, validation_alias="TEST_DATABASE_URL")
    api_host: str = Field(default="127.0.0.1", validation_alias="HALTWATCH_API_HOST")
    api_port: int = Field(default=8080, validation_alias="HALTWATCH_API_PORT")
    # Uvicorn worker processes for `haltwatch api`; Compose runs 2.
    api_workers: int = Field(default=1, ge=1, le=16, validation_alias="HALTWATCH_API_WORKERS")
    # Per-key request rates per second, per API process.
    control_rate: float = Field(default=20, gt=0, validation_alias="HALTWATCH_CONTROL_RATE")
    approval_rate: float = Field(default=10, gt=0, validation_alias="HALTWATCH_APPROVAL_RATE")
    ingest_rate: float = Field(default=500, gt=0, validation_alias="HALTWATCH_INGEST_RATE")
    # Debug only: log every SQL statement's time with its request id (db/timing.py).
    sql_timing: bool = Field(default=False, validation_alias="HALTWATCH_SQL_TIMING")
    session_ttl_hours: int = Field(
        default=168, gt=0, validation_alias="HALTWATCH_SESSION_TTL_HOURS"
    )
    cookie_secure: bool = Field(default=True, validation_alias="HALTWATCH_COOKIE_SECURE")
    log_level: str = Field(default="INFO", validation_alias="HALTWATCH_LOG_LEVEL")
    api_docs: bool = Field(default=True, validation_alias="HALTWATCH_API_DOCS")
    worker_heartbeat_file: Path = Field(
        default=Path(tempfile.gettempdir()) / "haltwatch-worker.alive",
        validation_alias="HALTWATCH_WORKER_HEARTBEAT_FILE",
    )
    prices_url: str = Field(default=DEFAULT_PRICES_URL, validation_alias="HALTWATCH_PRICES_URL")
    fx_url: str = Field(default=DEFAULT_FX_URL, validation_alias="HALTWATCH_FX_URL")
    trusted_proxies: str = Field(default="", validation_alias="HALTWATCH_TRUSTED_PROXIES")
    dashboard_dist: Path | None = Field(default=None, validation_alias="HALTWATCH_DASHBOARD_DIST")
    telegram_bot_token: SecretStr | None = Field(
        default=None, validation_alias="HALTWATCH_TELEGRAM_BOT_TOKEN"
    )
    telegram_api_url: str = Field(
        default="https://api.telegram.org", validation_alias="HALTWATCH_TELEGRAM_API_URL"
    )
    public_url: str | None = Field(default=None, validation_alias="HALTWATCH_PUBLIC_URL")

    @field_validator("telegram_bot_token", "public_url", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("telegram_api_url", mode="before")
    @classmethod
    def _empty_api_url_is_default(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return "https://api.telegram.org"
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
