from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD, MakeOrg
from haltwatch_server.api.app import create_app
from haltwatch_server.api.deps import get_db
from haltwatch_server.auth.sessions import COOKIE_NAME, create_session
from haltwatch_server.clock import utcnow
from haltwatch_server.config import Settings
from haltwatch_server.db.models import AuditLog, User, UserSession

LOGIN = "/api/auth/login"


async def login(
    client: httpx.AsyncClient, email: str, password: str = DEFAULT_PASSWORD
) -> httpx.Response:
    return await client.post(LOGIN, json={"email": email, "password": password})


async def audit_actions(db: AsyncSession) -> list[str]:
    return list(
        (
            await db.execute(select(AuditLog.action).order_by(AuditLog.occurred_at, AuditLog.id))
        ).scalars()
    )


async def test_login_sets_a_safe_cookie(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    response = await login(client, org.owner_email)
    assert response.status_code == 200
    assert response.json()["email"] == org.owner_email
    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith(f"{COOKIE_NAME}=")
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "path=/" in cookie
    assert "; secure" not in cookie  # tests run with cookie_secure=False
    assert "auth.login_succeeded" in await audit_actions(db)


async def test_cookie_is_secure_by_default(
    settings: Settings, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    app = create_app(settings.model_copy(update={"cookie_secure": True}))

    async def override_db():  # type: ignore[no-untyped-def]
        yield db

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await login(client, org.owner_email)
    assert "; secure" in response.headers["set-cookie"].lower()


async def test_email_is_matched_ignoring_case_and_spaces(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    response = await login(client, f"  {org.owner_email.upper()}  ")
    assert response.status_code == 200


async def test_wrong_password_is_rejected_and_audited(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    response = await login(client, org.owner_email, "wrong password!!")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    entry = (
        await db.execute(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
    ).scalar_one()
    assert entry.organization_id == org.organization_id
    assert entry.details == {"email": org.owner_email}


async def test_unknown_email_is_rejected_and_audited(
    client: httpx.AsyncClient, db: AsyncSession
) -> None:
    response = await login(client, "nobody@example.com")
    assert response.status_code == 401
    entry = (
        await db.execute(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
    ).scalar_one()
    assert entry.organization_id is None


async def test_oversized_password_is_rejected_before_hashing(client: httpx.AsyncClient) -> None:
    response = await login(client, "someone@example.com", "x" * 1_000_000)
    assert response.status_code == 422


async def test_sixth_failure_in_a_minute_is_rate_limited(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    for _ in range(5):
        assert (await login(client, org.owner_email, "wrong password!!")).status_code == 401
    response = await login(client, org.owner_email)  # even the right password
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limited"


async def test_me_requires_a_session(client: httpx.AsyncClient) -> None:
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_me_returns_user_and_workspaces(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await login(client, org.owner_email)
    body = (await client.get("/api/auth/me")).json()
    assert body["user"]["id"] == str(org.owner_id)
    assert body["workspaces"] == [
        {"id": str(org.workspace_id), "name": "Main", "kind": "internal", "role": "owner"}
    ]


async def test_expired_session_is_rejected(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    _, token = await create_session(
        db,
        user_id=org.owner_id,
        ttl=timedelta(hours=1),
        ip=None,
        user_agent=None,
        now=utcnow() - timedelta(hours=2),
    )
    client.cookies.set(COOKIE_NAME, token)
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_disabled_user_cannot_sign_in_or_use_a_session(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await login(client, org.owner_email)
    user = await db.get_one(User, org.owner_id)
    user.disabled_at = utcnow()
    await db.flush()
    assert (await client.get("/api/auth/me")).status_code == 401
    assert (await login(client, org.owner_email)).status_code == 401


async def test_logout_ends_the_session(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await login(client, org.owner_email)
    response = await client.post("/api/auth/logout", json={})
    assert response.status_code == 204
    assert (await client.get("/api/auth/me")).status_code == 401
    assert await db.scalar(select(func.count()).select_from(UserSession)) == 0
    assert "auth.logout" in await audit_actions(db)


async def test_password_change_keeps_this_session_and_ends_others(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await create_session(
        db, user_id=org.owner_id, ttl=timedelta(hours=1), ip=None, user_agent=None, now=utcnow()
    )
    await login(client, org.owner_email)
    response = await client.post(
        "/api/auth/password",
        json={"current_password": DEFAULT_PASSWORD, "new_password": "a brand new password"},
    )
    assert response.status_code == 204
    assert (await client.get("/api/auth/me")).status_code == 200
    assert await db.scalar(select(func.count()).select_from(UserSession)) == 1
    assert (await login(client, org.owner_email)).status_code == 401
    assert (await login(client, org.owner_email, "a brand new password")).status_code == 200
    assert "auth.password_changed" in await audit_actions(db)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"current_password": "wrong password!!", "new_password": "a brand new password"}, 403),
        ({"current_password": DEFAULT_PASSWORD, "new_password": "short"}, 422),
    ],
)
async def test_password_change_rejections(
    client: httpx.AsyncClient, make_org: MakeOrg, body: dict[str, str], status: int
) -> None:
    org = await make_org()
    await login(client, org.owner_email)
    assert (await client.post("/api/auth/password", json=body)).status_code == status


def test_app_fixture_is_used(app: FastAPI) -> None:
    assert app.state.login_limiter is not None
