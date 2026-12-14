import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog
from haltwatch_server.policy.incidents import open_incident
from helpers import make_agent, sign_in


def agent_url(ws: object, agent: object, suffix: str = "") -> str:
    return f"/api/workspaces/{ws}/agents/{agent}{suffix}"


def command(kind: str, **extra: object) -> dict[str, object]:
    return {"type": kind, "idempotency_key": str(uuid.uuid4()), **extra}


async def test_pause_then_history_and_agent_fields(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, "bot", connection="sdk")
    await db.commit()
    await sign_in(client, org.owner_email)
    response = await client.post(
        agent_url(org.workspace_id, agent.id, "/commands"),
        json=command("pause", reason="looks stuck"),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["changed"] and body["command"]["type"] == "pause"
    assert body["command"]["issued_by_email"] == org.owner_email
    assert body["agent"]["status"] == "paused" and body["agent"]["status_cause"] == "manual"
    assert body["agent"]["pending_command"]["type"] == "pause"  # not acknowledged yet
    history = (await client.get(agent_url(org.workspace_id, agent.id, "/commands"))).json()
    assert [c["reason"] for c in history["items"]] == ["looks stuck"]
    again = (
        await client.post(agent_url(org.workspace_id, agent.id, "/commands"), json=command("pause"))
    ).json()
    assert again["changed"] is False and again["command"] is None
    audit = await db.scalar(select(AuditLog).where(AuditLog.action == "agent.paused"))
    assert audit is not None and audit.actor_id == org.owner_id


async def test_open_incidents_count_on_the_agent(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="other",
        severity="info",
        summary="s",
        details={},
        agent_id=agent.id,
        now=utcnow(),
    )
    await db.commit()
    await sign_in(client, org.owner_email)
    detail = (await client.get(agent_url(org.workspace_id, agent.id))).json()
    assert detail["open_incidents"] == 1 and detail["failure_mode"] == "fail_open"
    assert detail["pending_command"] is None and detail["status_cause"] is None


async def test_otel_agents_get_409(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="otel")
    await db.commit()
    await sign_in(client, org.owner_email)
    response = await client.post(
        agent_url(org.workspace_id, agent.id, "/commands"), json=command("kill")
    )
    assert response.status_code == 409


async def test_viewers_cannot_command_or_patch(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    viewer = await make_user(org, workspace_role="viewer")
    await db.commit()
    await sign_in(client, viewer.email)
    assert (
        await client.post(agent_url(org.workspace_id, agent.id, "/commands"), json=command("pause"))
    ).status_code == 403
    assert (
        await client.patch(
            agent_url(org.workspace_id, agent.id), json={"failure_mode": "fail_closed"}
        )
    ).status_code == 403
    assert (await client.get(agent_url(org.workspace_id, agent.id, "/commands"))).status_code == 200


async def test_reason_and_key_lengths_are_validated(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await db.commit()
    await sign_in(client, org.owner_email)
    url = agent_url(org.workspace_id, agent.id, "/commands")
    assert (await client.post(url, json=command("pause", reason="x" * 501))).status_code == 422
    assert (
        await client.post(url, json={"type": "pause", "idempotency_key": ""})
    ).status_code == 422
    assert (
        await client.post(url, json={"type": "pause", "idempotency_key": "k" * 101})
    ).status_code == 422
    assert (await client.post(url, json={"type": "pause"})).status_code == 422
    assert (await client.post(url, json=command("pause", reason="x" * 500))).status_code == 200


async def test_history_paginates_newest_first(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await db.commit()
    await sign_in(client, org.owner_email)
    url = agent_url(org.workspace_id, agent.id, "/commands")
    for kind in ("pause", "resume", "kill"):
        assert (await client.post(url, json=command(kind, reason=kind))).status_code == 200
    first = (await client.get(url, params={"limit": 2})).json()
    assert [c["type"] for c in first["items"]] == ["kill", "resume"] and first["next_cursor"]
    second = (await client.get(url, params={"limit": 2, "cursor": first["next_cursor"]})).json()
    assert [c["type"] for c in second["items"]] == ["pause"] and second["next_cursor"] is None


async def test_owner_sets_the_failure_mode(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await db.commit()
    await sign_in(client, org.owner_email)
    response = await client.patch(
        agent_url(org.workspace_id, agent.id), json={"failure_mode": "fail_closed"}
    )
    assert response.status_code == 200 and response.json()["failure_mode"] == "fail_closed"
    assert (
        await client.patch(agent_url(org.workspace_id, agent.id), json={"failure_mode": "maybe"})
    ).status_code == 422
    audit = await db.scalar(select(AuditLog).where(AuditLog.action == "agent.updated"))
    assert audit is not None
    assert audit.details == {"failure_mode": {"old": "fail_open", "new": "fail_closed"}}
