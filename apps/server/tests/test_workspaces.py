import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server.db.models import AuditLog, Workspace

BASE = "/api/workspaces"


async def sign_in(client: httpx.AsyncClient, email: str) -> None:
    response = await client.post(
        "/api/auth/login", json={"email": email, "password": DEFAULT_PASSWORD}
    )
    assert response.status_code == 200, response.text


async def actions(db: AsyncSession, action: str) -> list[AuditLog]:
    return list((await db.execute(select(AuditLog).where(AuditLog.action == action))).scalars())


async def test_list_shows_my_workspaces(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    body = (await client.get(BASE)).json()
    assert [(w["id"], w["role"]) for w in body] == [(str(org.workspace_id), "owner")]


async def test_owner_creates_a_workspace(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.post(
        BASE, json={"name": "  Client X  ", "kind": "client", "currency": "USD"}
    )
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "Client X"
    assert body["kind"] == "client"
    assert body["currency"] == "USD"
    assert body["time_zone"] == "Asia/Kolkata"
    assert body["role"] == "owner"
    assert body["organization_id"] == str(org.organization_id)
    assert len(await actions(db, "workspace.created")) == 1


async def test_duplicate_name_conflicts(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.post(BASE, json={"name": "Main"})
    assert response.status_code == 409


async def test_only_the_organization_owner_creates_workspaces(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    member = await make_user(org, workspace_role="owner")
    await sign_in(client, member.email)
    assert (await client.post(BASE, json={"name": "New"})).status_code == 403


async def test_other_organizations_workspaces_are_invisible(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    mine = await make_org()
    theirs = await make_org()
    await sign_in(client, mine.owner_email)
    url = f"{BASE}/{theirs.workspace_id}"
    assert (await client.get(url)).status_code == 404
    assert (await client.patch(url, json={"name": "Hacked"})).status_code == 404
    assert (await client.post(f"{url}/archive", json={})).status_code == 404
    listed = {w["id"] for w in (await client.get(BASE)).json()}
    assert str(theirs.workspace_id) not in listed


async def test_workspace_without_membership_is_invisible(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    outsider = await make_user(org, workspace_role=None)
    await sign_in(client, outsider.email)
    assert (await client.get(f"{BASE}/{org.workspace_id}")).status_code == 404


async def test_created_workspace_belongs_to_my_organization(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    mine = await make_org()
    await make_org()
    await sign_in(client, mine.owner_email)
    created = (await client.post(BASE, json={"name": "Second"})).json()
    workspace = await db.get_one(Workspace, uuid.UUID(created["id"]))
    assert workspace.organization_id == mine.organization_id


async def test_viewer_reads_but_cannot_change(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    url = f"{BASE}/{org.workspace_id}"
    assert (await client.get(url)).json()["role"] == "viewer"
    assert (await client.patch(url, json={"name": "Nope"})).status_code == 403
    assert (await client.post(f"{url}/archive", json={})).status_code == 403


async def test_patch_updates_and_audits_only_changes(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    url = f"{BASE}/{org.workspace_id}"
    response = await client.patch(
        url, json={"currency": "USD", "time_zone": "Europe/London", "name": "Main"}
    )
    assert response.status_code == 200
    assert response.json()["currency"] == "USD"
    entries = await actions(db, "workspace.updated")
    assert len(entries) == 1
    assert entries[0].details == {"changed": {"currency": "USD", "time_zone": "Europe/London"}}


@pytest.mark.parametrize("body", [{}, {"name": None}, {"currency": None, "kind": None}])
async def test_empty_or_null_patch_is_a_quiet_no_op(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession, body: dict[str, object]
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.patch(f"{BASE}/{org.workspace_id}", json=body)
    assert response.status_code == 200
    assert response.json()["name"] == "Main"
    assert await actions(db, "workspace.updated") == []


@pytest.mark.parametrize(
    "body",
    [
        {"currency": "usd"},
        {"currency": "DOLLARS"},
        {"time_zone": "Mars/Base"},
        {"time_zone": "../etc/passwd"},
        {"kind": "other"},
        {"name": ""},
        {"unknown_field": 1},
    ],
)
async def test_invalid_updates_are_rejected(
    client: httpx.AsyncClient, make_org: MakeOrg, body: dict[str, object]
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.patch(f"{BASE}/{org.workspace_id}", json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_bad_workspace_id_in_url_is_a_validation_error(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.get(f"{BASE}/not-a-uuid")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_archive(client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    url = f"{BASE}/{org.workspace_id}/archive"
    first = await client.post(url, json={})
    assert first.status_code == 200
    assert first.json()["archived_at"] is not None
    second = await client.post(url, json={})
    assert second.status_code == 200
    assert second.json()["archived_at"] == first.json()["archived_at"]
    assert len(await actions(db, "workspace.archived")) == 1
    assert (await client.get(BASE)).json() == []
    archived = (await client.get(BASE, params={"include_archived": "true"})).json()
    assert [w["id"] for w in archived] == [str(org.workspace_id)]
    assert (await client.get(f"{BASE}/{org.workspace_id}")).status_code == 404
