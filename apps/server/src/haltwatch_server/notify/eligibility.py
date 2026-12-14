"""Who may receive a workspace's alerts and act on them.

Checked when a message is sent and again when a button is tapped; never cached, so a
demoted, removed or disabled owner drops out at once."""

import uuid
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import (
    AlertPreference,
    Incident,
    NotificationChannel,
    User,
    Workspace,
    WorkspaceMember,
)
from haltwatch_server.db.models.notify import DEFAULT_MUTED, PREFERENCE_KEYS


def preference_key(incident: Incident) -> str:
    return key_for(incident.type, incident.dedupe_key)


def key_for(type: str, dedupe_key: str | None) -> str:
    """The preference key of an incident with this type and dedupe key."""
    if type == "budget_exceeded" and (dedupe_key or "").startswith("budget_soft:"):
        return "budget_soft"
    return type if type in PREFERENCE_KEYS else "other"


def _owner_join(workspace_id: uuid.UUID) -> ColumnElement[bool]:
    """Conditions that make NotificationChannel's user an active owner of the workspace."""
    return and_(
        WorkspaceMember.user_id == User.id,
        WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.role == "owner",
    )


async def active_channel(
    db: AsyncSession, user_id: uuid.UUID, type: str = "telegram"
) -> NotificationChannel | None:
    return await db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.user_id == user_id,
            NotificationChannel.type == type,
            NotificationChannel.unlinked_at.is_(None),
        )
    )


async def is_owner(db: AsyncSession, user_id: uuid.UUID, workspace_id: uuid.UUID) -> bool:
    found = await db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .join(User, User.id == WorkspaceMember.user_id)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.role == "owner",
            User.disabled_at.is_(None),
            User.organization_id == Workspace.organization_id,
            Workspace.archived_at.is_(None),
        )
    )
    return bool(found)


async def can_act(db: AsyncSession, channel: NotificationChannel, workspace_id: uuid.UUID) -> bool:
    return channel.unlinked_at is None and await is_owner(db, channel.user_id, workspace_id)


async def can_receive(
    db: AsyncSession, channel: NotificationChannel, workspace_id: uuid.UUID
) -> bool:
    return channel.enabled and await can_act(db, channel, workspace_id)


def _eligible_channels(workspace_id: uuid.UUID) -> Select[Any]:
    return (
        select(NotificationChannel)
        .join(User, User.id == NotificationChannel.user_id)
        .join(WorkspaceMember, _owner_join(workspace_id))
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(
            NotificationChannel.unlinked_at.is_(None),
            NotificationChannel.enabled.is_(True),
            User.disabled_at.is_(None),
            User.organization_id == Workspace.organization_id,
            Workspace.archived_at.is_(None),
        )
    )


async def recipients(
    db: AsyncSession, workspace_id: uuid.UUID, key: str
) -> list[NotificationChannel]:
    default_on = key not in DEFAULT_MUTED
    stmt = (
        _eligible_channels(workspace_id)
        .outerjoin(
            AlertPreference,
            and_(
                AlertPreference.user_id == User.id,
                AlertPreference.workspace_id == workspace_id,
            ),
        )
        .where(
            or_(
                and_(AlertPreference.user_id.is_(None), literal(default_on)),
                and_(
                    AlertPreference.enabled.is_(True),
                    ~AlertPreference.muted_types.contains([key]),
                ),
            )
        )
        .order_by(NotificationChannel.id)
    )
    return list(await db.scalars(stmt))


async def owners_linked(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    subquery = _eligible_channels(workspace_id).subquery()
    return int(await db.scalar(select(func.count()).select_from(subquery)) or 0)


async def approval_recipients(
    db: AsyncSession, workspace_id: uuid.UUID
) -> list[NotificationChannel]:
    """Owners with an active, enabled channel whose alerts are on for this workspace.
    Per-type mutes don't apply: approvals are not an incident type."""
    stmt = (
        _eligible_channels(workspace_id)
        .outerjoin(
            AlertPreference,
            and_(
                AlertPreference.user_id == User.id,
                AlertPreference.workspace_id == workspace_id,
            ),
        )
        .where(or_(AlertPreference.user_id.is_(None), AlertPreference.enabled.is_(True)))
        .order_by(NotificationChannel.id)
    )
    return list(await db.scalars(stmt))
