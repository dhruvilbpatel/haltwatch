import uuid
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, AuditLog, BudgetUsage, Incident, Workspace
from haltwatch_server.policy.periods import period_bounds
from helpers import make_agent, sign_in


def url(ws: object, suffix: str = "") -> str:
    return f"/api/workspaces/{ws}/budgets{suffix}"


async def test_owner_creates_and_lists_budgets(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    agent = await make_agent(db, org.workspace_id, "invoice-bot", connection="sdk")
    created = await client.post(
        url(org.workspace_id), json={"period": "day", "limit": "200", "action_on_exceed": "pause"}
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["scope"] == {
        "kind": "workspace",
        "agent_id": None,
        "agent_name": None,
        "agent_connection": None,
    }
    assert (body["limit"], body["currency"], body["state"], body["spent"]) == (
        "200.00",
        "INR",
        "ok",
        "0",
    )
    assert body["period_start"] and body["period_end"]
    run_budget = await client.post(
        url(org.workspace_id),
        json={
            "agent_id": str(agent.id),
            "period": "run",
            "limit": "5",
            "action_on_exceed": "stop_run",
        },
    )
    assert run_budget.status_code == 201
    assert run_budget.json()["spent"] is None
    assert run_budget.json()["scope"]["agent_name"] == "invoice-bot"
    listed = (await client.get(url(org.workspace_id))).json()
    assert [b["scope"]["kind"] for b in listed] == ["workspace", "agent"]
    actions = list(
        await db.scalars(select(AuditLog.action).where(AuditLog.workspace_id == org.workspace_id))
    )
    assert actions.count("budget.created") == 2


async def test_validation(client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    other = await make_org()
    foreign = await make_agent(db, other.workspace_id)
    await sign_in(client, org.owner_email)
    bad_pair = await client.post(
        url(org.workspace_id), json={"period": "run", "limit": "5", "action_on_exceed": "pause"}
    )
    assert bad_pair.status_code == 422
    assert (
        await client.post(
            url(org.workspace_id), json={"period": "day", "limit": "0", "action_on_exceed": "pause"}
        )
    ).status_code == 422
    ok = {"period": "day", "limit": "200", "action_on_exceed": "pause"}
    assert (await client.post(url(org.workspace_id), json=ok)).status_code == 201
    duplicate = await client.post(url(org.workspace_id), json=ok)
    assert duplicate.status_code == 409
    not_mine = await client.post(url(org.workspace_id), json=ok | {"agent_id": str(foreign.id)})
    assert not_mine.status_code == 404


async def test_no_exchange_rate_blocks_budgets(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    workspace.currency = "XTS"
    await db.flush()
    await sign_in(client, org.owner_email)
    response = await client.post(
        url(org.workspace_id), json={"period": "day", "limit": "200", "action_on_exceed": "pause"}
    )
    assert response.status_code == 409
    assert "exchange rate" in response.json()["error"]["message"]


async def test_viewers_read_but_cannot_write(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    assert (await client.get(url(org.workspace_id))).status_code == 200
    response = await client.post(
        url(org.workspace_id), json={"period": "day", "limit": "200", "action_on_exceed": "pause"}
    )
    assert response.status_code == 403


async def test_lowering_a_limit_below_spend_pauses_now(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    created = (
        await client.post(
            url(org.workspace_id),
            json={
                "agent_id": str(agent.id),
                "period": "day",
                "limit": "200",
                "action_on_exceed": "pause",
            },
        )
    ).json()
    start, _ = period_bounds("day", "Asia/Kolkata", utcnow())
    db.add(BudgetUsage(budget_id=uuid.UUID(created["id"]), period_start=start, spent=Decimal("50")))
    await db.flush()
    patched = await client.patch(url(org.workspace_id, f"/{created['id']}"), json={"limit": "40"})
    assert patched.status_code == 200
    assert patched.json()["state"] == "exhausted"
    refreshed = await db.get(Agent, agent.id, populate_existing=True)
    assert refreshed is not None
    assert (refreshed.status, refreshed.status_cause) == ("paused", "budget")
    incidents = list(
        await db.scalars(select(Incident).where(Incident.workspace_id == org.workspace_id))
    )
    assert len(incidents) == 1
    audit = await db.scalar(select(AuditLog).where(AuditLog.action == "budget.updated"))
    assert audit is not None
    assert audit.details["old"]["limit"] == "200.00"
    assert audit.details["new"]["limit"] == "40.00"


async def test_delete(client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    created = (
        await client.post(
            url(org.workspace_id),
            json={"period": "month", "limit": "900", "action_on_exceed": "alert"},
        )
    ).json()
    response = await client.request("DELETE", url(org.workspace_id, f"/{created['id']}"), json={})
    assert response.status_code == 204
    assert (await client.get(url(org.workspace_id))).json() == []
    assert (
        await client.request("DELETE", url(org.workspace_id, f"/{created['id']}"), json={})
    ).status_code == 404


async def test_editing_other_fields_does_not_repause_an_exhausted_budget(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    created = (
        await client.post(
            url(org.workspace_id),
            json={
                "agent_id": str(agent.id),
                "period": "day",
                "limit": "200",
                "action_on_exceed": "pause",
            },
        )
    ).json()
    start, _ = period_bounds("day", "Asia/Kolkata", utcnow())
    db.add(
        BudgetUsage(budget_id=uuid.UUID(created["id"]), period_start=start, spent=Decimal("250"))
    )
    await db.flush()
    budget_url = url(org.workspace_id, f"/{created['id']}")
    # The owner has resumed the agent; spend still exceeds the limit.
    for body in ({"soft_alert_pct": 50}, {"action_on_exceed": "kill"}):
        response = await client.patch(budget_url, json=body)
        assert response.status_code == 200
        refreshed = await db.get(Agent, agent.id, populate_existing=True)
        assert refreshed is not None and refreshed.status != "paused"
        count = len(
            list(
                await db.scalars(select(Incident).where(Incident.workspace_id == org.workspace_id))
            )
        )
        assert count == 0
    assert (await client.patch(budget_url, json={"limit": "240"})).status_code == 200
    refreshed = await db.get(Agent, agent.id, populate_existing=True)
    assert refreshed is not None and refreshed.status in ("paused", "killed")
    incidents = list(
        await db.scalars(select(Incident).where(Incident.workspace_id == org.workspace_id))
    )
    assert len(incidents) == 1
