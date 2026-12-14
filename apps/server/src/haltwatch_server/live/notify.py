"""Queuing a change signal inside the caller's transaction."""

import uuid
from collections.abc import Iterable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.live.signals import CHANNEL, build_payload


async def notify_changes(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    agent_ids: Iterable[uuid.UUID],
    run_ids: Iterable[uuid.UUID],
    *,
    incident_ids: Iterable[uuid.UUID] = (),
    budgets: bool = False,
    approval_ids: Iterable[uuid.UUID] = (),
) -> None:
    """Postgres delivers the signal when the transaction commits, and never if it rolls back."""
    payload = build_payload(workspace_id, agent_ids, run_ids, incident_ids, budgets, approval_ids)
    await db.execute(select(func.pg_notify(CHANNEL, payload)))
