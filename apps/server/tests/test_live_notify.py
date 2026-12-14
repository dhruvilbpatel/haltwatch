import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.live.hub import asyncpg_connect_args
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.live.signals import CHANNEL
from haltwatch_server.onboarding import CreatedOrg
from haltwatch_server.worker.jobs.runs import close_abandoned_runs
from helpers import make_agent, make_run
from otlp_helpers import body, export, model_span, new_span_id, new_trace_id, span

Calls = list[tuple[uuid.UUID, set[uuid.UUID], set[uuid.UUID]]]


@pytest.fixture
async def listener(test_database_url: str) -> AsyncIterator[asyncio.Queue[str]]:
    queue: asyncio.Queue[str] = asyncio.Queue()
    conn = await asyncpg.connect(**asyncpg_connect_args(test_database_url))
    await conn.add_listener(CHANNEL, lambda *args: queue.put_nowait(args[3]))
    yield queue
    await conn.close()


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    recorded: Calls = []

    async def fake(
        db: AsyncSession, workspace_id: uuid.UUID, agent_ids: Any, run_ids: Any, **_: Any
    ) -> None:
        recorded.append((workspace_id, set(agent_ids), set(run_ids)))

    for target in (
        "haltwatch_server.ingest.writer.notify_changes",
        "haltwatch_server.api.agent.notify_changes",
        "haltwatch_server.worker.jobs.runs.notify_changes",
    ):
        monkeypatch.setattr(target, fake)
    return recorded


async def test_a_committed_notify_is_delivered(
    engine: AsyncEngine, listener: asyncio.Queue[str]
) -> None:
    ws, agent = uuid.uuid4(), uuid.uuid4()
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        await notify_changes(session, ws, [agent], [])
        await session.commit()
        await session.close()
    payload = await asyncio.wait_for(listener.get(), timeout=5)
    assert json.loads(payload) == {"w": str(ws), "a": [str(agent)], "r": []}


async def test_a_rolled_back_notify_is_never_delivered(
    engine: AsyncEngine, listener: asyncio.Queue[str]
) -> None:
    async with engine.connect() as conn:
        session = AsyncSession(bind=conn)
        await notify_changes(session, uuid.uuid4(), [uuid.uuid4()], [])
        await session.rollback()
        await session.close()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(listener.get(), timeout=0.5)


@pytest.fixture
async def org(make_org: MakeOrg) -> CreatedOrg:
    return await make_org()


@pytest.fixture
async def key(org: CreatedOrg, make_api_key: MakeApiKey) -> str:
    return await make_api_key(org)


async def post_traces(client: httpx.AsyncClient, key: str, payload: dict[str, Any]) -> None:
    response = await client.post(
        "/v1/traces",
        content=body(payload),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text


async def test_ingest_signals_the_agents_and_runs_it_wrote(
    client: httpx.AsyncClient, key: str, org: CreatedOrg, calls: Calls
) -> None:
    trace, root = new_trace_id(), new_span_id()
    payload = export(span(trace, span_id=root, status=1), model_span(trace, parent=root))
    await post_traces(client, key, payload)
    [(workspace_id, agents, runs)] = calls
    assert workspace_id == org.workspace_id
    assert len(agents) == 1 and len(runs) == 1
    await post_traces(client, key, payload)  # an exact duplicate inserts nothing
    assert len(calls) == 1


async def test_registering_an_agent_and_starting_a_run_signal(
    client: httpx.AsyncClient, key: str, org: CreatedOrg, calls: Calls
) -> None:
    headers = {"Authorization": f"Bearer {key}"}
    registered = await client.post("/v1/agents", json={"name": "bot"}, headers=headers)
    agent_id = uuid.UUID(registered.json()["agent_id"])
    assert calls[-1] == (org.workspace_id, {agent_id}, set())
    started = await client.post(
        "/v1/runs",
        json={
            "agent_id": str(agent_id),
            "trace_id": new_trace_id(),
            "started_at": utcnow().isoformat(),
        },
        headers=headers,
    )
    run_id = uuid.UUID(started.json()["run_id"])
    assert calls[-1] == (org.workspace_id, {agent_id}, {run_id})


async def test_closing_abandoned_runs_signals_each_workspace(
    db: AsyncSession, make_org: MakeOrg, calls: Calls
) -> None:
    first, second = await make_org(), await make_org()
    old = utcnow() - timedelta(hours=2)
    a1 = await make_agent(db, first.workspace_id)
    a2 = await make_agent(db, second.workspace_id)
    r1 = await make_run(db, a1, status="running", started_at=old, last_activity_at=old)
    r2 = await make_run(db, a2, status="running", started_at=old, last_activity_at=old)
    await close_abandoned_runs(db, None)  # type: ignore[arg-type]
    by_workspace = {ws: (agents, runs) for ws, agents, runs in calls}
    assert by_workspace[first.workspace_id] == ({a1.id}, {r1.id})
    assert by_workspace[second.workspace_id] == ({a2.id}, {r2.id})
