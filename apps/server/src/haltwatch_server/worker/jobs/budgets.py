"""budgets.period_reset: resume budget-paused agents once their period is over."""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job
from haltwatch_server.policy.budgets import period_reset
from haltwatch_server.worker.registry import JobSpec


async def period_reset_job(db: AsyncSession, job: Job) -> None:
    await period_reset(db, utcnow())


def every_minute(now: datetime) -> datetime:
    return now + timedelta(minutes=1)


PERIOD_RESET_JOB = JobSpec(
    kind="budgets.period_reset", handler=period_reset_job, next_run=every_minute
)
