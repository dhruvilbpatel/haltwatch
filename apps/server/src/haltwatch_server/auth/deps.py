"""Dependencies that identify the caller: a signed-in person or an agent's API key."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from haltwatch_server.api.deps import DbSession
from haltwatch_server.auth.api_keys import ApiKeyContext, authenticate_api_key
from haltwatch_server.auth.password_gate import enforce_password_gate
from haltwatch_server.auth.sessions import COOKIE_NAME, resolve_session
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import User, UserSession
from haltwatch_server.errors import UnauthorizedError


@dataclass(frozen=True)
class CurrentUser:
    user: User
    session: UserSession


async def get_current_user(request: Request, db: DbSession) -> CurrentUser:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise UnauthorizedError()
    resolved = await resolve_session(db, token, now=utcnow())
    if resolved is None:
        raise UnauthorizedError()
    session, user = resolved
    if db.dirty:  # last_seen_at was refreshed
        await db.commit()
    enforce_password_gate(request, user)
    return CurrentUser(user=user, session=session)


AuthUser = Annotated[CurrentUser, Depends(get_current_user)]


async def get_current_api_key(request: Request, db: DbSession) -> ApiKeyContext:
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    credentials = credentials.strip()
    if scheme.lower() != "bearer" or not credentials:
        raise UnauthorizedError("Invalid API key")
    context = await authenticate_api_key(db, credentials, now=utcnow())
    if context is None:
        raise UnauthorizedError("Invalid API key")
    if db.dirty:  # last_used_at was refreshed
        await db.commit()
    return context


AgentKey = Annotated[ApiKeyContext, Depends(get_current_api_key)]
