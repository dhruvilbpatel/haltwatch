import string

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, User, Workspace
from haltwatch_server.team import TEMPORARY_PASSWORD_LENGTH, generate_temporary_password
from helpers import sign_in

USERS = "/api/org/users"


def test_temporary_passwords_are_long_random_and_alphanumeric() -> None:
    first, second = generate_temporary_password(), generate_temporary_password()
    assert len(first) == TEMPORARY_PASSWORD_LENGTH == 20
    assert set(first) <= set(string.ascii_letters + string.digits)
    assert first != second


async def test_org_owner_lists_people_with_their_workspace_roles(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, org.owner_email)
    response = await client.get(USERS)
    assert response.status_code == 200
    people = {p["email"]: p for p in response.json()}
    assert set(people) == {org.owner_email, viewer.email}
    owner = people[org.owner_email]
    assert owner["role"] == "owner"
    assert owner["workspaces"] == [
        {"workspace_id": str(org.workspace_id), "name": "Main", "role": "owner"}
    ]
    assert people[viewer.email]["workspaces"][0]["role"] == "viewer"
    assert people[viewer.email]["must_change_password"] is False
    assert people[viewer.email]["disabled_at"] is None
    assert owner["last_login_at"] is not None  # sign_in just set it


async def test_people_from_other_organizations_are_never_listed(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    other = await make_org()
    await sign_in(client, org.owner_email)
    emails = {p["email"] for p in (await client.get(USERS)).json()}
    assert other.owner_email not in emails


async def test_archived_workspaces_are_left_out(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    workspace.archived_at = utcnow()
    await db.flush()
    await sign_in(client, org.owner_email)
    [owner] = (await client.get(USERS)).json()
    assert owner["workspaces"] == []
    assert (await client.get("/api/org/workspaces")).json() == []


async def test_members_who_are_not_org_owners_get_403(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    member = await make_user(org, org_role="member", workspace_role="owner")
    await sign_in(client, member.email)
    for method, path in [
        ("GET", USERS),
        ("POST", USERS),
        ("GET", "/api/org/workspaces"),
    ]:
        response = await client.request(method, path, json={"email": "x@example.com"})
        assert response.status_code == 403, path


async def test_adding_a_person_returns_a_temporary_password_once(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.post(
        USERS, json={"email": " New.Person@Example.com ", "role": "member"}
    )
    assert response.status_code == 201
    body = response.json()
    temporary = body["temporary_password"]
    assert len(temporary) == 20
    assert body["user"]["email"] == "new.person@example.com"
    assert body["user"]["role"] == "member"
    assert body["user"]["must_change_password"] is True
    assert body["user"]["workspaces"] == []

    created = await db.scalar(select(User).where(User.email == "new.person@example.com"))
    assert created is not None and created.organization_id == org.organization_id
    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.action == "user.created", AuditLog.target_id == str(created.id)
        )
    )
    assert audit is not None
    assert temporary not in str(audit.details)

    async with httpx.AsyncClient(transport=client._transport, base_url="http://testserver") as c2:
        login = await c2.post(
            "/api/auth/login", json={"email": "new.person@example.com", "password": temporary}
        )
        assert login.status_code == 200
        assert login.json()["must_change_password"] is True


async def test_role_defaults_to_member_and_owner_is_allowed(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    plain = await client.post(USERS, json={"email": "plain@example.com"})
    assert plain.json()["user"]["role"] == "member"
    boss = await client.post(USERS, json={"email": "boss2@example.com", "role": "owner"})
    assert boss.json()["user"]["role"] == "owner"
    bad = await client.post(USERS, json={"email": "x@example.com", "role": "admin"})
    assert bad.status_code == 422


async def test_an_email_in_use_anywhere_is_a_409_that_says_nothing_more(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    other = await make_org()
    await sign_in(client, org.owner_email)
    for email in (org.owner_email, other.owner_email, other.owner_email.upper()):
        response = await client.post(USERS, json={"email": email})
        assert response.status_code == 409
        assert response.json()["error"]["message"] == "This email is already in use"


async def test_an_invalid_email_is_a_422(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.post(USERS, json={"email": "not an email"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


async def test_org_workspaces_lists_only_this_organization(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    await make_org()
    second = Workspace(organization_id=org.organization_id, name="Second")
    db.add(second)
    await db.flush()
    await sign_in(client, org.owner_email)
    response = await client.get("/api/org/workspaces")
    assert response.json() == [
        {"id": str(org.workspace_id), "name": "Main"},
        {"id": str(second.id), "name": "Second"},
    ]


async def test_workspace_members_are_visible_to_any_member(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    gone = await make_user(org, workspace_role="viewer")
    gone.disabled_at = utcnow()
    await db.flush()
    await sign_in(client, viewer.email)
    response = await client.get(f"/api/workspaces/{org.workspace_id}/members")
    assert response.status_code == 200
    members = {m["email"]: m for m in response.json()}
    assert members[org.owner_email] == {
        "user_id": str(org.owner_id),
        "email": org.owner_email,
        "role": "owner",
        "disabled": False,
    }
    assert members[gone.email]["disabled"] is True


async def test_workspace_members_of_another_workspace_are_404(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    other = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.get(f"/api/workspaces/{other.workspace_id}/members")
    assert response.status_code == 404


async def test_signed_out_callers_get_401(client: httpx.AsyncClient) -> None:
    assert (await client.get(USERS)).status_code == 401


async def test_password_is_not_needed_to_list(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    # Guard against accidentally exposing hashes: the listing has no password fields.
    org = await make_org()
    await sign_in(client, org.owner_email)
    [owner] = (await client.get(USERS)).json()
    assert "password_hash" not in owner
    assert DEFAULT_PASSWORD not in str(owner)
