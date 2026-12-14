"""Creating runs: one per trace of one agent."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Run
from haltwatch_server.errors import InvalidInputError

PAST_WINDOW = timedelta(hours=48)
FUTURE_WINDOW = timedelta(minutes=10)


def check_start_window(started_at: datetime, now: datetime) -> None:
    """Raise InvalidInputError unless started_at is in the PAST_WINDOW..FUTURE_WINDOW range."""
    try:
        in_window = now - PAST_WINDOW <= started_at.astimezone(UTC) <= now + FUTURE_WINDOW
    except (OverflowError, ValueError):  # an offset pushes it outside the datetime range
        in_window = False
    if not in_window:
        raise InvalidInputError("started_at must be within the last 48 hours and not in the future")


async def upsert_run(
    db: AsyncSession,
    *,
    agent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    trace_id: str,
    started_at: datetime,
    trigger: str | None = None,
) -> uuid.UUID:
    """The run's ID, creating it as `running` if needed. Locks the run's row.

    An existing run keeps its status and first trigger; its start only moves earlier.
    """
    stmt = insert(Run).values(
        agent_id=agent_id,
        workspace_id=workspace_id,
        trace_id=trace_id,
        started_at=started_at,
        trigger=trigger,
    )
    upsert = stmt.on_conflict_do_update(
        index_elements=[Run.agent_id, Run.trace_id],
        set_={
            "started_at": func.least(Run.started_at, stmt.excluded.started_at),
            "trigger": func.coalesce(Run.trigger, stmt.excluded.trigger),
        },
    ).returning(Run.id)
    run_id: uuid.UUID = (await db.execute(upsert)).scalar_one()
    return run_id


async def upsert_run_status(
    db: AsyncSession,
    *,
    agent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    trace_id: str,
    started_at: datetime,
    trigger: str | None = None,
) -> tuple[uuid.UUID, str]:
    """upsert_run, also returning the run's status from the same statement (the lease path)."""
    stmt = insert(Run).values(
        agent_id=agent_id,
        workspace_id=workspace_id,
        trace_id=trace_id,
        started_at=started_at,
        trigger=trigger,
    )
    upsert = stmt.on_conflict_do_update(
        index_elements=[Run.agent_id, Run.trace_id],
        set_={
            "started_at": func.least(Run.started_at, stmt.excluded.started_at),
            "trigger": func.coalesce(Run.trigger, stmt.excluded.trigger),
        },
    ).returning(Run.id, Run.status)
    run_id, status = (await db.execute(upsert)).one()
    return run_id, status
