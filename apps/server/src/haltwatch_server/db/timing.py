"""A debug timer for SQL statements (HALTWATCH_SQL_TIMING), used to profile the lease path.

Each statement logs one `sql_statement` event with its first 120 characters and its time in
milliseconds. The text is SQLAlchemy's statement with placeholders, so bound values (keys,
emails, amounts) never reach the log. The request id comes from the bound contextvars."""

import time
from typing import Any

import structlog
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

STATEMENT_CHARS = 120
_STARTED = "haltwatch_sql_started"

log = structlog.get_logger(__name__)


def install_sql_timing(engine: AsyncEngine) -> None:
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _before(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        conn.info.setdefault(_STARTED, []).append(time.perf_counter())

    @event.listens_for(sync_engine, "after_cursor_execute")
    def _after(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        started = conn.info.get(_STARTED)
        if not started:
            return
        ms = (time.perf_counter() - started.pop()) * 1000
        request_id = structlog.contextvars.get_contextvars().get("request_id")
        log.info(
            "sql_statement",
            statement=" ".join(statement.split())[:STATEMENT_CHARS],
            ms=round(ms, 3),
            request_id=request_id,
        )
