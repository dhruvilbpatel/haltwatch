"""Live updates for the dashboard: one Server-Sent Events stream per open workspace."""

import functools
import uuid
import weakref
from typing import cast

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from haltwatch_server.api.deps import DbSession
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.auth.sessions import COOKIE_NAME, resolve_session
from haltwatch_server.clock import utcnow
from haltwatch_server.db.scoped import get_workspace_for_user
from haltwatch_server.errors import NotFoundError, RateLimitedError
from haltwatch_server.live.hub import ChangeHub, TooManyStreams
from haltwatch_server.live.stream import StreamTiming, event_stream

router = APIRouter(prefix="/api/workspaces/{workspace_id}", tags=["live"])

STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

# Failures that mean "the database can't be asked right now", not "access is gone".
DATABASE_UNAVAILABLE = (DBAPIError, PoolTimeoutError, OSError, TimeoutError)

log = structlog.get_logger(__name__)


async def session_allows(
    sessionmaker: async_sessionmaker[AsyncSession], token: str, workspace_id: uuid.UUID
) -> bool:
    """Whether the session is still live and its user still a member of the workspace.

    While the database is unreachable the answer is yes, until the next check: streams stay
    open with pings and resync once it is back (spec section 7).
    """
    try:
        return await _check_session(sessionmaker, token, workspace_id)
    except DATABASE_UNAVAILABLE as exc:
        log.warning("live_recheck_unavailable", error=type(exc).__name__)
        return True


async def _check_session(
    sessionmaker: async_sessionmaker[AsyncSession], token: str, workspace_id: uuid.UUID
) -> bool:
    async with sessionmaker() as db:
        resolved = await resolve_session(db, token, now=utcnow())
        if resolved is None:
            return False
        _, user = resolved
        try:
            await get_workspace_for_user(db, user, workspace_id)
        except NotFoundError:
            return False
        return True


@router.get("/events")
async def workspace_events(
    workspace_id: uuid.UUID, current: AuthUser, request: Request, db: DbSession
) -> StreamingResponse:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    # Read these before the rollback below, which expires every loaded instance.
    ws_id, user_id = access.workspace.id, current.user.id
    hub = cast(ChangeHub, request.app.state.hub)
    try:
        subscription = hub.subscribe(str(ws_id), str(user_id))
    except TooManyStreams as exc:
        raise RateLimitedError("Too many open live streams", retry_after=10) from exc
    try:
        # The stream may stay open for hours: give the connection back to the pool now.
        await db.rollback()
        sessionmaker = cast(async_sessionmaker[AsyncSession], request.app.state.sessionmaker)
        stream = event_stream(
            subscription,
            still_allowed=functools.partial(
                session_allows, sessionmaker, request.cookies[COOKIE_NAME], ws_id
            ),
            is_disconnected=request.is_disconnected,
            timing=cast(StreamTiming, request.app.state.stream_timing),
        )
    except BaseException:
        subscription.close()
        raise
    # If the client leaves before the body starts, the generator never runs its `finally`;
    # releasing the slot when the generator is garbage-collected covers that case.
    weakref.finalize(stream, subscription.close)
    return StreamingResponse(stream, media_type="text/event-stream", headers=STREAM_HEADERS)
