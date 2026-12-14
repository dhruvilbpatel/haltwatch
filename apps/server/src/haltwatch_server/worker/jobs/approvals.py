"""approvals.expire (every 15 s) and approvals.wipe_previews (daily)"""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job
from haltwatch_server.policy.approvals import expire_due, wipe_previews
from haltwatch_server.worker.registry import JobSpec


async def expire_approvals(db: AsyncSession, job: Job) -> None:
    await expire_due(db, utcnow())


async def wipe_approval_previews(db: AsyncSession, job: Job) -> None:
    await wipe_previews(db, utcnow())


def _every_fifteen_seconds(now: datetime) -> datetime:
    return now + timedelta(seconds=15)


def _next_day(now: datetime) -> datetime:
    return now + timedelta(days=1)


APPROVALS_EXPIRE_JOB = JobSpec(
    kind="approvals.expire", handler=expire_approvals, next_run=_every_fifteen_seconds
)
APPROVALS_WIPE_JOB = JobSpec(
    kind="approvals.wipe_previews", handler=wipe_approval_previews, next_run=_next_day
)
