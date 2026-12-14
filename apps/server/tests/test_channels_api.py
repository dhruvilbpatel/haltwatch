import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    AlertPreference,
    AuditLog,
    ChannelStatus,
    Notification,
)
from helpers import make_channel, sign_in

JSON = {"Content-Type": "application/json"}  # the API requires it on every unsafe method


async def _bot(db: AsyncSession, state: str = "polling") -> None:
    db.add(
        ChannelStatus(
            type="telegram", state=state, bot_username="haltwatch_test_bot", last_poll_at=utcnow()
        )
    )
    await db.flush()


async def test_channels_and_bot_status(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    empty = (await client.get("/api/me/channels")).json()
    assert empty == {
        "channels": [],
        "bot": {
            "state": "off",
            "bot_username": None,
            "detail": None,
            "last_poll_at": None,
            "responding": False,
        },
    }
    await _bot(db)
    channel = await make_channel(db, org.owner_id, label="@dhruvil")
    await db.commit()
    body = (await client.get("/api/me/channels")).json()
    assert body["bot"]["state"] == "polling" and body["bot"]["responding"] is True
    assert [c["id"] for c in body["channels"]] == [str(channel.id)]
    assert body["channels"][0]["label"] == "@dhruvil"


async def test_link_code(client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    refused = await client.post("/api/me/channels/telegram/link-code", json={})
    assert refused.status_code == 409  # the bot isn't running
    await _bot(db)
    await db.commit()
    made = await client.post("/api/me/channels/telegram/link-code", json={})
    assert made.status_code == 201
    body = made.json()
    assert len(body["code"]) == 10
    assert body["deep_link"] == f"https://t.me/haltwatch_test_bot?start={body['code']}"
    assert "code_hash" not in body
    for _ in range(9):
        await client.post("/api/me/channels/telegram/link-code", json={})
    assert (await client.post("/api/me/channels/telegram/link-code", json={})).status_code == 429


async def test_pause_test_and_unlink(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await _bot(db)
    channel = await make_channel(db, org.owner_id)
    await db.commit()
    await sign_in(client, org.owner_email)
    paused = await client.patch(f"/api/me/channels/{channel.id}", json={"enabled": False})
    assert paused.status_code == 200 and paused.json()["enabled"] is False
    tested = await client.post(f"/api/me/channels/{channel.id}/test", json={})
    assert tested.status_code == 202
    test = await db.scalar(
        select(Notification).where(
            Notification.channel_id == channel.id, Notification.kind == "test"
        )
    )
    assert test is not None and test.body is not None
    assert test.body["title"] == f"Test message from Haltwatch for {org.owner_email}"
    gone = await client.delete(f"/api/me/channels/{channel.id}", headers=JSON)
    assert gone.status_code == 204
    await db.refresh(channel)
    assert channel.unlinked_at is not None
    assert (await client.get("/api/me/channels")).json()["channels"] == []
    actions = set(
        await db.scalars(select(AuditLog.action).where(AuditLog.target_id == str(channel.id)))
    )
    assert {"channel.updated", "channel.test_sent", "channel.unlinked"} <= actions


async def test_someone_elses_channel_is_not_found(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    first, second = await make_org(), await make_org()
    theirs = await make_channel(db, second.owner_id)
    await db.commit()
    await sign_in(client, first.owner_email)
    patched = await client.patch(f"/api/me/channels/{theirs.id}", json={"enabled": False})
    assert patched.status_code == 404
    assert (await client.delete(f"/api/me/channels/{theirs.id}", headers=JSON)).status_code == 404
    assert (await client.post(f"/api/me/channels/{theirs.id}/test", json={})).status_code == 404


async def test_alert_preferences(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    await db.commit()
    await sign_in(client, org.owner_email)
    listed = (await client.get("/api/me/alert-preferences")).json()
    assert [t["key"] for t in listed["types"]][:2] == ["budget_exceeded", "budget_soft"]
    [row] = listed["workspaces"]
    assert row["receives"] is True and row["muted_types"] == ["budget_soft"]
    saved = await client.put(
        f"/api/me/alert-preferences/{org.workspace_id}",
        json={"enabled": True, "muted_types": ["run_stuck"]},
    )
    assert saved.status_code == 200 and saved.json()["muted_types"] == ["run_stuck"]
    pref = await db.get(AlertPreference, (org.owner_id, org.workspace_id))
    assert pref is not None and pref.muted_types == ["run_stuck"]
    bad = await client.put(
        f"/api/me/alert-preferences/{org.workspace_id}",
        json={"enabled": True, "muted_types": ["nope"]},
    )
    assert bad.status_code == 422
    await client.post("/api/auth/logout", json={})
    await sign_in(client, viewer.email)
    [viewer_row] = (await client.get("/api/me/alert-preferences")).json()["workspaces"]
    assert viewer_row["receives"] is False
    forbidden = await client.put(
        f"/api/me/alert-preferences/{org.workspace_id}",
        json={"enabled": False, "muted_types": []},
    )
    assert forbidden.status_code == 403


async def test_alerting_summary(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    url = f"/api/workspaces/{org.workspace_id}/alerting"
    assert (await client.get(url)).json() == {
        "owners_total": 1,
        "owners_linked": 0,
        "bot_state": "off",
        "bot_responding": False,
    }
    await make_channel(db, org.owner_id)
    await _bot(db)
    await db.commit()
    assert (await client.get(url)).json()["owners_linked"] == 1


async def test_pausing_skips_pending_rows(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    row = Notification(
        channel_id=channel.id,
        kind="system",
        body={"title": "x"},
        sync_pending=True,
        run_after=utcnow(),
    )
    db.add(row)
    await db.commit()
    await sign_in(client, org.owner_email)
    assert (
        await client.patch(f"/api/me/channels/{channel.id}", json={"enabled": False})
    ).status_code == 200
    await db.refresh(row)
    assert row.status == "skipped" and row.sync_pending is False
