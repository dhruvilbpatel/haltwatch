import uuid
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, Incident, Notification
from haltwatch_server.detection.sweep import check_dead, check_stuck
from haltwatch_server.policy.incidents import add_event, open_incident
from helpers import make_agent, make_channel, make_run, sign_in


def url(ws: object, suffix: str = "") -> str:
    return f"/api/workspaces/{ws}/incidents{suffix}"


async def _open(db: AsyncSession, ws: object, summary: str, **kwargs: object) -> str:
    incident, _ = await open_incident(
        db,
        workspace_id=ws,  # type: ignore[arg-type]
        type=str(kwargs.pop("type", "budget_exceeded")),
        severity=str(kwargs.pop("severity", "critical")),
        summary=summary,
        details={"limit": "200"},
        now=utcnow(),
        **kwargs,  # type: ignore[arg-type]
    )
    await db.commit()
    return str(incident.id)


async def test_list_filters_and_summary(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, "invoice-bot", connection="sdk")
    first = await _open(db, org.workspace_id, "first", agent_id=agent.id)
    second = await _open(db, org.workspace_id, "second", type="other", severity="info")
    await sign_in(client, org.owner_email)
    await client.post(url(org.workspace_id, f"/{second}/resolve"), json={})
    listed = (
        await client.get(url(org.workspace_id), params={"status": "open,acknowledged"})
    ).json()
    assert [i["id"] for i in listed["items"]] == [first]
    assert listed["items"][0]["agent"] == {"id": str(agent.id), "name": "invoice-bot"}
    every = (await client.get(url(org.workspace_id))).json()
    assert [i["id"] for i in every["items"]] == [second, first]  # newest first
    by_type = (await client.get(url(org.workspace_id), params={"type": "other"})).json()
    assert [i["id"] for i in by_type["items"]] == [second]
    by_agent = (await client.get(url(org.workspace_id), params={"agent_id": str(agent.id)})).json()
    assert [i["id"] for i in by_agent["items"]] == [first]
    assert (await client.get(url(org.workspace_id, "/summary"))).json() == {
        "open": 1,
        "acknowledged": 0,
    }
    assert (await client.get(url(org.workspace_id), params={"status": "nope"})).status_code == 422


async def test_pagination(client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    ids = [await _open(db, org.workspace_id, f"n{n}") for n in range(3)]
    await sign_in(client, org.owner_email)
    page1 = (await client.get(url(org.workspace_id), params={"limit": 2})).json()
    page2 = (
        await client.get(url(org.workspace_id), params={"limit": 2, "cursor": page1["next_cursor"]})
    ).json()
    assert [i["id"] for i in page1["items"] + page2["items"]] == list(reversed(ids))
    assert page2["next_cursor"] is None


async def test_detail_with_events(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    incident_id = await _open(db, org.workspace_id, "Daily budget exhausted")
    await add_event(db, uuid.UUID(incident_id), kind="action", message="Paused bot")
    await db.commit()
    await sign_in(client, org.owner_email)
    await client.post(url(org.workspace_id, f"/{incident_id}/acknowledge"), json={})
    detail = (await client.get(url(org.workspace_id, f"/{incident_id}"))).json()
    assert detail["incident"]["status"] == "acknowledged"
    kinds = [e["kind"] for e in detail["events"] if e["kind"] != "notified"]
    assert kinds == ["opened", "action", "acknowledged"]
    assert [e for e in detail["events"] if e["kind"] != "notified"][2][
        "actor_email"
    ] == org.owner_email
    assert detail["details"] == {"limit": "200"}


async def test_acknowledge_and_resolve_rules(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    incident_id = await _open(db, org.workspace_id, "s")
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    forbidden = await client.post(url(org.workspace_id, f"/{incident_id}/acknowledge"), json={})
    assert forbidden.status_code == 403
    await sign_in(client, org.owner_email)
    resolved = await client.post(
        url(org.workspace_id, f"/{incident_id}/resolve"), json={"note": "fine"}
    )
    assert resolved.status_code == 200 and resolved.json()["resolution"] == "manual"
    again = await client.post(url(org.workspace_id, f"/{incident_id}/acknowledge"), json={})
    assert again.status_code == 409
    assert (
        await client.post(url(org.workspace_id, f"/{incident_id}/resolve"), json={})
    ).status_code == 409
    actions = list(
        await db.scalars(select(AuditLog.action).where(AuditLog.target_id == incident_id))
    )
    assert actions == ["incident.resolved"]


async def test_other_workspaces_incidents_are_not_found(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    mine, theirs = await make_org(), await make_org()
    their_incident = await _open(db, theirs.workspace_id, "s")
    await sign_in(client, mine.owner_email)
    assert (await client.get(url(mine.workspace_id, f"/{their_incident}"))).status_code == 404


async def test_manual_resolve_of_a_stuck_incident_clears_stuck_health(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    now = utcnow()
    agent = await make_agent(
        db, org.workspace_id, connection="sdk", health="healthy", last_seen_at=now
    )
    run = await make_run(
        db,
        agent,
        status="running",
        started_at=now - timedelta(hours=1),
        last_activity_at=now - timedelta(minutes=11),
    )
    assert run.id in await check_stuck(db, now)
    await db.commit()
    await db.refresh(agent)
    assert agent.health == "stuck"
    incident_id = await db.scalar(select(Incident.id).where(Incident.run_id == run.id))
    await sign_in(client, org.owner_email)
    resp = await client.post(url(org.workspace_id, f"/{incident_id}/resolve"), json={})
    assert resp.status_code == 200
    await db.refresh(agent)
    assert agent.health == "healthy"


async def test_manual_resolve_of_a_dead_incident_keeps_a_silent_agent_dead(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    now = utcnow()
    agent = await make_agent(
        db,
        org.workspace_id,
        connection="sdk",
        lifecycle="always_on",
        health="healthy",
        last_seen_at=now - timedelta(hours=1),
    )
    assert agent.id in await check_dead(db, now)
    await db.commit()
    await db.refresh(agent)
    assert agent.health == "dead"
    incident_id = await db.scalar(select(Incident.id).where(Incident.agent_id == agent.id))
    await sign_in(client, org.owner_email)
    resp = await client.post(url(org.workspace_id, f"/{incident_id}/resolve"), json={})
    assert resp.status_code == 200
    await db.refresh(agent)
    assert agent.health == "dead"


async def test_told_state_and_deliveries(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    nobody = await _open(db, org.workspace_id, "nobody")
    await make_channel(db, org.owner_id)
    told = await _open(db, org.workspace_id, "told", type="other", severity="info")
    alert = await db.scalar(select(Notification).where(Notification.incident_id == uuid.UUID(told)))
    assert alert is not None
    alert.status, alert.sent_at, alert.external_message_id = "sent", utcnow(), "100"
    incident = await db.get(Incident, uuid.UUID(told))
    assert incident is not None
    incident.notified_at = utcnow()
    await db.commit()
    await sign_in(client, org.owner_email)
    items = {i["id"]: i for i in (await client.get(url(org.workspace_id))).json()["items"]}
    assert items[nobody]["told"] == "nobody" and items[told]["told"] == "sent"
    detail = (await client.get(url(org.workspace_id, f"/{told}"))).json()
    [delivery] = detail["deliveries"]
    assert (delivery["user_email"], delivery["status"], delivery["kind"]) == (
        org.owner_email,
        "sent",
        "alert",
    )
