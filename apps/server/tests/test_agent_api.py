import uuid
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.db.models import Agent, Run
from haltwatch_server.ingest.agents import MAX_AGENTS_PER_WORKSPACE
from haltwatch_server.ratelimit.bucket import TokenBucketLimiter

TRACE = "ab" * 16


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def register(client: httpx.AsyncClient, key: str, **body: object) -> httpx.Response:
    payload = {"name": "bot", "framework": "python", "sdk_version": "0.1.0"} | body
    return await client.post("/v1/agents", json=payload, headers=auth(key))


async def start(
    client: httpx.AsyncClient, key: str, agent_id: str, **body: object
) -> httpx.Response:
    payload = {
        "agent_id": agent_id,
        "trace_id": TRACE,
        "trigger": "cron",
        "started_at": datetime.now(UTC).isoformat(),
    } | body
    return await client.post("/v1/runs", json=payload, headers=auth(key))


async def test_register_creates_an_sdk_agent(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    response = await register(client, key, name="  invoice-bot ")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "invoice-bot"
    assert body["workspace_id"] == str(org.workspace_id)
    agent = await db.get_one(Agent, uuid.UUID(body["agent_id"]))
    assert (agent.connection, agent.framework, agent.lifecycle) == ("sdk", "python", "short_lived")
    assert agent.last_seen_at is not None


async def test_register_is_idempotent_by_name(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    key = await make_api_key(await make_org())
    first = (await register(client, key)).json()["agent_id"]
    second = (await register(client, key)).json()["agent_id"]
    assert first == second


async def test_register_takes_over_an_otel_agent(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent = Agent(
        workspace_id=org.workspace_id, name="bot", connection="otel", lifecycle="short_lived"
    )
    db.add(agent)
    await db.flush()
    response = await register(client, key)
    assert response.json()["agent_id"] == str(agent.id)
    await db.refresh(agent)
    assert agent.connection == "sdk" and agent.framework == "python"


async def test_agent_cap(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    for n in range(MAX_AGENTS_PER_WORKSPACE):
        db.add(
            Agent(
                workspace_id=org.workspace_id,
                name=f"agent-{n}",
                connection="otel",
                lifecycle="short_lived",
            )
        )
    await db.flush()
    refused = await register(client, key, name="one-too-many")
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "agent_limit_reached"
    existing = await register(client, key, name="agent-7")
    assert existing.status_code == 200


async def test_same_name_in_two_workspaces_is_two_agents(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    key_a = await make_api_key(await make_org())
    key_b = await make_api_key(await make_org())
    a = (await register(client, key_a)).json()
    b = (await register(client, key_b)).json()
    assert a["agent_id"] != b["agent_id"]
    assert a["workspace_id"] != b["workspace_id"]


async def test_register_requires_a_key(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/agents", json={"name": "bot"})
    assert response.status_code == 401


async def test_register_validates_the_name(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    key = await make_api_key(await make_org())
    assert (await register(client, key, name="   ")).status_code == 422
    assert (await register(client, key, name="x" * 201)).status_code == 422


async def test_start_run_creates_a_running_run_once(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    key = await make_api_key(await make_org())
    agent_id = (await register(client, key)).json()["agent_id"]
    later = datetime.now(UTC)
    first = await start(client, key, agent_id, started_at=later.isoformat())
    assert first.status_code == 200, first.text
    earlier = later - timedelta(seconds=30)
    second = await start(client, key, agent_id, started_at=earlier.isoformat(), trigger="manual")
    assert second.json()["run_id"] == first.json()["run_id"]
    run = await db.get_one(Run, uuid.UUID(first.json()["run_id"]))
    await db.refresh(run)
    assert run.status == "running"
    assert run.trigger == "cron"  # the first trigger is kept
    assert run.started_at == earlier  # started_at only moves earlier


async def test_start_run_for_another_workspaces_agent_is_404(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    key_a = await make_api_key(await make_org())
    key_b = await make_api_key(await make_org())
    agent_a = (await register(client, key_a)).json()["agent_id"]
    response = await start(client, key_b, agent_a)
    assert response.status_code == 404
    assert (await db.scalars(select(Run).where(Run.trace_id == TRACE))).all() == []


async def test_start_run_validates_input(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    key = await make_api_key(await make_org())
    agent_id = (await register(client, key)).json()["agent_id"]
    assert (await start(client, key, agent_id, trace_id="XYZ")).status_code == 422
    assert (await start(client, key, agent_id, trace_id="AB" * 16)).status_code == 422
    naive = datetime.now().replace(tzinfo=None).isoformat()
    assert (await start(client, key, agent_id, started_at=naive)).status_code == 422


async def test_control_endpoints_are_rate_limited(
    app: FastAPI, client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    app.state.control_limiter = TokenBucketLimiter(rate=0.01, capacity=1)
    key = await make_api_key(await make_org())
    assert (await register(client, key)).status_code == 200
    refused = await register(client, key)
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1


async def test_start_run_rejects_start_times_outside_the_window(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    key = await make_api_key(await make_org())
    agent_id = (await register(client, key)).json()["agent_id"]
    now = datetime.now(UTC)
    for bad in (
        "0001-01-01T00:00:00+05:00",
        "9999-12-31T23:00:00-05:00",
        (now - timedelta(hours=49)).isoformat(),
        (now + timedelta(minutes=11)).isoformat(),
    ):
        response = await start(client, key, agent_id, started_at=bad)
        assert response.status_code == 422, bad
    assert (await db.scalars(select(Run).where(Run.trace_id == TRACE))).all() == []
    ok = await start(client, key, agent_id, started_at=(now - timedelta(hours=47)).isoformat())
    assert ok.status_code == 200, ok.text


async def test_register_records_versions_and_a_switch_clears_the_old_one(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    response = await register(
        client, key, framework="langgraph", framework_version="1.2.14", sdk_version="0.2.0"
    )
    assert response.status_code == 200, response.text
    agent = await db.get_one(Agent, uuid.UUID(response.json()["agent_id"]))
    assert (agent.framework, agent.framework_version, agent.sdk_version) == (
        "langgraph",
        "1.2.14",
        "0.2.0",
    )
    await register(client, key, framework="python", sdk_version="0.2.1")
    await db.refresh(agent)
    assert (agent.framework, agent.framework_version, agent.sdk_version) == (
        "python",
        None,
        "0.2.1",
    )


async def test_an_omitted_sdk_version_is_kept(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    key = await make_api_key(await make_org())
    first = await register(client, key, sdk_version="0.2.0")
    body = {"name": "bot", "framework": "python"}
    await client.post("/v1/agents", json=body, headers=auth(key))
    agent = await db.get_one(Agent, uuid.UUID(first.json()["agent_id"]), populate_existing=True)
    assert agent.sdk_version == "0.2.0"


async def test_a_registration_without_a_framework_keeps_its_version(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    key = await make_api_key(await make_org())
    first = await register(client, key, framework="langgraph", framework_version="1.2.16")
    await client.post("/v1/agents", json={"name": "bot"}, headers=auth(key))
    agent = await db.get_one(Agent, uuid.UUID(first.json()["agent_id"]), populate_existing=True)
    assert (agent.framework, agent.framework_version) == ("langgraph", "1.2.16")


async def test_register_refuses_a_long_framework_version(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    key = await make_api_key(await make_org())
    response = await register(client, key, framework_version="1" * 101)
    assert response.status_code == 422
