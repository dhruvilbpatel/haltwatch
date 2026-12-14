"""Sign-in sessions: a random token in the cookie, only its hash in the database."""

import hashlib
import secrets
import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import User, UserSession
from haltwatch_server.db.models.base import IPAddress

COOKIE_NAME = "haltwatch_session"
LAST_SEEN_UPDATE_INTERVAL = timedelta(minutes=1)
USER_AGENT_MAX_LENGTH = 512


def hash_session_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def create_session(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    ttl: timedelta,
    ip: IPAddress | None,
    user_agent: str | None,
    now: datetime,
) -> tuple[UserSession, str]:
    token = secrets.token_urlsafe(32)
    session = UserSession(
        user_id=user_id,
        token_hash=hash_session_token(token),
        expires_at=now + ttl,
        last_seen_at=now,
        ip=ip,
        user_agent=user_agent[:USER_AGENT_MAX_LENGTH] if user_agent else None,
    )
    db.add(session)
    await db.flush()
    return session, token


async def resolve_session(
    db: AsyncSession, token: str, *, now: datetime
) -> tuple[UserSession, User] | None:
    """Find a live session for this token. Refreshes last_seen_at at most once a minute."""
    result = await db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(
            UserSession.token_hash == hash_session_token(token),
            UserSession.expires_at > now,
            User.disabled_at.is_(None),
        )
    )
    row = result.first()
    if row is None:
        return None
    session, user = row
    if now - session.last_seen_at >= LAST_SEEN_UPDATE_INTERVAL:
        session.last_seen_at = now
    return session, user


async def delete_session(db: AsyncSession, session_id: uuid.UUID) -> None:
    await db.execute(delete(UserSession).where(UserSession.id == session_id))


async def delete_other_sessions(
    db: AsyncSession, *, user_id: uuid.UUID, keep_session_id: uuid.UUID
) -> None:
    await db.execute(
        delete(UserSession).where(UserSession.user_id == user_id, UserSession.id != keep_session_id)
    )
