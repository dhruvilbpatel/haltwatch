"""Races between leases, ingest, exhaustion and commands, on really committed data."""

import asyncio
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD
from haltwatch_server.api.control import LeaseOut, LeaseRequest, handle_lease
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    Budget,
    BudgetUsage,
    Command,
    Incident,
    Run,
    Workspace,
)
from haltwatch_server.fx.rates import effective_rate, usd_to_local
from haltwatch_server.ingest.otlp import parse_json
from haltwatch_server.ingest.writer import ingest
from haltwatch_server.onboarding import CreatedOrg, create_org
from haltwatch_server.policy.budgets import apply_exhaustion, on_exhausted
from haltwatch_server.policy.control import issue_command
from haltwatch_server.policy.leases import (
    Granted,
    expire_leases,
    get_open_lease,
    grant_lease,
    release_lease,
)
from haltwatch_server.policy.periods import period_bounds
from haltwatch_server.policy.usage import Usage, applicable_budgets
from haltwatch_server.pricing.lookup import Price, PriceBook
from helpers import purge_org
from otlp_helpers import body, export, model_span, new_span_id

Sessions = async_sessionmaker[AsyncSession]
BOOK = PriceBook(
    [
        Price(
            provider="openai",
            model="gpt-4o",
            input_per_mtok=Decimal("2.5"),
            output_per_mtok=Decimal("10"),
            cached_input_per_mtok=None,
            workspace_id=None,
            valid_from=datetime(2000, 1, 1, tzinfo=UTC),
        )
    ]
)


AGENTS = 3
SEEDED_SPENT = Decimal("9.5")  # of the ₹10 workspace budget: nearly exhausted
# One model_span (1,000 input and 100 output tokens of gpt-4o) costs this many USD.
SPAN_USD = Decimal("0.0035")


@dataclass
class Shared:
    """Three SDK agents sharing a ₹10 workspace day budget; each also has a ₹100 agent day
    budget, so every lease locks two usage rows and races cross agent row locks."""

    org: CreatedOrg
    agent_ids: list[uuid.UUID]
    workspace_budget_id: uuid.UUID
    agent_budget_ids: dict[uuid.UUID, uuid.UUID]
    traces: dict[uuid.UUID, list[str]]  # each agent's runs

    def spread(self, count: int) -> list[tuple[uuid.UUID, str]]:
        """`count` (agent, trace) pairs, round robin across the agents."""
        pairs = []
        for i in range(count):
            agent_id = self.agent_ids[i % AGENTS]
            pairs.append((agent_id, self.traces[agent_id][i // AGENTS]))
        return pairs


@pytest.fixture
async def shared(committed_sessions: Sessions) -> AsyncIterator[Shared]:
    suffix = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Control race {suffix}",
            owner_email=f"race{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        agents = [
            Agent(
                workspace_id=org.workspace_id,
                name=f"racer-{n}",
                connection="sdk",
                lifecycle="short_lived",
            )
            for n in range(AGENTS)
        ]
        db.add_all(agents)
        await db.flush()
        workspace_budget = Budget(
            workspace_id=org.workspace_id,
            period="day",
            limit_amount=Decimal("10"),
            currency="INR",
            action_on_exceed="pause",
        )
        agent_budgets = {
            agent.id: Budget(
                workspace_id=org.workspace_id,
                agent_id=agent.id,
                period="day",
                limit_amount=Decimal("100"),
                currency="INR",
                action_on_exceed="pause",
            )
            for agent in agents
        }
        db.add_all([workspace_budget, *agent_budgets.values()])
        traces = {agent.id: [secrets.token_hex(16) for _ in range(20)] for agent in agents}
        for agent_id, agent_traces in traces.items():
            for trace in agent_traces:
                db.add(Run(agent_id=agent_id, workspace_id=org.workspace_id, trace_id=trace))
        await db.commit()
        shared = Shared(
            org=org,
            agent_ids=sorted(a.id for a in agents),
            workspace_budget_id=workspace_budget.id,
            agent_budget_ids={a: b.id for a, b in agent_budgets.items()},
            traces=traces,
        )
    yield shared
    async with committed_sessions() as db:
        await purge_org(db, org)
        await db.commit()


async def _workspace(db: AsyncSession, shared: Shared) -> Workspace:
    workspace = await db.get(Workspace, shared.org.workspace_id)
    assert workspace is not None
    return workspace


async def _usage(sessions: Sessions, budget_id: uuid.UUID) -> tuple[Decimal, Decimal]:
    async with sessions() as db:
        row = await db.execute(
            select(
                func.coalesce(func.sum(BudgetUsage.spent), 0),
                func.coalesce(func.sum(BudgetUsage.reserved), 0),
            ).where(BudgetUsage.budget_id == budget_id)
        )
        spent, reserved = row.one()
        return Decimal(spent), Decimal(reserved)


async def _seed_spent(sessions: Sessions, shared: Shared, spent: Decimal) -> None:
    async with sessions() as db:
        workspace = await _workspace(db, shared)
        start, _ = period_bounds("day", workspace.time_zone, utcnow())
        db.add(BudgetUsage(budget_id=shared.workspace_budget_id, period_start=start, spent=spent))
        await db.commit()


async def _lease(sessions: Sessions, shared: Shared, agent_id: uuid.UUID, trace: str) -> LeaseOut:
    async with sessions() as db:
        return await handle_lease(
            db,
            workspace=await _workspace(db, shared),
            body=LeaseRequest(agent_id=agent_id, trace_id=trace),
            book=BOOK,
            now=utcnow(),
        )


def _granted(out: LeaseOut) -> Decimal:
    return out.amount if out.verdict == "allow" and out.amount is not None else Decimal(0)


async def _assert_one_pause_per_agent(sessions: Sessions, shared: Shared) -> None:
    async with sessions() as db:
        rows = await db.execute(
            select(Command.agent_id, func.count())
            .where(Command.agent_id.in_(shared.agent_ids), Command.type == "pause")
            .group_by(Command.agent_id)
        )
        pauses = {agent_id: count for agent_id, count in rows}
        statuses = set(await db.scalars(select(Agent.status).where(Agent.id.in_(shared.agent_ids))))
    assert pauses == {agent_id: 1 for agent_id in shared.agent_ids}
    assert statuses == {"paused"}


async def _incident_count(sessions: Sessions, shared: Shared) -> int:
    async with sessions() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(Incident)
            .where(Incident.workspace_id == shared.org.workspace_id)
        )
    assert count is not None
    return count


async def test_racing_leases_never_reserve_past_the_limit(
    committed_sessions: Sessions, shared: Shared
) -> None:
    await _seed_spent(committed_sessions, shared, SEEDED_SPENT)
    pairs = shared.spread(50)
    outs = await asyncio.gather(*(_lease(committed_sessions, shared, a, t) for a, t in pairs))

    spent, reserved = await _usage(committed_sessions, shared.workspace_budget_id)
    assert spent == SEEDED_SPENT
    assert reserved == sum((_granted(o) for o in outs), Decimal(0))  # no lost update
    assert reserved > 0 and spent + reserved <= Decimal("10")  # no overshoot
    for agent_id in shared.agent_ids:
        _, agent_reserved = await _usage(committed_sessions, shared.agent_budget_ids[agent_id])
        mine = (_granted(o) for (a, _), o in zip(pairs, outs, strict=True) if a == agent_id)
        assert agent_reserved == sum(mine, Decimal(0))
    assert any(o.reason == "budget_exceeded" for o in outs)
    assert await _incident_count(committed_sessions, shared) == 1
    await _assert_one_pause_per_agent(committed_sessions, shared)


async def test_leases_and_ingest_interleave_without_deadlocks(
    committed_sessions: Sessions, shared: Shared
) -> None:
    await _seed_spent(committed_sessions, shared, SEEDED_SPENT)
    pairs = shared.spread(30)
    batches = [pairs[i : i + AGENTS] for i in range(0, len(pairs), AGENTS)]  # one per agent

    async def send(batch: list[tuple[uuid.UUID, str]]) -> None:
        payload = {
            "resourceSpans": [
                export(
                    model_span(trace, parent=new_span_id()),
                    resource={"haltwatch.agent.id": str(agent_id)},
                )["resourceSpans"][0]
                for agent_id, trace in batch
            ]
        }
        async with committed_sessions() as db:
            result = await ingest(
                db,
                workspace_id=shared.org.workspace_id,
                resources=parse_json(body(payload)),
                prices=BOOK,
                now=utcnow(),
            )
            await db.commit()
            for incident_id in result.exhaustions:  # as the OTLP endpoint does
                await apply_exhaustion(db, incident_id, utcnow())
                await db.commit()

    outs, _ = await asyncio.gather(
        asyncio.gather(*(_lease(committed_sessions, shared, a, t) for a, t in pairs)),
        asyncio.gather(*(send(b) for b in batches)),
    )

    async with committed_sessions() as db:
        rate = await effective_rate(db, await _workspace(db, shared))
    assert rate is not None
    # Settlement converts each batch's total per budget, so expected values follow suit.
    per_batch = usd_to_local(SPAN_USD * AGENTS, rate)
    spent, reserved = await _usage(committed_sessions, shared.workspace_budget_id)
    assert spent == SEEDED_SPENT + per_batch * len(batches)  # every call counted once
    assert reserved == sum((_granted(o) for o in outs), Decimal(0))
    for agent_id in shared.agent_ids:
        agent_spent, agent_reserved = await _usage(
            committed_sessions, shared.agent_budget_ids[agent_id]
        )
        assert agent_spent == usd_to_local(SPAN_USD, rate) * len(batches)
        mine = (_granted(o) for (a, _), o in zip(pairs, outs, strict=True) if a == agent_id)
        assert agent_reserved == sum(mine, Decimal(0))
    assert await _incident_count(committed_sessions, shared) == 1  # the workspace budget's
    await _assert_one_pause_per_agent(committed_sessions, shared)


async def test_racing_exhaustions_open_one_incident_and_one_pause_per_agent(
    committed_sessions: Sessions, shared: Shared
) -> None:
    async def exhaust(n: int) -> None:
        agent_id = shared.agent_ids[n % AGENTS]
        async with committed_sessions() as db:
            workspace = await _workspace(db, shared)
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            run_id = await db.scalar(
                select(Run.id).where(Run.trace_id == shared.traces[agent_id][0])
            )
            assert run_id is not None
            applicable = await applicable_budgets(
                db, workspace=workspace, agent=agent, run_id=run_id, at=utcnow()
            )
            # Alternate between the shared workspace budget and the agent's own budget.
            want_workspace = (n // AGENTS) % 2 == 0
            [chosen] = [a for a in applicable if (a.budget.agent_id is None) == want_workspace]
            # Called without the usage locks, which is enough for the incident dedupe.
            incident_id = await on_exhausted(
                db,
                chosen,
                workspace=workspace,
                usage=Usage(chosen.budget.limit_amount, Decimal(0)),
                used=chosen.budget.limit_amount,
                rate=await effective_rate(db, workspace),
                now=utcnow(),
            )
            await db.commit()
            await apply_exhaustion(db, incident_id, utcnow())
            await db.commit()

    await asyncio.gather(*(exhaust(n) for n in range(20)))
    # One for the workspace budget and one per agent budget; one pause per agent.
    assert await _incident_count(committed_sessions, shared) == 1 + AGENTS
    await _assert_one_pause_per_agent(committed_sessions, shared)


async def test_same_idempotency_key_makes_one_command(
    committed_sessions: Sessions, shared: Shared
) -> None:
    agent_id = shared.agent_ids[0]

    async def pause() -> uuid.UUID | None:
        async with committed_sessions() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            result = await issue_command(
                db,
                agent,
                "pause",
                source="dashboard",
                issued_by=None,
                reason=None,
                idempotency_key=f"same-{agent_id}",
                now=utcnow(),
            )
            await db.commit()
            return result.command.id if result.command is not None else None

    ids = await asyncio.gather(*(pause() for _ in range(10)))
    async with committed_sessions() as db:
        rows = list(await db.scalars(select(Command.id).where(Command.agent_id == agent_id)))
    assert len(rows) == 1
    assert set(ids) == {rows[0]}  # every caller gets the first command back


async def test_expiry_racing_a_release_frees_the_reservation_once(
    committed_sessions: Sessions, shared: Shared
) -> None:
    async with committed_sessions() as db:
        workspace = await _workspace(db, shared)
        agent_id = shared.agent_ids[0]
        agent = await db.get(Agent, agent_id)
        run_id = await db.scalar(select(Run.id).where(Run.trace_id == shared.traces[agent_id][0]))
        assert agent is not None and run_id is not None
        rate = await effective_rate(db, workspace)
        assert rate is not None
        granted = await grant_lease(
            db,
            workspace=workspace,
            agent=agent,
            run_id=run_id,
            rate=rate,
            now=utcnow() - timedelta(minutes=10),
        )
        assert isinstance(granted, Granted)
        lease_id = granted.lease.id
        await db.commit()
    budget_ids = [shared.workspace_budget_id, shared.agent_budget_ids[agent_id]]
    for budget_id in budget_ids:
        _, held = await _usage(committed_sessions, budget_id)
        assert held > 0

    async def expire() -> None:
        async with committed_sessions() as db:
            await expire_leases(db, utcnow())
            await db.commit()

    async def release() -> None:
        async with committed_sessions() as db:
            lease = await get_open_lease(db, lease_id, workspace_id=shared.org.workspace_id)
            if lease is not None:
                await release_lease(db, lease, reason="run_ended", now=utcnow())
            await db.commit()

    await asyncio.gather(expire(), release(), expire(), release())
    for budget_id in budget_ids:
        _, reserved = await _usage(committed_sessions, budget_id)
        assert reserved == 0


async def _wait_for_lock_waiter(sessions: Sessions) -> None:
    """Until some connection is blocked on a row lock (or 5 s pass)."""
    for _ in range(100):
        async with sessions() as db:
            waiting = await db.scalar(
                select(func.count())
                .select_from(text("pg_stat_activity"))
                .where(text("wait_event_type = 'Lock' AND datname = current_database()"))
            )
        if waiting:
            return
        await asyncio.sleep(0.05)


async def test_workspace_kill_releases_leases_after_every_run_lock(
    committed_sessions: Sessions, shared: Shared
) -> None:
    """A workspace kill must not hold a usage row while it waits for a later agent's lease:
    a release holding that lease and waiting for the usage row would deadlock."""
    first, second = shared.agent_ids[0], shared.agent_ids[1]
    lease_ids: dict[uuid.UUID, uuid.UUID] = {}
    async with committed_sessions() as db:
        workspace = await _workspace(db, shared)
        budget = await db.get(Budget, shared.workspace_budget_id)
        assert budget is not None
        budget.action_on_exceed = "kill"
        rate = await effective_rate(db, workspace)
        assert rate is not None
        for agent_id in (first, second):
            agent = await db.get(Agent, agent_id)
            run_id = await db.scalar(
                select(Run.id).where(Run.trace_id == shared.traces[agent_id][0])
            )
            assert agent is not None and run_id is not None
            granted = await grant_lease(
                db, workspace=workspace, agent=agent, run_id=run_id, rate=rate, now=utcnow()
            )
            assert isinstance(granted, Granted)
            lease_ids[agent_id] = granted.lease.id
        applicable = await applicable_budgets(
            db, workspace=workspace, agent=agent, run_id=run_id, at=utcnow()
        )
        [chosen] = [a for a in applicable if a.budget.agent_id is None]
        incident_id = await on_exhausted(
            db,
            chosen,
            workspace=workspace,
            usage=Usage(chosen.budget.limit_amount, Decimal(0)),
            used=chosen.budget.limit_amount,
            rate=rate,
            now=utcnow(),
        )
        await db.commit()

    async def kill() -> None:
        async with committed_sessions() as db:
            await apply_exhaustion(db, incident_id, utcnow())
            await db.commit()

    async with committed_sessions() as releaser:
        # The release path: the second agent's lease is locked first, as get_open_lease does.
        lease = await get_open_lease(
            releaser, lease_ids[second], workspace_id=shared.org.workspace_id
        )
        assert lease is not None
        task = asyncio.create_task(kill())
        await _wait_for_lock_waiter(committed_sessions)
        await asyncio.wait_for(
            release_lease(releaser, lease, reason="run_ended", now=utcnow()), timeout=30
        )
        await releaser.commit()
    await asyncio.wait_for(task, timeout=30)

    async with committed_sessions() as db:
        statuses = set(await db.scalars(select(Agent.status).where(Agent.id.in_(shared.agent_ids))))
    assert statuses == {"killed"}
    _, reserved = await _usage(committed_sessions, shared.workspace_budget_id)
    assert reserved == 0
