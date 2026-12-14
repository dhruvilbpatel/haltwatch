import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    BudgetLease,
    BudgetUsage,
    Command,
    Incident,
    ModelPrice,
    Run,
)
from haltwatch_server.policy.control import issue_command
from helpers import make_budget


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def register(client: httpx.AsyncClient, key: str, name: str = "bot") -> str:
    response = await client.post("/v1/agents", json={"name": name}, headers=auth(key))
    assert response.status_code == 200, response.text
    return str(response.json()["agent_id"])


async def add_price(db: AsyncSession) -> None:
    db.add(
        ModelPrice(
            provider="openai",
            model="gpt-4o",
            input_per_mtok_usd=Decimal("2.5"),
            output_per_mtok_usd=Decimal("10"),
            cached_input_per_mtok_usd=Decimal("1.25"),
            cache_write_input_per_mtok_usd=Decimal("3.125"),
            source="manual",
            workspace_id=None,
            valid_from=datetime(2000, 1, 1, tzinfo=UTC),
        )
    )
    await db.flush()


def lease_body(agent_id: str, trace_id: str | None = None, **extra: object) -> dict[str, object]:
    return {"agent_id": agent_id, "trace_id": trace_id or secrets.token_hex(16), **extra}


async def test_lease_allows_with_an_amount_and_prices(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    await add_price(db)
    await make_budget(db, org.workspace_id, limit="200")
    response = await client.post(
        "/v1/control/lease", json=lease_body(agent_id, models=["gpt-4o", "nope"]), headers=auth(key)
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["verdict"] == "allow" and data["amount"] == "10.0000" and data["currency"] == "INR"
    assert data["amount_usd"] == "0.11272432"
    assert data["prices"] == {
        "gpt-4o": {
            "input_per_mtok_usd": "2.50000000",
            "output_per_mtok_usd": "10.00000000",
            "cached_input_per_mtok_usd": "1.25000000",
            "cache_write_input_per_mtok_usd": "3.12500000",
        }
    }
    assert data["control"]["status"] == "active" and data["control"]["poll_s"] == 5


async def test_lease_prices_carry_the_cache_write_rate(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    await add_price(db)
    data = (
        await client.post(
            "/v1/control/lease", json=lease_body(agent_id, models=["gpt-4o"]), headers=auth(key)
        )
    ).json()
    assert data["prices"]["gpt-4o"]["cache_write_input_per_mtok_usd"] == "3.12500000"


async def test_lease_reports_remaining_in_both_currencies(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    await make_budget(db, org.workspace_id, limit="200")
    data = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    assert Decimal(data["remaining"]) == Decimal("200")
    assert Decimal(data["remaining_usd"]) > 0
    assert data["remaining_usd"] != data["remaining"]


async def test_an_unlimited_or_denied_lease_has_no_remaining(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    data = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    assert data["remaining"] is None and data["remaining_usd"] is None


async def test_no_budgets_gives_an_unlimited_lease(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    data = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    assert data["verdict"] == "allow" and data["amount"] is None and data["lease_id"]


async def test_renewal_releases_the_old_lease(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    budget = await make_budget(db, org.workspace_id, limit="200")
    trace = secrets.token_hex(16)
    first = (
        await client.post("/v1/control/lease", json=lease_body(agent_id, trace), headers=auth(key))
    ).json()
    second = await client.post(
        "/v1/control/lease",
        json=lease_body(
            agent_id, trace, release_lease_id=first["lease_id"], reported_consumed_usd="0.05"
        ),
        headers=auth(key),
    )
    assert second.json()["verdict"] == "allow"
    usage = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == budget.id))
    assert usage is not None
    await db.refresh(usage)
    # the new lease (10) plus the old lease's reported, not yet settled $0.05 (4.4356)
    assert usage.reserved == Decimal("14.4356")
    old = await db.get(BudgetLease, uuid.UUID(first["lease_id"]), populate_existing=True)
    assert old is not None and old.release_reason == "renewed"
    assert old.reported_consumed_usd == Decimal("0.05")


async def test_paused_agent_is_refused_without_reserving(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    agent = await db.get(Agent, uuid.UUID(agent_id))
    assert agent is not None
    await issue_command(
        db,
        agent,
        "pause",
        source="system",
        issued_by=None,
        reason="hold on",
        idempotency_key=None,
        now=utcnow(),
    )
    data = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    assert data["verdict"] == "deny" and data["reason"] == "paused"
    assert data["control"]["status"] == "paused" and data["control"]["reason"] == "hold on"
    assert await db.scalar(select(func.count()).select_from(BudgetLease)) == 0


async def test_exhausted_budget_refuses_pauses_and_opens_an_incident(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    budget = await make_budget(db, org.workspace_id, limit="200", agent_id=uuid.UUID(agent_id))
    first = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    assert first["verdict"] == "allow"
    usage = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == budget.id))
    assert usage is not None
    usage.spent = Decimal("195")
    await db.flush()
    data = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    assert data["verdict"] == "deny" and data["reason"] == "budget_exceeded"
    assert data["budget"]["period"] == "day" and data["budget"]["scope"] == "agent"
    assert data["control"]["status"] == "paused" and data["control"]["cause"] == "budget"
    incidents = list(
        await db.scalars(select(Incident).where(Incident.workspace_id == org.workspace_id))
    )
    assert [i.type for i in incidents] == ["budget_exceeded"]


async def test_a_budget_stop_reports_the_unsettled_spend_that_caused_it(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    budget = await make_budget(db, org.workspace_id, limit="5", agent_id=uuid.UUID(agent_id))
    trace = secrets.token_hex(16)
    first = (
        await client.post("/v1/control/lease", json=lease_body(agent_id, trace), headers=auth(key))
    ).json()
    assert first["verdict"] == "allow"
    # the SDK reports $0.10 (more than the 5 INR limit), and ingest has settled nothing
    data = (
        await client.post(
            "/v1/control/lease",
            json=lease_body(
                agent_id, trace, release_lease_id=first["lease_id"], reported_consumed_usd="0.10"
            ),
            headers=auth(key),
        )
    ).json()
    assert data["verdict"] == "deny" and data["reason"] == "budget_exceeded"
    usage = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == budget.id))
    assert usage is not None
    await db.refresh(usage)
    assert usage.spent == 0 and usage.reserved > Decimal("5")
    assert Decimal(data["budget"]["spent"]) == usage.reserved
    incident = await db.scalar(select(Incident).where(Incident.workspace_id == org.workspace_id))
    assert incident is not None
    used = f"{usage.reserved.quantize(Decimal('0.01'))} INR"
    assert f"exhausted: {used} of 5.00 INR" in incident.summary
    assert Decimal(incident.details["spent"]) == usage.reserved
    assert Decimal(incident.details["settled"]) == 0


async def test_release_endpoint(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    await make_budget(db, org.workspace_id)
    lease = (
        await client.post("/v1/control/lease", json=lease_body(agent_id), headers=auth(key))
    ).json()
    body = {"lease_id": lease["lease_id"], "reason": "run_ended"}
    first = await client.post("/v1/control/release", json=body, headers=auth(key))
    again = await client.post("/v1/control/release", json=body, headers=auth(key))
    assert first.json() == {"released": True} and again.json() == {"released": False}


async def test_control_poll_acknowledges_and_touches(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    agent = await db.get(Agent, uuid.UUID(agent_id))
    assert agent is not None
    result = await issue_command(
        db,
        agent,
        "pause",
        source="system",
        issued_by=None,
        reason=None,
        idempotency_key=None,
        now=utcnow(),
    )
    assert result.command is not None
    response = await client.post(
        "/v1/control", json={"agent_id": agent_id, "ack": str(result.command.id)}, headers=auth(key)
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "paused" and data["latest_command_id"] == str(result.command.id)
    command = await db.get(Command, result.command.id, populate_existing=True)
    assert command is not None and command.acknowledged_at is not None


async def test_other_workspaces_agents_are_not_found(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    mine, theirs = await make_org(), await make_org()
    their_agent = await register(client, await make_api_key(theirs))
    my_key = await make_api_key(mine)
    for path, body in (
        ("/v1/control", {"agent_id": their_agent}),
        ("/v1/control/lease", lease_body(their_agent)),
    ):
        response = await client.post(path, json=body, headers=auth(my_key))
        assert response.status_code == 404, path
    assert (await client.post("/v1/control", json={"agent_id": their_agent})).status_code == 401


async def test_poll_is_the_heartbeat(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    agent = await db.get(Agent, uuid.UUID(agent_id))
    assert agent is not None
    agent.last_seen_at = datetime(2020, 1, 1, tzinfo=UTC)
    await db.flush()
    response = await client.post("/v1/control", json={"agent_id": agent_id}, headers=auth(key))
    assert response.status_code == 200
    await db.refresh(agent)
    assert agent.last_seen_at is not None and agent.last_seen_at.year > 2020


def _down(*_args: object, **_kwargs: object) -> None:
    raise OperationalError("select 1", {}, Exception("connection refused"))


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ("/v1/control/lease", "handle_lease"),
        ("/v1/control/release", "get_open_lease"),
        ("/v1/control", "control_state"),
    ],
)
async def test_database_outage_sends_retry_after_2(
    client: httpx.AsyncClient,
    make_org: MakeOrg,
    make_api_key: MakeApiKey,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    target: str,
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    import haltwatch_server.api.control as control

    async def down(*_args: object, **_kwargs: object) -> None:
        _down()

    monkeypatch.setattr(control, target, down)
    body: dict[str, object] = {
        "/v1/control/lease": lease_body(agent_id),
        "/v1/control/release": {"lease_id": str(uuid.uuid4()), "reason": "run_ended"},
        "/v1/control": {"agent_id": agent_id},
    }[path]
    response = await client.post(path, json=body, headers=auth(key))
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "2"
    assert response.json()["error"]["code"] == "unavailable"


@pytest.mark.parametrize(
    ("path", "retry_after"),
    [
        ("/v1/control/lease", "2"),
        ("/v1/control/release", "2"),
        ("/v1/control", "2"),
        ("/v1/agents", "5"),
    ],
)
async def test_outage_in_api_key_auth_uses_the_route_retry_after(
    client: httpx.AsyncClient,
    make_org: MakeOrg,
    make_api_key: MakeApiKey,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    retry_after: str,
) -> None:
    key = await make_api_key(await make_org())
    import haltwatch_server.auth.deps as auth_deps

    async def down(*_args: object, **_kwargs: object) -> None:
        _down()

    monkeypatch.setattr(auth_deps, "authenticate_api_key", down)
    response = await client.post(path, json={"name": "x"}, headers=auth(key))
    assert response.status_code == 503
    assert response.headers["Retry-After"] == retry_after


async def test_a_lease_touches_last_seen_only_after_5_seconds(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    agent = await db.get(Agent, uuid.UUID(agent_id))
    assert agent is not None

    async def lease_with_last_seen(last_seen: datetime | None) -> datetime | None:
        agent.last_seen_at = last_seen
        await db.flush()
        response = await client.post(
            "/v1/control/lease", json=lease_body(agent_id), headers=auth(key)
        )
        assert response.status_code == 200, response.text
        await db.refresh(agent)
        return agent.last_seen_at

    recent = utcnow() - timedelta(seconds=2)
    assert await lease_with_last_seen(recent) == recent  # fresh: no write
    stale = utcnow() - timedelta(seconds=6)
    touched = await lease_with_last_seen(stale)
    assert touched is not None and utcnow() - touched < timedelta(seconds=2)
    touched = await lease_with_last_seen(None)
    assert touched is not None and utcnow() - touched < timedelta(seconds=2)


async def test_a_lease_on_a_stopped_run_is_still_denied(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent_id = await register(client, key)
    body = lease_body(agent_id)
    first = (await client.post("/v1/control/lease", json=body, headers=auth(key))).json()
    assert first["verdict"] == "allow"
    run = await db.scalar(select(Run).where(Run.trace_id == body["trace_id"]))
    assert run is not None
    run.status = "stopped"
    await db.flush()
    again = (await client.post("/v1/control/lease", json=body, headers=auth(key))).json()
    assert again["verdict"] == "deny" and again["reason"] == "run_stopped"
