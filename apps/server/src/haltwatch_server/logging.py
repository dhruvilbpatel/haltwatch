"""JSON logs via structlog. Every line carries the request ID when there is one.

Standard-library records (uvicorn's start-up lines, and any library's) go through
JsonFormatter, so they are JSON in the same shape. Uvicorn's own access log is plain text and
written after the request's context is gone, so `haltwatch api` turns it off and the request
middleware writes one "request" line per request instead (api/errors.py).
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

import structlog


class JsonFormatter(logging.Formatter):
    """One JSON object per standard-library record: event, level, logger and timestamp (as
    structlog writes them), plus the request ID when a request has bound one."""

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "event": record.getMessage(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "timestamp": datetime.fromtimestamp(record.created, UTC)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        request_id = structlog.contextvars.get_contextvars().get("request_id")
        if request_id:
            data["request_id"] = request_id
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, default=str)


def configure_logging(level: str = "INFO") -> None:
    numeric = logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=numeric, handlers=[handler])
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.dict_tracebacks,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric),
        # One write per line: print() writes the line and its newline separately, and with
        # PYTHONUNBUFFERED (the image sets it) two API workers' lines then interleave on the
        # shared stdout ({...}{...} on one line). WriteLogger writes message + "\n" at once.
        logger_factory=structlog.WriteLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    quiet_token_loggers(numeric)


def uvicorn_log_config(level: str = "INFO") -> dict[str, Any]:
    """Uvicorn's logging setup for `haltwatch api` (its log_config): its lines as JSON on
    stdout. The access log is off (access_log=False); the middleware logs requests."""
    level = level.upper() if level.upper() in logging.getLevelNamesMapping() else "INFO"
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"json": {"()": "haltwatch_server.logging.JsonFormatter"}},
        "handlers": {
            "json": {
                "class": "logging.StreamHandler",
                "formatter": "json",
                "stream": "ext://sys.stdout",
            }
        },
        "loggers": {
            "uvicorn": {"handlers": ["json"], "level": level, "propagate": False},
            "uvicorn.error": {"level": level},
            "uvicorn.access": {"handlers": ["json"], "level": level, "propagate": False},
        },
    }


def quiet_token_loggers(level: int = logging.INFO) -> None:
    """The Bot API puts the bot token in request URLs, which these log below WARNING."""
    for noisy in ("httpx", "httpcore", "telegram"):
        logger = logging.getLogger(noisy)
        logger.setLevel(max(level, logging.WARNING, logger.level))  # never lowers it
