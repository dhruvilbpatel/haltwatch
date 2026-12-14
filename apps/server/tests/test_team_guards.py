import asyncio
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server import team
from haltwatch_server.auth.sessions import create_session
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, User, UserSession, Workspace, WorkspaceMember
from haltwatch_server.errors import ConflictError
from haltwatch_server.onboarding import CreatedOrg, create_org
from helpers import sign_in


def role_url(user_id: uuid.UUID, workspace_id: uuid.UUID) -> str:
    return f"/api/org/users/{user_id}/workspaces/{workspace_id}"


async def add_workspace(
    db: AsyncSession, org: CreatedOrg, name: str, owners: list[User]
) -> Workspace:
    workspace = Workspace(organization_id=org.organization_id, name=name)
    db.add(workspace)
    await db.flush()
    for owner in owners:
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=owner.id, role="owner"))
    await db.flush()
    return workspace


async def session_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    count = await db.scalar(
        select(func.count()).select_from(UserSession).where(UserSession.user_id == user_id)
    )
    return int(count or 0)


async def actions(db: AsyncSession, organization_id: uuid.UUID) -> list[str]:
    """The audit actions recorded for one organization, oldest first."""
    return list(
        await db.scalars(
            select(AuditLog.action)
            .where(AuditLog.organization_id == organization_id)
            .order_by(AuditLog.occurred_at)
        )
    )


# --- workspace roles ------------------------------------------------------------------


async def test_owner_promotes_and_demotes_a_member_in_a_workspace(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    member = await make_user(org, workspace_role=None)
    await sign_in(client, org.owner_email)
    response = await client.put(role_url(member.id, org.workspace_id), json={"role": "owner"})
    assert response.status_code == 204
    membership = await db.get(WorkspaceMember, (org.workspace_id, member.id))
    assert membership is not None and membership.role == "owner"
    response = await client.put(role_url(member.id, org.workspace_id), json={"role": "viewer"})
    assert response.status_code == 204
    await db.refresh(membership)
    assert membership.role == "viewer"
    assert (await actions(db, org.organization_id)).count("member.role_set") == 2


async def test_bad_role_is_422(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    member = await make_user(org)
    await sign_in(client, org.owner_email)
    response = await client.put(role_url(member.id, org.workspace_id), json={"role": "admin"})
    assert response.status_code == 422


async def test_other_organizations_users_and_workspaces_are_404(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    other = await make_org()
    theirs = await make_user(other)
    mine = await make_user(org)
    await sign_in(client, org.owner_email)
    assert (
        await client.put(role_url(theirs.id, org.workspace_id), json={"role": "viewer"})
    ).status_code == 404
    assert (
        await client.put(role_url(mine.id, other.workspace_id), json={"role": "viewer"})
    ).status_code == 404
    assert (await client.post(f"/api/org/users/{theirs.id}/disable", json={})).status_code == 404
    assert (
        await client.post(f"/api/org/users/{theirs.id}/reset-password", json={})
    ).status_code == 404


async def test_removing_a_membership_removes_access(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, org.owner_email)
    response = await client.delete(
        role_url(viewer.id, org.workspace_id), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 204
    assert await db.get(WorkspaceMember, (org.workspace_id, viewer.id)) is None
    again = await client.delete(
        role_url(viewer.id, org.workspace_id), headers={"Content-Type": "application/json"}
    )
    assert again.status_code == 404
    assert "member.removed" in await actions(db, org.organization_id)


async def test_the_last_workspace_owner_cannot_be_demoted_or_removed(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    lead = await make_user(org, workspace_role=None)
    gone = await make_user(org, workspace_role=None)
    gone.disabled_at = utcnow()  # a disabled owner doesn't count
    side = await add_workspace(db, org, "Side", [lead, gone])
    await sign_in(client, org.owner_email)
    demote = await client.put(role_url(lead.id, side.id), json={"role": "viewer"})
    assert demote.status_code == 409
    assert "needs at least one owner" in demote.json()["error"]["message"]
    remove = await client.delete(
        role_url(lead.id, side.id), headers={"Content-Type": "application/json"}
    )
    assert remove.status_code == 409


async def test_a_second_owner_makes_demotion_possible(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    lead = await make_user(org, workspace_role=None)
    deputy = await make_user(org, workspace_role=None)
    side = await add_workspace(db, org, "Side", [lead, deputy])
    await sign_in(client, org.owner_email)
    response = await client.put(role_url(lead.id, side.id), json={"role": "viewer"})
    assert response.status_code == 204


# --- password reset -------------------------------------------------------------------


async def test_reset_password_flags_the_user_and_signs_them_out(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    member = await make_user(org)
    await create_session(
        db, user_id=member.id, ttl=timedelta(hours=1), ip=None, user_agent=None, now=utcnow()
    )
    await sign_in(client, org.owner_email)
    response = await client.post(f"/api/org/users/{member.id}/reset-password", json={})
    assert response.status_code == 200
    temporary = response.json()["temporary_password"]
    assert len(temporary) == 20
    await db.refresh(member)
    assert member.must_change_password is True
    assert await session_count(db, member.id) == 0
    async with httpx.AsyncClient(transport=client._transport, base_url="http://testserver") as c2:
        old = await c2.post(
            "/api/auth/login", json={"email": member.email, "password": DEFAULT_PASSWORD}
        )
        assert old.status_code == 401
        new = await c2.post("/api/auth/login", json={"email": member.email, "password": temporary})
        assert new.status_code == 200
    audit = await db.scalar(select(AuditLog).where(AuditLog.action == "user.password_reset"))
    assert audit is not None and temporary not in str(audit.details)


# --- disable and enable ---------------------------------------------------------------


async def test_disable_signs_out_and_blocks_sign_in_until_enabled(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    member = await make_user(org)
    await create_session(
        db, user_id=member.id, ttl=timedelta(hours=1), ip=None, user_agent=None, now=utcnow()
    )
    await sign_in(client, org.owner_email)
    disabled = await client.post(f"/api/org/users/{member.id}/disable", json={})
    assert disabled.status_code == 200
    assert disabled.json()["disabled_at"] is not None
    assert await session_count(db, member.id) == 0
    async with httpx.AsyncClient(transport=client._transport, base_url="http://testserver") as c2:
        blocked = await c2.post(
            "/api/auth/login", json={"email": member.email, "password": DEFAULT_PASSWORD}
        )
        assert blocked.status_code == 401
        enabled = await client.post(f"/api/org/users/{member.id}/enable", json={})
        assert enabled.status_code == 200 and enabled.json()["disabled_at"] is None
        ok = await c2.post(
            "/api/auth/login", json={"email": member.email, "password": DEFAULT_PASSWORD}
        )
        assert ok.status_code == 200
    assert {"user.disabled", "user.enabled"} <= set(await actions(db, org.organization_id))


async def test_disable_and_enable_are_idempotent(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    member = await make_user(org)
    await sign_in(client, org.owner_email)
    await client.post(f"/api/org/users/{member.id}/disable", json={})
    await client.post(f"/api/org/users/{member.id}/disable", json={})
    assert (await actions(db, org.organization_id)).count("user.disabled") == 1
    await client.post(f"/api/org/users/{member.id}/enable", json={})
    await client.post(f"/api/org/users/{member.id}/enable", json={})
    assert (await actions(db, org.organization_id)).count("user.enabled") == 1


async def test_disabling_the_last_owner_of_a_workspace_is_refused(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    lead = await make_user(org, workspace_role=None)
    await add_workspace(db, org, "Side", [lead])
    await sign_in(client, org.owner_email)
    response = await client.post(f"/api/org/users/{lead.id}/disable", json={})
    assert response.status_code == 409
    assert "'Side' needs at least one owner" in response.json()["error"]["message"]


async def test_another_org_owner_can_be_disabled_while_one_remains(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    co_owner = await make_user(org, org_role="owner", workspace_role=None)
    await sign_in(client, org.owner_email)
    response = await client.post(f"/api/org/users/{co_owner.id}/disable", json={})
    assert response.status_code == 200


# --- acting on yourself ---------------------------------------------------------------


async def test_an_owner_can_add_and_promote_themselves_in_a_workspace(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    org = await make_org()
    lead = await make_user(org, workspace_role=None)
    side = await add_workspace(db, org, "Side", [lead])
    other = await add_workspace(db, org, "Other", [lead])
    await sign_in(client, org.owner_email)
    me = org.owner_id
    added = await client.put(role_url(me, side.id), json={"role": "owner"})
    assert added.status_code == 204
    membership = await db.get(WorkspaceMember, (side.id, me))
    assert membership is not None and membership.role == "owner"
    assert (await client.put(role_url(me, other.id), json={"role": "viewer"})).status_code == 204
    promoted = await client.put(role_url(me, other.id), json={"role": "owner"})
    assert promoted.status_code == 204
    membership = await db.get(WorkspaceMember, (other.id, me))
    assert membership is not None
    await db.refresh(membership)
    assert membership.role == "owner"
    assert (await actions(db, org.organization_id)).count("member.role_set") == 3


async def test_owners_cannot_act_on_themselves(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    me = org.owner_id
    json_headers = {"Content-Type": "application/json"}
    for response in [
        await client.put(role_url(me, org.workspace_id), json={"role": "viewer"}),
        await client.delete(role_url(me, org.workspace_id), headers=json_headers),
        await client.post(f"/api/org/users/{me}/reset-password", json={}),
        await client.post(f"/api/org/users/{me}/disable", json={}),
        await client.post(f"/api/org/users/{me}/enable", json={}),
    ]:
        assert response.status_code == 409
        assert response.json()["error"]["message"] == "You can't change your own account here"


async def test_members_cannot_use_these_endpoints(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    member = await make_user(org, org_role="member", workspace_role="owner")
    other = await make_user(org)
    await sign_in(client, member.email)
    assert (
        await client.put(role_url(other.id, org.workspace_id), json={"role": "owner"})
    ).status_code == 403
    assert (await client.post(f"/api/org/users/{other.id}/disable", json={})).status_code == 403


# --- concurrency: two owners disabling each other -------------------------------------


@pytest.fixture
async def committed_owners(
    committed_sessions: async_sessionmaker[AsyncSession],
) -> tuple[CreatedOrg, User]:
    """An organization with two enabled owners, really committed so two sessions see it.

    The rows stay behind (the audit log is append-only and references them); the names are
    unique and the conftest rebuilds the schema at the start of every test session.
    """
    tag = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Race {tag}",
            owner_email=f"race-a-{tag}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        second = User(
            organization_id=org.organization_id,
            email=f"race-b-{tag}@example.com",
            password_hash="x",
            role="owner",
        )
        db.add(second)
        await db.commit()
    return org, second


async def test_two_owners_disabling_each_other_leave_one_enabled(
    committed_sessions: async_sessionmaker[AsyncSession],
    committed_owners: tuple[CreatedOrg, User],
) -> None:
    org, second = committed_owners

    async def disable(actor_id: uuid.UUID, target_id: uuid.UUID) -> str:
        async with committed_sessions() as db:
            actor = await db.get(User, actor_id)
            assert actor is not None
            try:
                await team.set_disabled(db, actor=actor, user_id=target_id, disabled=True, ip=None)
                await asyncio.sleep(0.2)  # hold the lock so the other request must wait
                await db.commit()
            except ConflictError:
                await db.rollback()
                return "refused"
            return "disabled"

    results = await asyncio.gather(
        disable(org.owner_id, second.id), disable(second.id, org.owner_id)
    )
    assert sorted(results) == ["disabled", "refused"]
    async with committed_sessions() as db:
        enabled = await db.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.organization_id == org.organization_id,
                User.role == "owner",
                User.disabled_at.is_(None),
            )
        )
        assert enabled == 1
