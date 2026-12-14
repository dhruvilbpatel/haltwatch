import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD, MakeApiKey, MakeOrg, MakeUser
from haltwatch_server.db.models import User
from helpers import sign_in

NEW_PASSWORD = "a brand new password"


async def test_login_records_last_login_and_reports_the_flag(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    user = await make_user(org)
    user.must_change_password = True
    await db.flush()
    response = await client.post(
        "/api/auth/login", json={"email": user.email, "password": DEFAULT_PASSWORD}
    )
    assert response.status_code == 200
    assert response.json()["must_change_password"] is True
    await db.refresh(user)
    assert user.last_login_at is not None


async def test_flag_blocks_other_routes_until_the_password_changes(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    user = await make_user(org, workspace_role="viewer")
    user.must_change_password = True
    await db.flush()
    await sign_in(client, user.email)

    me = await client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["must_change_password"] is True

    blocked = await client.get(f"/api/workspaces/{org.workspace_id}")
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "password_change_required"
    assert (await client.get("/api/workspaces")).status_code == 403

    changed = await client.post(
        "/api/auth/password",
        json={"current_password": DEFAULT_PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert changed.status_code == 204
    await db.refresh(user)
    assert user.must_change_password is False
    assert (await client.get(f"/api/workspaces/{org.workspace_id}")).status_code == 200
    assert (await client.get("/api/auth/me")).json()["user"]["must_change_password"] is False


async def test_logout_works_while_flagged(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    user = await make_user(org)
    user.must_change_password = True
    await db.flush()
    await sign_in(client, user.email)
    assert (await client.post("/api/auth/logout", json={})).status_code == 204
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_api_keys_are_not_affected_by_the_flag(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    owner.must_change_password = True
    await db.flush()
    response = await client.get("/v1/whoami", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 200


async def test_new_password_must_differ_from_the_current_one(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.post(
        "/api/auth/password",
        json={"current_password": DEFAULT_PASSWORD, "new_password": DEFAULT_PASSWORD},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
