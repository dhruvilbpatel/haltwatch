import hashlib
import re
import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server.auth.api_keys import KEY_PATTERN
from haltwatch_server.db.models import ApiKey, AuditLog

FULL_KEY = re.compile(r"^hwk_[a-z0-9]{8}_[A-Za-z0-9]{40}$")


async def sign_in(client: httpx.AsyncClient, email: str) -> None:
    response = await client.post(
        "/api/auth/login", json={"email": email, "password": DEFAULT_PASSWORD}
    )
    assert response.status_code == 200, response.text


def keys_url(workspace_id: uuid.UUID) -> str:
    return f"/api/workspaces/{workspace_id}/api-keys"


async def new_key(
    client: httpx.AsyncClient, workspace_id: uuid.UUID, name: str = "agent-1"
) -> dict[str, str]:
    response = await client.post(keys_url(workspace_id), json={"name": name})
    assert response.status_code == 201, response.text
    return dict(response.json())


async def whoami(client: httpx.AsyncClient, authorization: str | None) -> httpx.Response:
    headers = {"Authorization": authorization} if authorization is not None else {}
    return await client.get("/v1/whoami", headers=headers)


async def test_create_returns_the_full_key_once(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    assert FULL_KEY.match(created["key"])
    assert created["prefix"] == created["key"][4:12]
    assert created["scopes"] == ["agent"]

    stored = await db.get_one(ApiKey, uuid.UUID(created["id"]))
    assert stored.key_hash == hashlib.sha256(created["key"].encode()).digest()
    assert created["key"].encode() not in stored.key_hash

    listing = await client.get(keys_url(org.workspace_id))
    assert "key" not in listing.json()[0]
    assert created["key"] not in listing.text
    audit = (
        await db.execute(select(AuditLog).where(AuditLog.action == "api_key.created"))
    ).scalar_one()
    assert audit.details == {"prefix": created["prefix"], "name": "agent-1"}


async def test_whoami_with_a_valid_key(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    response = await whoami(client, f"Bearer {created['key']}")
    assert response.status_code == 200
    assert response.json() == {
        "workspace_id": str(org.workspace_id),
        "workspace_name": "Main",
        "key_prefix": created["prefix"],
        "scopes": ["agent"],
    }
    stored = await db.get_one(ApiKey, uuid.UUID(created["id"]))
    assert stored.last_used_at is not None


async def test_lowercase_bearer_scheme_works(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    assert (await whoami(client, f"bearer {created['key']}")).status_code == 200


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Bearer    ",
        "Basic dXNlcjpwYXNz",
        "Bearer hwk_short",
        "Bearer hwk_abcdefgh_" + "A" * 39,
        "Token hwk_abcdefgh_" + "A" * 40,
    ],
)
async def test_malformed_authorization_is_401(
    client: httpx.AsyncClient, authorization: str | None
) -> None:
    response = await whoami(client, authorization)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


async def test_right_prefix_with_wrong_secret_is_401(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    forged = created["key"][:13] + ("B" if created["key"][13] != "B" else "C") + created["key"][14:]
    assert KEY_PATTERN.fullmatch(forged)
    assert (await whoami(client, f"Bearer {forged}")).status_code == 401


async def test_revoked_key_stops_working_immediately(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    url = f"{keys_url(org.workspace_id)}/{created['id']}/revoke"
    first = await client.post(url, json={})
    assert first.status_code == 200
    assert first.json()["revoked_at"] is not None
    second = await client.post(url, json={})
    assert second.json()["revoked_at"] == first.json()["revoked_at"]
    assert (await whoami(client, f"Bearer {created['key']}")).status_code == 401
    revoked = (
        (await db.execute(select(AuditLog).where(AuditLog.action == "api_key.revoked")))
        .scalars()
        .all()
    )
    assert len(revoked) == 1


async def test_keys_of_an_archived_workspace_stop_working(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    await client.post(f"/api/workspaces/{org.workspace_id}/archive", json={})
    assert (await whoami(client, f"Bearer {created['key']}")).status_code == 401


async def test_keys_are_isolated_between_organizations(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    mine = await make_org()
    theirs = await make_org()
    await sign_in(client, theirs.owner_email)
    their_key = await new_key(client, theirs.workspace_id)
    await client.post("/api/auth/logout", json={})

    await sign_in(client, mine.owner_email)
    assert (await client.get(keys_url(theirs.workspace_id))).status_code == 404
    assert (await client.post(keys_url(theirs.workspace_id), json={"name": "x"})).status_code == 404
    revoke = f"{keys_url(mine.workspace_id)}/{their_key['id']}/revoke"
    assert (await client.post(revoke, json={})).status_code == 404
    who = (await whoami(client, f"Bearer {their_key['key']}")).json()
    assert who["workspace_id"] == str(theirs.workspace_id)


async def test_viewer_lists_but_cannot_create_or_revoke(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    await client.post("/api/auth/logout", json={})

    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    assert (await client.get(keys_url(org.workspace_id))).status_code == 200
    assert (await client.post(keys_url(org.workspace_id), json={"name": "x"})).status_code == 403
    revoke = f"{keys_url(org.workspace_id)}/{created['id']}/revoke"
    assert (await client.post(revoke, json={})).status_code == 403


async def test_an_api_key_is_not_a_dashboard_session(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = await new_key(client, org.workspace_id)
    await client.post("/api/auth/logout", json={})
    response = await client.get(
        "/api/auth/me", headers={"Authorization": f"Bearer {created['key']}"}
    )
    assert response.status_code == 401
