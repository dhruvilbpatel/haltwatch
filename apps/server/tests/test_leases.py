from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import BudgetUsage, RunBudgetUsage
from haltwatch_server.fx.rates import Rate, local_to_usd
from haltwatch_server.policy.leases import (
    Granted,
    Refused,
    default_lease_cap,
    drop_stale_holds,
    expire_leases,
    get_open_lease,
    grant_lease,
    lease_amount,
    release_lease,
    release_run_leases,
    settle_lease_holds,
)
from haltwatch_server.policy.usage import adjust_usage, applicable_budgets, lock_usage
from helpers import World, make_budget, make_run, make_world

D = Decimal

# --- pure arithmetic ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("limits", "cap", "expected"),
    [
        ([], D(10), None),
        ([(D(200), D(200))], D(10), D("10.0000")),  # 10% of 200 is 20, capped at 10
        ([(D(200), D(50))], D(10), D("5.0000")),  # 10% of what's left
        ([(D(200), D(1))], D(10), D("1.0000")),  # the 1% floor (2) is more than what's left
        ([(D(200), D(15))], D(10), D("2.0000")),  # 10% is 1.5; the floor of 1% x 200 wins
        ([(D(200), D(200)), (D(5), D(5))], D(10), D("0.5000")),  # the tightest budget wins
    ],
)
def test_lease_amount(limits: list[tuple[D, D]], cap: D, expected: D | None) -> None:
    assert lease_amount(limits, cap) == expected


async def test_default_cap_is_ten_rupees(db: AsyncSession) -> None:
    assert await default_lease_cap(db, Rate("INR", D("88.712"), "ecb", None)) == D("10")
    usd = await default_lease_cap(db, Rate("USD", D(1), "identity", None))
    assert usd == D("0.11")  # 10 / 88.712, from the bundled INR rate


# --- granting -----------------------------------------------------------------------


async def _day_usage(db: AsyncSession, budget_id: object) -> BudgetUsage:
    row = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == budget_id))
    assert row is not None
    await db.refresh(row)
    return row


async def _grant(db: AsyncSession, w: World, now: object = None) -> Granted | Refused:
    return await grant_lease(
        db, workspace=w.workspace, agent=w.agent, run_id=w.run.id, rate=w.rate, now=now or utcnow()
    )


async def test_grant_reserves_on_every_applicable_budget(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    day = await make_budget(db, w.workspace.id, limit="200")
    alert = await make_budget(
        db, w.workspace.id, period="month", limit="1000", action="alert", agent_id=w.agent.id
    )
    result = await _grant(db, w)
    assert isinstance(result, Granted)
    assert result.lease.amount == D("10.0000")
    assert result.lease.amount_usd == D("0.11272432")
    assert (await _day_usage(db, day.id)).reserved == D("10.0000")
    assert (await _day_usage(db, alert.id)).reserved == D("10.0000")  # alert gauges stay honest


async def test_run_budget_reserves_on_its_run_row(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="200")
    run_budget = await make_budget(db, w.workspace.id, period="run", limit="5", action="stop_run")
    result = await _grant(db, w)
    assert isinstance(result, Granted) and result.lease.amount == D("0.5000")
    row = await db.get(RunBudgetUsage, (run_budget.id, w.run.id))
    assert row is not None and row.reserved == D("0.5000")


async def _spend(db: AsyncSession, w: World, amounts: dict[str, str]) -> None:
    """Pre-spend on blocking budgets: `amounts` maps a budget period to what was spent."""
    applicable = await applicable_budgets(
        db, workspace=w.workspace, agent=w.agent, run_id=w.run.id, at=utcnow()
    )
    keys = [a.key for a in applicable]
    await lock_usage(db, keys)
    await adjust_usage(
        db,
        {
            a.key: (D(amounts[a.budget.period]), D(0))
            for a in applicable
            if a.budget.period in amounts
        },
    )


async def test_a_lease_reports_the_tightest_remaining_budget(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="10")
    await make_budget(db, w.workspace.id, period="run", limit="2", action="stop_run")
    await _spend(db, w, {"day": "9", "run": "0.50"})
    result = await _grant(db, w)
    assert isinstance(result, Granted)
    assert result.remaining == D("1.00")  # the run budget's 1.50 vs the day's 1.00


async def test_without_a_blocking_budget_remaining_is_null(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, action="alert")
    result = await _grant(db, w)
    assert isinstance(result, Granted) and result.remaining is None


async def test_a_denied_lease_has_no_remaining(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="10")
    await _spend(db, w, {"day": "10"})
    result = await _grant(db, w)
    assert isinstance(result, Refused) and not hasattr(result, "remaining")


async def test_only_alert_budgets_give_an_unlimited_lease(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, action="alert")
    result = await _grant(db, w)
    assert isinstance(result, Granted) and result.lease.amount is None
    assert (await _day_usage(db, budget.id)).reserved == 0


async def test_otel_agents_never_block(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org(), connection="otel")
    await make_budget(db, w.workspace.id, action="pause")
    result = await _grant(db, w)
    assert isinstance(result, Granted) and result.lease.amount is None


async def test_exhausted_budget_refuses(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="200")
    first = await _grant(db, w)
    assert isinstance(first, Granted)
    usage = await _day_usage(db, budget.id)
    usage.spent = D("190")  # 190 spent + 10 reserved = the whole limit
    await db.flush()
    result = await _grant(db, w)
    assert isinstance(result, Refused)
    [(applicable, seen)] = result.exhausted
    assert applicable.budget.id == budget.id and seen.spent == D("190")


# --- releasing and expiring ---------------------------------------------------------


async def test_release_returns_the_reservation_once(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    granted = await _grant(db, w)
    assert isinstance(granted, Granted)
    lease = await get_open_lease(db, granted.lease.id, workspace_id=w.workspace.id)
    assert lease is not None
    assert await release_lease(db, lease, reason="released", now=utcnow())
    assert (await _day_usage(db, budget.id)).reserved == 0
    assert lease.release_reason == "released"
    assert not await release_lease(db, lease, reason="released", now=utcnow())
    assert await get_open_lease(db, lease.id, workspace_id=w.workspace.id) is None


async def test_release_after_the_budget_was_deleted(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    granted = await _grant(db, w)
    assert isinstance(granted, Granted)
    await db.delete(budget)
    await db.flush()
    lease = await get_open_lease(db, granted.lease.id, workspace_id=w.workspace.id)
    assert lease is not None
    assert await release_lease(db, lease, reason="run_ended", now=utcnow())


async def test_release_run_leases(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    other_run = await make_run(db, w.agent, status="running", started_at=utcnow())
    await _grant(db, w)
    await grant_lease(
        db, workspace=w.workspace, agent=w.agent, run_id=other_run.id, rate=w.rate, now=utcnow()
    )
    assert await release_run_leases(db, [w.run.id], reason="released", now=utcnow()) == 1
    assert (await _day_usage(db, budget.id)).reserved == D("10.0000")  # the other run's lease


async def test_a_dead_process_lease_expires_and_frees_a_full_lease(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    long_ago = utcnow() - timedelta(minutes=10)
    await _grant(db, w, now=long_ago)  # the process died holding this
    touched = await expire_leases(db, utcnow())
    assert touched == {w.workspace.id}
    assert (await _day_usage(db, budget.id)).reserved == 0
    fresh = await _grant(db, w)
    assert isinstance(fresh, Granted) and fresh.lease.amount == D("10.0000")


# --- spend the SDK reported but ingest hasn't settled -------------------------------


async def test_release_keeps_unsettled_spend_reserved_until_ingest_settles_it(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    granted = await _grant(db, w)
    assert isinstance(granted, Granted)
    lease = await get_open_lease(db, granted.lease.id, workspace_id=w.workspace.id)
    assert lease is not None
    await release_lease(
        db, lease, reason="renewed", now=utcnow(), rate=w.rate, reported_consumed_usd=D("0.05")
    )
    assert lease.held == D("4.4356")  # $0.05 at 88.712
    assert (await _day_usage(db, budget.id)).reserved == D("4.4356")
    deltas = await settle_lease_holds(db, {lease.id: D("4.4356")}, workspace_id=w.workspace.id)
    await adjust_usage(db, {key: (D(0), delta) for key, delta in deltas.items()})
    assert (await _day_usage(db, budget.id)).reserved == 0
    assert (lease.held, lease.settled) == (D(0), D("4.4356"))


async def test_fast_renewals_overshoot_by_at_most_one_call(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    """Every call costs more than the lease it ran on, and ingest never catches up."""
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.50")
    call_inr = D("0.1996")
    call_usd = local_to_usd(call_inr, w.rate)
    consumed = D(0)
    previous = None
    for _ in range(20):
        if previous is not None:
            open_lease = await get_open_lease(db, previous, workspace_id=w.workspace.id)
            assert open_lease is not None
            await release_lease(
                db,
                open_lease,
                reason="renewed",
                now=utcnow(),
                rate=w.rate,
                reported_consumed_usd=call_usd,
            )
        result = await _grant(db, w)
        if isinstance(result, Refused):
            break
        previous = result.lease.id
        consumed += call_inr  # the SDK makes one call on each lease
    else:
        raise AssertionError("the budget never refused")
    assert consumed <= D("0.50") + call_inr


async def test_holds_whose_spans_never_arrive_are_dropped(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id)
    granted = await _grant(db, w)
    assert isinstance(granted, Granted)
    lease = await get_open_lease(db, granted.lease.id, workspace_id=w.workspace.id)
    assert lease is not None
    await release_lease(
        db,
        lease,
        reason="run_ended",
        now=utcnow() - timedelta(minutes=20),
        rate=w.rate,
        reported_consumed_usd=D("0.05"),
    )
    assert await drop_stale_holds(db, utcnow()) == {w.workspace.id}
    assert (await _day_usage(db, budget.id)).reserved == 0


# --- batches lock usage rows once, in global order ----------------------------------


async def test_batch_release_adjusts_usage_once_in_one_call(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.policy import leases as leases_module

    w = await make_world(db, await make_org())
    shared = await make_budget(db, w.workspace.id)
    own = await make_budget(db, w.workspace.id, period="month", limit="1000", agent_id=w.agent.id)
    other_run = await make_run(db, w.agent, status="running", started_at=utcnow())
    long_ago = utcnow() - timedelta(minutes=10)
    await _grant(db, w, now=long_ago)
    await grant_lease(
        db, workspace=w.workspace, agent=w.agent, run_id=other_run.id, rate=w.rate, now=long_ago
    )
    assert (await _day_usage(db, shared.id)).reserved == D("20.0000")

    calls: list[dict[object, object]] = []
    real = leases_module.adjust_usage

    async def spy(db: AsyncSession, deltas: dict) -> dict:  # type: ignore[type-arg]
        calls.append(dict(deltas))
        return await real(db, deltas)

    leases_module.adjust_usage = spy  # type: ignore[assignment]
    try:
        assert await expire_leases(db, utcnow()) == {w.workspace.id}
    finally:
        leases_module.adjust_usage = real
    assert len(calls) == 1 and len(calls[0]) == 2  # both budgets' rows, merged across leases
    assert (await _day_usage(db, shared.id)).reserved == 0
    assert (await _day_usage(db, own.id)).reserved == 0
