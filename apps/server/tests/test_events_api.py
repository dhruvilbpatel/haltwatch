import asyncio
import functools
import json
import socket
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server.api.app import create_app
from haltwatch_server.api.deps import get_db
from haltwatch_server.api.events import session_allows
from haltwatch_server.auth.sessions import create_session
from haltwatch_server.clock import utcnow
from haltwatch_server.config import Settings
from haltwatch_server.db.models import UserSession, WorkspaceMember
from haltwatch_server.live.hub import ChangeHub
from haltwatch_server.live.signals import CHANNEL, build_payload
from haltwatch_server.live.stream import StreamTiming, event_stream
from haltwatch_server.onboarding import create_org
from helpers import sign_in


def events_url(workspace_id: uuid.UUID) -> str:
    return f"/api/workspaces/{workspace_id}/events"


async def test_signed_out_is_401(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    assert (await client.get(events_url(org.workspace_id))).status_code == 401


async def test_non_members_get_404(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org, other = await make_org(), await make_org()
    await sign_in(client, org.owner_email)
    assert (await client.get(events_url(other.workspace_id))).status_code == 404


async def test_the_eleventh_stream_is_429(
    app: FastAPI, client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    hub: ChangeHub = app.state.hub
    for _ in range(10):
        hub.subscribe(str(org.workspace_id), str(org.owner_id))
    await sign_in(client, org.owner_email)
    response = await client.get(events_url(org.workspace_id))
    assert response.status_code == 429
    assert response.headers["retry-after"] == "10"


async def test_a_flagged_user_cannot_stream(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    user = await make_user(org)
    await sign_in(client, user.email)
    user.must_change_password = True
    await db.flush()
    response = await client.get(events_url(org.workspace_id))
    assert response.status_code == 403


# --- session_allows, against committed data -------------------------------------------


async def test_session_allows_follows_the_session_and_membership(
    committed_sessions: async_sessionmaker[AsyncSession],
) -> None:
    tag = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Stream {tag}",
            owner_email=f"stream-{tag}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        session, token = await create_session(
            db, user_id=org.owner_id, ttl=timedelta(hours=1), ip=None, user_agent=None, now=utcnow()
        )
        await db.commit()
    assert await session_allows(committed_sessions, token, org.workspace_id) is True
    assert await session_allows(committed_sessions, "wrong-token", org.workspace_id) is False
    assert await session_allows(committed_sessions, token, uuid.uuid4()) is False

    async with committed_sessions() as db:  # removed from the workspace
        member = await db.get(WorkspaceMember, (org.workspace_id, org.owner_id))
        assert member is not None
        await db.delete(member)
        await db.commit()
    assert await session_allows(committed_sessions, token, org.workspace_id) is False

    async with committed_sessions() as db:  # back in the workspace, but signed out
        db.add(WorkspaceMember(workspace_id=org.workspace_id, user_id=org.owner_id, role="owner"))
        await db.execute(delete(UserSession).where(UserSession.id == session.id))
        await db.commit()
    assert await session_allows(committed_sessions, token, org.workspace_id) is False


# --- end to end through a real server -------------------------------------------------


async def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:  # noqa: ASYNC109
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.02)


async def read_event(lines: AsyncIterator[str]) -> tuple[str, Any]:
    name, data = "message", None
    async for line in lines:
        if line.startswith(":"):
            continue
        if line == "":
            if data is not None:
                return name, data
            continue
        field, _, value = line.partition(": ")
        if field == "event":
            name = value
        elif field == "data":
            data = json.loads(value)
    raise AssertionError("the stream ended")


async def test_a_committed_change_reaches_the_browser(
    settings: Settings, db: AsyncSession, make_org: MakeOrg, engine: AsyncEngine
) -> None:
    org = await make_org()
    app = create_app(settings)

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_db] = override_db
    app.state.stream_timing = StreamTiming(coalesce=0.05, ping=5, recheck=3600)
    server = uvicorn.Server(
        uvicorn.Config(app, lifespan="on", log_level="warning", timeout_graceful_shutdown=2)
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await wait_until(lambda: server.started)
        await wait_until(lambda: app.state.hub.connected)
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            await sign_in(client, org.owner_email)
            async with client.stream("GET", events_url(org.workspace_id)) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                assert response.headers["cache-control"] == "no-cache"
                lines = response.aiter_lines()
                assert await anext(lines) == "retry: 3000"
                agent_id = uuid.uuid4()
                async with engine.begin() as conn:
                    await conn.execute(
                        text("SELECT pg_notify(:channel, :body)"),
                        {
                            "channel": CHANNEL,
                            "body": build_payload(org.workspace_id, [agent_id], []),
                        },
                    )
                event = await asyncio.wait_for(read_event(lines), timeout=5)
                assert event == ("changes", {"agents": [str(agent_id)], "runs": []})
    finally:
        server.should_exit = True
        await task


# --- the database going away ----------------------------------------------------------


async def test_an_unreachable_database_keeps_the_stream_open_with_pings() -> None:
    # Nothing listens on port 1: every recheck fails to connect.
    unreachable = create_async_engine("postgresql+asyncpg://nobody:x@127.0.0.1:1/haltwatch_test")
    try:
        sessions = async_sessionmaker(unreachable, expire_on_commit=False)
        hub = ChangeHub(None)
        stream = event_stream(
            hub.subscribe(str(uuid.uuid4()), "u1"),
            still_allowed=functools.partial(session_allows, sessions, "token", uuid.uuid4()),
            is_disconnected=never_disconnected,
            timing=StreamTiming(coalesce=0.01, ping=0.1, recheck=0.05),
        )
        chunks = [await asyncio.wait_for(anext(stream), 5) for _ in range(4)]
        assert chunks == ["retry: 3000\n\n"] + [": ping\n\n"] * 3  # rechecks failed, still open
        await stream.aclose()
    finally:
        await unreachable.dispose()


async def never_disconnected() -> bool:
    return False
