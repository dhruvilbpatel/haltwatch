from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ActionToken, AlertPreference, Incident, User, Workspace
from haltwatch_server.notify import tokens
from haltwatch_server.notify.eligibility import (
    can_act,
    can_receive,
    owners_linked,
    preference_key,
    recipients,
)
from helpers import make_channel


def _incident(type_: str, dedupe: str | None = None) -> Incident:
    return Incident(
        workspace_id=None, type=type_, severity="warning", summary="x", dedupe_key=dedupe
    )


def test_preference_keys() -> None:
    assert preference_key(_incident("budget_exceeded", "budget:1:2026-10-11")) == "budget_exceeded"
    assert preference_key(_incident("budget_exceeded", "budget_soft:1:2026-10-11")) == "budget_soft"
    assert preference_key(_incident("loop_detected")) == "loop_detected"
    assert preference_key(_incident("other")) == "other"


async def test_only_linked_enabled_owners_receive(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    owner_channel = await make_channel(db, org.owner_id)
    co_owner = await make_user(org, workspace_role="owner")
    co_channel = await make_channel(db, co_owner.id)
    viewer = await make_user(org, workspace_role="viewer")
    await make_channel(db, viewer.id)
    paused = await make_user(org, workspace_role="owner")
    paused_channel = await make_channel(db, paused.id, enabled=False)
    unlinked = await make_user(org, workspace_role="owner")
    gone = await make_channel(db, unlinked.id)
    gone.unlinked_at = utcnow()
    await db.flush()

    got = await recipients(db, org.workspace_id, "agent_dead")
    assert {c.id for c in got} == {owner_channel.id, co_channel.id}
    assert await owners_linked(db, org.workspace_id) == 2
    assert await can_receive(db, owner_channel, org.workspace_id)
    assert not await can_receive(db, paused_channel, org.workspace_id)
    assert await can_act(db, paused_channel, org.workspace_id)  # paused alerts can still act
    assert not await can_act(db, gone, org.workspace_id)


async def test_disabled_and_demoted_owners_drop_out(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    owner = await make_user(org, workspace_role="owner")
    channel = await make_channel(db, owner.id)
    assert await can_act(db, channel, org.workspace_id)
    user = await db.get(User, owner.id)
    assert user is not None
    user.disabled_at = utcnow()
    await db.flush()
    assert not await can_act(db, channel, org.workspace_id)
    assert channel.id not in {c.id for c in await recipients(db, org.workspace_id, "other")}


async def test_other_workspaces_and_archived_workspaces(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    first, second = await make_org(), await make_org()
    channel = await make_channel(db, first.owner_id)
    assert not await can_act(db, channel, second.workspace_id)
    workspace = await db.get(Workspace, first.workspace_id)
    assert workspace is not None
    workspace.archived_at = utcnow()
    await db.flush()
    assert not await can_act(db, channel, first.workspace_id)


async def test_preferences(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    # Defaults: everything on except budget soft alerts.
    assert [c.id for c in await recipients(db, org.workspace_id, "budget_exceeded")] == [channel.id]
    assert await recipients(db, org.workspace_id, "budget_soft") == []
    pref = AlertPreference(
        user_id=org.owner_id, workspace_id=org.workspace_id, muted_types=["run_stuck"]
    )
    db.add(pref)
    await db.flush()
    assert await recipients(db, org.workspace_id, "run_stuck") == []
    assert [c.id for c in await recipients(db, org.workspace_id, "budget_soft")] == [channel.id]
    pref.enabled = False
    await db.flush()
    assert await recipients(db, org.workspace_id, "agent_dead") == []


async def test_tokens(db: AsyncSession, make_org: MakeOrg) -> None:
    from haltwatch_server.db.models import Notification

    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    note = Notification(channel_id=channel.id, kind="test", body={"title": "t"})
    db.add(note)
    await db.flush()
    now = utcnow()
    plain = await tokens.mint(
        db, notification_id=note.id, action="acknowledge", incident_id=None, agent_id=None, now=now
    )
    confirm = await tokens.mint(
        db, notification_id=note.id, action="kill_confirm", incident_id=None, agent_id=None, now=now
    )
    assert len(plain) == 22 and len(("a:" + plain).encode()) <= 64
    found = await tokens.find_for_update(db, plain)
    assert isinstance(found, ActionToken) and found.action == "acknowledge"
    assert found.expires_at == now + tokens.TOKEN_TTL
    short = await tokens.find_for_update(db, confirm)
    assert short is not None and short.expires_at == now + timedelta(seconds=60)
    assert await tokens.find_for_update(db, "nope") is None
    assert await tokens.void_open(db, note.id, now) == 2
    voided = await tokens.find_for_update(db, plain)
    assert voided is not None and voided.voided_at == now
