"""sessions.purge: delete sign-in sessions that expired more than a day ago."""

from datetime import datetime, timedelta
from typing import Any, cast

import structlog
from sqlalchemy import CursorResult, delete
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job, UserSession
from haltwatch_server.worker.registry import JobSpec

log = structlog.get_logger(__name__)

PURGE_AFTER_EXPIRY = timedelta(days=1)


async def purge_expired_sessions(db: AsyncSession, job: Job) -> None:
    result = await db.execute(
        delete(UserSession).where(UserSession.expires_at < utcnow() - PURGE_AFTER_EXPIRY)
    )
    purged = cast(CursorResult[Any], result).rowcount
    if purged:
        log.info("sessions_purged", purged=purged)


def hourly(now: datetime) -> datetime:
    return now + timedelta(hours=1)


SESSIONS_PURGE_JOB = JobSpec(kind="sessions.purge", handler=purge_expired_sessions, next_run=hourly)
