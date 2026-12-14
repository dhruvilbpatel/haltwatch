"""The single way to write to the append-only audit log."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import AuditLog
from haltwatch_server.db.models.base import IPAddress


async def record(
    db: AsyncSession,
    *,
    action: str,
    actor_type: str,
    organization_id: uuid.UUID | None = None,
    workspace_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    ip: IPAddress | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Add an audit entry to the session. The caller commits it with its own changes."""
    db.add(
        AuditLog(
            organization_id=organization_id,
            workspace_id=workspace_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip=ip,
            details=details or {},
        )
    )
