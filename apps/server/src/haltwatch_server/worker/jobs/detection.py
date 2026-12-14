"""health.sweep: the dead, stuck-run and missed-schedule checks every 30 seconds."""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job
from haltwatch_server.detection.sweep import sweep
from haltwatch_server.worker.registry import JobSpec


async def health_sweep(db: AsyncSession, job: Job) -> None:
    await sweep(db, utcnow())


def every_thirty_seconds(now: datetime) -> datetime:
    return now + timedelta(seconds=30)


HEALTH_SWEEP_JOB = JobSpec(kind="health.sweep", handler=health_sweep, next_run=every_thirty_seconds)
