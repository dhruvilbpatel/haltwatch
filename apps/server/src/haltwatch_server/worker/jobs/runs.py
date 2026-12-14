"""runs.close_abandoned: close runs whose root span never arrived."""

import uuid
from collections import defaultdict
from datetime import datetime, timedelta

import structlog
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job, Run
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.worker.registry import JobSpec

log = structlog.get_logger(__name__)

ABANDON_AFTER = timedelta(hours=1)


async def close_abandoned_runs(db: AsyncSession, job: Job) -> None:
    rows = (
        await db.execute(
            update(Run)
            .where(Run.status == "running", Run.last_activity_at < utcnow() - ABANDON_AFTER)
            .values(status="abandoned", ended_at=Run.last_activity_at)
            .returning(Run.workspace_id, Run.agent_id, Run.id)
        )
    ).all()
    if not rows:
        return
    agents: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    runs: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for workspace_id, agent_id, run_id in rows:
        agents[workspace_id].add(agent_id)
        runs[workspace_id].add(run_id)
    for workspace_id in sorted(agents):
        await notify_changes(db, workspace_id, agents[workspace_id], runs[workspace_id])
    log.info("runs_abandoned", closed=len(rows))


def every_five_minutes(now: datetime) -> datetime:
    return now + timedelta(minutes=5)


CLOSE_ABANDONED_JOB = JobSpec(
    kind="runs.close_abandoned", handler=close_abandoned_runs, next_run=every_five_minutes
)
