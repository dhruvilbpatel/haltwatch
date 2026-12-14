import json
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, BudgetUsage, FxRate, Incident, Job
from haltwatch_server.fx.rates import market_rate
from haltwatch_server.policy.budgets import apply_exhaustion, on_exhausted
from haltwatch_server.policy.leases import Granted, grant_lease
from haltwatch_server.policy.usage import Usage, applicable_budgets
from haltwatch_server.worker.jobs.budgets import period_reset_job
from haltwatch_server.worker.jobs.fx import refresh_fx
from haltwatch_server.worker.jobs.leases import expire_job
from haltwatch_server.worker.jobs.prices import Fetch
from haltwatch_server.worker.main import build_registry
from helpers import make_budget, make_world

RATES = {f"C{chr(65 + i // 26)}{chr(65 + i % 26)}": 1 + i for i in range(25)} | {"INR": 90.5}


def returning(data: bytes) -> Fetch:
    async def fetch() -> bytes:
        return data

    return fetch


def failing() -> Fetch:
    async def fetch() -> bytes:
        raise httpx.ConnectError("offline")

    return fetch


def quote(rates: dict[str, float]) -> bytes:
    return json.dumps({"amount": 1, "base": "USD", "date": "2026-10-10", "rates": rates}).encode()


async def test_refresh_fx_inserts_ecb_rows(db: AsyncSession) -> None:
    now = utcnow()
    assert await refresh_fx(db, returning(quote(RATES)), now=now) == len(RATES)
    inr = await market_rate(db, "INR")
    assert inr is not None and (inr.per_usd, inr.source) == (Decimal("90.5"), "ecb")


async def test_refresh_fx_skips_failures_and_short_lists(db: AsyncSession) -> None:
    before = len(list(await db.scalars(select(FxRate))))
    assert await refresh_fx(db, failing(), now=utcnow()) == 0
    assert await refresh_fx(db, returning(b"{nope"), now=utcnow()) == 0
    assert await refresh_fx(db, returning(quote({"INR": 90.0})), now=utcnow()) == 0
    assert len(list(await db.scalars(select(FxRate)))) == before


async def test_expire_job_frees_a_dead_lease_then_a_full_one_is_granted(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    await grant_lease(
        db,
        workspace=w.workspace,
        agent=w.agent,
        run_id=w.run.id,
        rate=w.rate,
        now=utcnow() - timedelta(minutes=10),
    )
    await expire_job(db, Job(kind="leases.expire", payload={}))
    usage = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == budget.id))
    assert usage is not None
    await db.refresh(usage)
    assert usage.reserved == 0
    fresh = await grant_lease(
        db, workspace=w.workspace, agent=w.agent, run_id=w.run.id, rate=w.rate, now=utcnow()
    )
    assert isinstance(fresh, Granted) and fresh.lease.amount == Decimal("10.0000")


async def test_period_reset_after_the_budget_was_deleted(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, agent_id=w.agent.id, limit="1")
    [applicable] = await applicable_budgets(
        db, workspace=w.workspace, agent=w.agent, run_id=w.run.id, at=utcnow()
    )
    incident_id = await on_exhausted(
        db,
        applicable,
        workspace=w.workspace,
        usage=Usage(Decimal(1), Decimal(0)),
        used=Decimal(1),
        rate=w.rate,
        now=utcnow(),
    )
    await apply_exhaustion(db, incident_id, utcnow())
    await db.delete(budget)
    await db.flush()
    incident = await db.get(Incident, incident_id)
    assert incident is not None
    period_end = datetime.fromisoformat(incident.details["period_end"])
    # The job reads the clock itself; move the incident's period into the past instead.
    incident.details = incident.details | {
        "period_end": (utcnow() - timedelta(seconds=1)).isoformat()
    }
    assert period_end > utcnow()
    await db.flush()
    await period_reset_job(db, Job(kind="budgets.period_reset", payload={}))
    agent = await db.get(Agent, w.agent.id, populate_existing=True)
    await db.refresh(incident)
    assert agent is not None and agent.status == "active"
    assert (incident.status, incident.resolution) == ("resolved", "period_reset")


def test_the_three_jobs_are_registered() -> None:
    kinds = {spec.kind for spec in build_registry().recurring()}
    assert {"fx.refresh", "leases.expire", "budgets.period_reset", "channels.cleanup"} <= kinds
