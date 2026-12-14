from collections.abc import AsyncIterator

import httpx
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from haltwatch_server.api.app import create_app
from haltwatch_server.api.deps import get_db
from haltwatch_server.config import Settings
from haltwatch_server.db.migrations import head_revision


async def test_healthz(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_readyz_when_schema_is_current(client: httpx.AsyncClient) -> None:
    response = await client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "revision": head_revision()}


async def test_readyz_when_schema_is_behind(client: httpx.AsyncClient, db: AsyncSession) -> None:
    await db.execute(text("UPDATE alembic_version SET version_num = 'old'"))
    response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "not_ready"


async def test_readyz_when_database_is_unreachable(settings: Settings) -> None:
    app = create_app(settings)
    dead = create_async_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")

    async def unreachable_db() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(dead) as session:
            yield session

    app.dependency_overrides[get_db] = unreachable_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/readyz")
    await dead.dispose()
    assert response.status_code == 503


async def test_unknown_route_uses_error_shape(client: httpx.AsyncClient) -> None:
    response = await client.get("/nope")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["request_id"] == response.headers["x-request-id"]


async def test_request_id_is_echoed_when_sane(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz", headers={"X-Request-ID": "abc-123"})
    assert response.headers["x-request-id"] == "abc-123"


async def test_request_id_is_replaced_when_not_sane(client: httpx.AsyncClient) -> None:
    response = await client.get("/healthz", headers={"X-Request-ID": "bad id with spaces"})
    assert response.headers["x-request-id"] != "bad id with spaces"
    assert len(response.headers["x-request-id"]) == 32


async def test_unexpected_error_hides_details(app: FastAPI, client: httpx.AsyncClient) -> None:
    async def boom() -> None:
        raise RuntimeError("secret internal detail")

    app.add_api_route("/boom", boom)
    response = await client.get("/boom", headers={"X-Request-ID": "abc-123"})
    assert response.status_code == 500
    body = response.json()
    assert response.headers["x-request-id"] == "abc-123"
    assert body["error"]["request_id"] == "abc-123"
    assert body["error"]["code"] == "internal_error"
    assert "secret" not in response.text
    assert body["error"]["request_id"]


async def test_api_writes_require_json(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/api/anything",
        content="email=x",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 415
    assert response.json()["error"]["code"] == "unsupported_media_type"


async def test_docs_can_be_turned_off(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"api_docs": False}))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404


def test_throughput_limiters_follow_the_settings(settings: Settings) -> None:
    app = create_app(
        settings.model_copy(
            update={"control_rate": 7, "approval_rate": 3, "ingest_rate": 50, "api_workers": 2}
        )
    )
    state = app.state
    assert (state.control_limiter.rate, state.control_limiter.capacity) == (7, 70)
    assert (state.approval_limiter.rate, state.approval_limiter.capacity) == (3, 18)
    assert (state.ingest_limiter.rate, state.ingest_limiter.capacity) == (50, 500)


def test_security_limiters_are_split_across_workers(settings: Settings) -> None:
    state = create_app(settings.model_copy(update={"api_workers": 2})).state
    assert state.login_limiter.max_failures == 3
    assert state.login_ip_limiter.max_failures == 15
    assert state.password_limiter.max_failures == 3
    assert state.link_code_limiter.capacity == 5
    assert state.link_code_limiter.rate == 10 / 3600 / 2
    assert state.test_message_limiter.capacity == 3
    assert state.test_message_limiter.rate == 5 / 600 / 2


def test_one_worker_keeps_every_limit(settings: Settings) -> None:
    state = create_app(settings).state
    assert [state.login_limiter.max_failures, state.login_ip_limiter.max_failures] == [5, 30]
    assert state.password_limiter.max_failures == 5
    assert (state.control_limiter.rate, state.control_limiter.capacity) == (20, 200)
    assert (state.approval_limiter.rate, state.approval_limiter.capacity) == (10, 60)
    assert (state.ingest_limiter.rate, state.ingest_limiter.capacity) == (500, 5000)
    assert (state.link_code_limiter.rate, state.link_code_limiter.capacity) == (10 / 3600, 10)
    assert (state.test_message_limiter.rate, state.test_message_limiter.capacity) == (5 / 600, 5)
