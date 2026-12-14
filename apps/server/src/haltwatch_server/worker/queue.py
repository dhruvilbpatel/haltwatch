"""Adding jobs and claiming the next due one with FOR UPDATE SKIP LOCKED."""

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Text, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job

MAX_ATTEMPTS = 10
LOCK_SECONDS = 300
BASE_BACKOFF = timedelta(seconds=30)
MAX_BACKOFF = timedelta(hours=1)
MAX_BACKOFF_EXPONENT = 16  # 30s * 2**16 is far past the cap; clamping avoids timedelta overflow

# Claiming increments attempts, so a job that crashes the worker process still uses one up.
GIVE_UP_SQL = text(
    """
    UPDATE jobs
    SET failed_at = now(),
        last_error = coalesce(last_error, '')
            || 'Gave up after ' || attempts || ' claims without finishing'
    WHERE failed_at IS NULL
      AND attempts >= :max_attempts
      AND NOT (kind = ANY(:recurring_kinds))
      AND (locked_until IS NULL OR locked_until < now())
    """
).bindparams(bindparam("recurring_kinds", type_=ARRAY(Text)))

CLAIM_SQL = text(
    f"""
    UPDATE jobs
    SET locked_by = :worker_id,
        locked_until = now() + interval '{LOCK_SECONDS} seconds',
        attempts = attempts + 1
    WHERE id = (
        SELECT id FROM jobs
        WHERE failed_at IS NULL
          AND run_at <= now()
          AND (locked_until IS NULL OR locked_until < now())
          AND (attempts < :max_attempts OR kind = ANY(:recurring_kinds))
        ORDER BY run_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    RETURNING id
    """
).bindparams(bindparam("recurring_kinds", type_=ARRAY(Text)))


def backoff(attempts: int) -> timedelta:
    delay: timedelta = BASE_BACKOFF * (2 ** min(attempts, MAX_BACKOFF_EXPONENT))
    return min(delay, MAX_BACKOFF)


async def enqueue(
    db: AsyncSession,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    run_at: datetime | None = None,
) -> Job:
    """Add a one-off job. The caller commits it together with its own changes."""
    job = Job(kind=kind, payload=payload or {}, run_at=run_at or utcnow())
    db.add(job)
    await db.flush()
    return job


async def claim_next(
    db: AsyncSession, worker_id: str, recurring_kinds: Sequence[str] = ()
) -> uuid.UUID | None:
    """Lock the next due job for this worker and commit the lock. None if nothing is due.

    One-off jobs that have used up their attempts (for example by crashing the worker) are
    marked failed first; recurring kinds are never given up.
    """
    params = {"max_attempts": MAX_ATTEMPTS, "recurring_kinds": list(recurring_kinds)}
    await db.execute(GIVE_UP_SQL, params)
    job_id = (await db.execute(CLAIM_SQL, {"worker_id": worker_id, **params})).scalar_one_or_none()
    await db.commit()
    return job_id
