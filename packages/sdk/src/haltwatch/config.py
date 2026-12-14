"""Settings from init() arguments and environment variables."""

import logging
import os
from dataclasses import dataclass
from typing import Literal

log = logging.getLogger("haltwatch")

DEFAULT_URL = "http://localhost:8080"
URL_ENV = "HALTWATCH_URL"
API_KEY_ENV = "HALTWATCH_API_KEY"
FAILURE_MODE_ENV = "HALTWATCH_FAILURE_MODE"
MAX_AGENT_NAME = 200

FailureMode = Literal["fail_open", "fail_closed"]


@dataclass(frozen=True)
class Config:
    agent: str
    url: str
    api_key: str | None
    # The failure mode assumed until the first successful control poll; then the dashboard's.
    failure_mode: FailureMode | None = None


def _failure_mode(value: str | None) -> FailureMode | None:
    mode = (value or "").strip().lower().replace("-", "_")
    if not mode:
        return None
    if mode == "fail_open":
        return "fail_open"
    if mode == "fail_closed":
        return "fail_closed"
    log.warning("failure_mode must be 'fail_open' or 'fail_closed'; ignoring it")
    return None


def load_config(
    agent: str,
    *,
    url: str | None = None,
    api_key: str | None = None,
    failure_mode: str | None = None,
) -> Config:
    key = (api_key or os.environ.get(API_KEY_ENV) or "").strip()
    # A bad argument (warned about) falls back to the environment, not to "no hint".
    mode = _failure_mode(failure_mode) or _failure_mode(os.environ.get(FAILURE_MODE_ENV))
    return Config(
        agent=agent.strip()[:MAX_AGENT_NAME],
        url=(url or os.environ.get(URL_ENV) or DEFAULT_URL).rstrip("/"),
        api_key=key or None,
        failure_mode=mode,
    )
