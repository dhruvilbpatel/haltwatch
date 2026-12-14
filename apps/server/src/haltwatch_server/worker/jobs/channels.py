"""channels.cleanup: drop expired link codes and action tokens."""

from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ActionToken, ChannelLinkCode, Job
from haltwatch_server.worker.registry import JobSpec

KEEP = timedelta(days=30)
BATCH = 1000


async def cleanup_channels(db: AsyncSession, job: Job) -> None:
    cutoff = utcnow() - KEEP
    for model in (ActionToken, ChannelLinkCode):
        while True:
            ids = list(
                await db.scalars(select(model.id).where(model.expires_at < cutoff).limit(BATCH))
            )
            if not ids:
                break
            await db.execute(delete(model).where(model.id.in_(ids)))
            if len(ids) < BATCH:
                break


def _next_day(now: datetime) -> datetime:
    return now + timedelta(days=1)


CHANNELS_CLEANUP_JOB = JobSpec(
    kind="channels.cleanup", handler=cleanup_channels, next_run=_next_day
)
