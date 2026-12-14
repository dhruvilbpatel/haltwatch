"""leases.expire: give back reservations held by leases nobody renewed or released, and
reported spend whose spans never arrived."""

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.leases import drop_stale_holds, expire_leases
from haltwatch_server.worker.registry import JobSpec


async def expire_job(db: AsyncSession, job: Job) -> None:
    now = utcnow()
    touched = await expire_leases(db, now) | await drop_stale_holds(db, now)
    for workspace_id in sorted(touched):
        await notify_changes(db, workspace_id, [], [], budgets=True)


def every_thirty_seconds(now: datetime) -> datetime:
    return now + timedelta(seconds=30)


EXPIRE_LEASES_JOB = JobSpec(kind="leases.expire", handler=expire_job, next_run=every_thirty_seconds)
