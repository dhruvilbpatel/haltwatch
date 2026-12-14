"""The real SDK, its threads and the real app on committed data: a budget pauses the agent
mid-run, the owner raises the limit and resumes, and the held call finishes."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import haltwatch
from conftest import DEFAULT_PASSWORD
from haltwatch_server.api.app import create_app
from haltwatch_server.auth.api_keys import generate_api_key
from haltwatch_server.config import Settings
from haltwatch_server.db.models import (
    Agent,
    ApiKey,
    Budget,
    Incident,
    IncidentEvent,
    ModelPrice,
    Run,
)
from haltwatch_server.onboarding import CreatedOrg, create_org
from helpers import purge_org, sign_in
from test_e2e_example import LoopbackTransport

Sessions = async_sessionmaker[AsyncSession]
MODEL = "gpt-4o-mini"


@dataclass
class Live:
    org: CreatedOrg
    key: str
    budget_id: uuid.UUID
    client: httpx.AsyncClient
    tasks: list[asyncio.Task[str]] = field(default_factory=list)

    def start(self, calls: int) -> asyncio.Task[str]:
        transport = LoopbackTransport(self.client, asyncio.get_running_loop(), self.key)
        task = asyncio.create_task(asyncio.to_thread(spender(transport, self.key, calls)))
        self.tasks.append(task)
        return task


@pytest.fixture
async def live(committed_sessions: Sessions, settings: Settings) -> AsyncIterator[Live]:
    suffix = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"E2E control {suffix}",
            owner_email=f"e2e{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        new = generate_api_key()
        db.add(
            ApiKey(
                workspace_id=org.workspace_id,
                name="e2e",
                prefix=new.prefix,
                key_hash=new.key_hash,
                created_by=org.owner_id,
            )
        )
        # Each call of 1,000 input tokens costs $0.00225, about ₹0.20 at the bundled rate.
        db.add(
            ModelPrice(
                provider="openai",
                model=MODEL,
                input_per_mtok_usd=Decimal("2.25"),
                output_per_mtok_usd=Decimal("0"),
                source="manual",
                workspace_id=org.workspace_id,
                valid_from=datetime(2000, 1, 1, tzinfo=UTC),
            )
        )
        budget = Budget(
            workspace_id=org.workspace_id,
            period="day",
            limit_amount=Decimal("0.50"),
            currency="INR",
            action_on_exceed="pause",
        )
        db.add(budget)
        await db.commit()
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        state = Live(org=org, key=new.full_key, budget_id=budget.id, client=client)
        try:
            yield state
        finally:
            # A failed test may leave the spender thread held; stop the SDK and wait for it so
            # neither it nor its module globals reach the next test.
            await asyncio.to_thread(haltwatch.shutdown, 2)
            await asyncio.wait(state.tasks, timeout=40) if state.tasks else None
    await app.state.engine.dispose()
    async with committed_sessions() as db:
        await purge_org(db, org)
        await db.commit()


def spender(transport: LoopbackTransport, key: str, calls: int) -> Callable[[], str]:
    def main() -> str:
        haltwatch.init("e2e-spender", api_key=key, transport=transport, pause_timeout=30)
        try:
            with haltwatch.run(trigger="e2e"):
                for _ in range(calls):
                    with haltwatch.model_call("openai", MODEL) as call:
                        call.set_usage(input_tokens=1000, output_tokens=0)
            return "finished"
        except haltwatch.HaltwatchStop as exc:
            return type(exc).__name__
        finally:
            haltwatch.flush(timeout=5)
            haltwatch.shutdown(timeout=2)

    return main


async def wait_for_status(sessions: Sessions, org: CreatedOrg, status: str) -> Agent:
    for _ in range(200):
        async with sessions() as db:
            agent = await db.scalar(
                select(Agent).where(Agent.workspace_id == org.workspace_id, Agent.status == status)
            )
        if agent is not None:
            return agent
        await asyncio.sleep(0.1)
    raise AssertionError(f"the agent never became {status}")


async def run_status(sessions: Sessions, agent_id: uuid.UUID, *, not_: str) -> Run:
    """The agent's run, once its status is no longer `not_` (the root span may still be on
    its way); gives up after about ten seconds."""
    run: Run | None = None
    for _ in range(100):
        async with sessions() as db:
            run = await db.scalar(select(Run).where(Run.agent_id == agent_id))
        if run is not None and run.status != not_:
            break
        await asyncio.sleep(0.1)
    assert run is not None
    return run


async def test_budget_pause_then_resume_lets_the_held_call_finish(
    committed_sessions: Sessions, live: Live
) -> None:
    task = live.start(calls=6)
    agent = await wait_for_status(committed_sessions, live.org, "paused")
    assert agent.status_cause == "budget"
    await sign_in(live.client, live.org.owner_email)
    ws = live.org.workspace_id
    raised = await live.client.patch(
        f"/api/workspaces/{ws}/budgets/{live.budget_id}", json={"limit": "100"}
    )
    assert raised.status_code == 200, raised.text
    resumed = await live.client.post(
        f"/api/workspaces/{ws}/agents/{agent.id}/commands",
        json={"type": "resume", "idempotency_key": str(uuid.uuid4())},
    )
    assert resumed.status_code == 200, resumed.text
    assert await asyncio.wait_for(task, timeout=45) == "finished"
    async with committed_sessions() as db:
        incident = await db.scalar(select(Incident).where(Incident.workspace_id == ws))
        assert incident is not None
        messages = list(
            await db.scalars(
                select(IncidentEvent.message).where(IncidentEvent.incident_id == incident.id)
            )
        )
    run = await run_status(committed_sessions, agent.id, not_="running")
    assert run.status == "succeeded"
    assert any(m.startswith("Resumed by") for m in messages)


async def test_kill_during_a_hold_stops_the_run(committed_sessions: Sessions, live: Live) -> None:
    task = live.start(calls=6)
    agent = await wait_for_status(committed_sessions, live.org, "paused")
    await sign_in(live.client, live.org.owner_email)
    killed = await live.client.post(
        f"/api/workspaces/{live.org.workspace_id}/agents/{agent.id}/commands",
        json={"type": "kill", "idempotency_key": str(uuid.uuid4())},
    )
    assert killed.status_code == 200, killed.text
    assert await asyncio.wait_for(task, timeout=45) == "AgentKilled"
    run = await run_status(committed_sessions, agent.id, not_="running")
    assert run.status == "stopped"
