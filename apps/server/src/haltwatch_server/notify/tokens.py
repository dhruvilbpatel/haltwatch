"""Action tokens: one per button per rendering of a message.

Only a SHA-256 hash is stored; the plain token travels in the button's callback data."""

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import ActionToken

TOKEN_TTL = timedelta(days=7)
CONFIRM_TTL = timedelta(seconds=60)
CONFIRM_ACTIONS = frozenset({"kill_confirm", "resume_confirm", "cancel"})


def new_token() -> str:
    return secrets.token_urlsafe(16)  # 22 characters, so "a:<token>" is 24 bytes


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def mint(
    db: AsyncSession,
    *,
    notification_id: uuid.UUID,
    action: str,
    incident_id: uuid.UUID | None,
    agent_id: uuid.UUID | None,
    now: datetime,
    approval_request_id: uuid.UUID | None = None,
    expires_at: datetime | None = None,
) -> str:
    token = new_token()
    ttl = CONFIRM_TTL if action in CONFIRM_ACTIONS else TOKEN_TTL
    db.add(
        ActionToken(
            token_hash=hash_token(token),
            notification_id=notification_id,
            action=action,
            incident_id=incident_id,
            agent_id=agent_id,
            approval_request_id=approval_request_id,
            created_at=now,
            expires_at=expires_at if expires_at is not None else now + ttl,
        )
    )
    await db.flush()
    return token


async def void_open(db: AsyncSession, notification_id: uuid.UUID, now: datetime) -> int:
    result = await db.execute(
        update(ActionToken)
        .where(
            ActionToken.notification_id == notification_id,
            ActionToken.voided_at.is_(None),
            ActionToken.used_at.is_(None),
        )
        .values(voided_at=now)
        .execution_options(synchronize_session=False)
    )
    return cast(CursorResult[Any], result).rowcount


async def find_for_update(db: AsyncSession, token: str) -> ActionToken | None:
    return await db.scalar(
        select(ActionToken)
        .where(ActionToken.token_hash == hash_token(token))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
