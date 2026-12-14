"""Leases: money an SDK process may spend locally, reserved on every applicable budget
. Real spend arrives through ingest (policy.budgets.settle_spend)."""

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent, BudgetLease, BudgetLeaseItem, Workspace
from haltwatch_server.fx.rates import Rate, local_to_usd, market_rate, usd_to_local
from haltwatch_server.policy.usage import (
    Applicable,
    Usage,
    UsageKey,
    adjust_usage,
    applicable_budgets,
    lock_usage,
)

LEASE_TTL = timedelta(minutes=5)
HOLD_TTL = timedelta(minutes=10)  # reported spend whose spans never arrived stops counting
SLICE = Decimal("0.10")  # a lease is 10% of what's left...
FLOOR = Decimal("0.01")  # ...but at least 1% of the limit, so leases near the end aren't tiny
QUANTUM = Decimal("0.0001")
DEFAULT_CAP_INR = Decimal("10")
FALLBACK_INR_PER_USD = Decimal("83")
ReleaseReason = Literal["released", "renewed", "expired", "run_ended"]


@dataclass(frozen=True)
class Granted:
    lease: BudgetLease
    applicable: list[Applicable]
    remaining: Decimal | None  # tightest blocking budget before this lease; None if none


@dataclass(frozen=True)
class Refused:
    exhausted: list[tuple[Applicable, Usage]]
    applicable: list[Applicable]


def lease_amount(limits: list[tuple[Decimal, Decimal]], cap: Decimal) -> Decimal | None:
    """`limits` holds (limit, remaining) for each blocking budget, remaining > 0.
    None means unlimited (no blocking budget)."""
    if not limits:
        return None
    amount = min(min(rem, max(rem * SLICE, limit * FLOOR)) for limit, rem in limits)
    return min(amount, cap).quantize(QUANTUM, rounding=ROUND_DOWN)


async def default_lease_cap(db: AsyncSession, rate: Rate) -> Decimal:
    """₹10, in the workspace currency."""
    if rate.currency == "INR":
        return DEFAULT_CAP_INR
    inr = await market_rate(db, "INR")
    inr_per_usd = inr.per_usd if inr is not None else FALLBACK_INR_PER_USD
    cap = (DEFAULT_CAP_INR / inr_per_usd * rate.per_usd).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return max(cap, Decimal("0.01"))


async def effective_lease_cap(db: AsyncSession, workspace: Workspace, rate: Rate) -> Decimal:
    if workspace.lease_cap is not None:
        return workspace.lease_cap
    return await default_lease_cap(db, rate)


async def grant_lease(
    db: AsyncSession,
    *,
    workspace: Workspace,
    agent: Agent,
    run_id: uuid.UUID,
    rate: Rate,
    now: datetime,
) -> Granted | Refused:
    applicable = await applicable_budgets(
        db, workspace=workspace, agent=agent, run_id=run_id, at=now
    )
    usage = await lock_usage(db, [a.key for a in applicable])
    blocking = [a for a in applicable if a.blocking]
    remaining = {
        a.key: a.budget.limit_amount - usage[a.key].spent - usage[a.key].reserved for a in blocking
    }
    exhausted = [(a, usage[a.key]) for a in blocking if remaining[a.key] <= 0]
    if exhausted:
        return Refused(exhausted=exhausted, applicable=applicable)
    cap = await effective_lease_cap(db, workspace, rate)
    amount = lease_amount([(a.budget.limit_amount, remaining[a.key]) for a in blocking], cap)
    if amount is not None and amount <= 0:  # less than 0.0001 left somewhere
        tightest = min(blocking, key=lambda a: remaining[a.key])
        return Refused(exhausted=[(tightest, usage[tightest.key])], applicable=applicable)
    lease = BudgetLease(
        workspace_id=workspace.id,
        agent_id=agent.id,
        run_id=run_id,
        amount=amount,
        amount_usd=local_to_usd(amount, rate) if amount is not None else None,
        held=amount if amount is not None else Decimal(0),
        granted_at=now,
        expires_at=now + LEASE_TTL,
    )
    db.add(lease)
    await db.flush()
    if amount is not None and applicable:
        db.add_all(
            BudgetLeaseItem(
                lease_id=lease.id,
                budget_id=a.budget.id,
                period_start=a.key.period_start,
                run_id=a.key.run_id,
                amount=amount,
            )
            for a in applicable
        )
        await db.flush()
        await adjust_usage(db, {a.key: (Decimal(0), amount) for a in applicable})
    left = min(remaining.values()) if remaining else None
    return Granted(lease=lease, applicable=applicable, remaining=left)


async def get_open_lease(
    db: AsyncSession, lease_id: uuid.UUID, *, workspace_id: uuid.UUID
) -> BudgetLease | None:
    """The unreleased lease, locked; None if it is released or belongs elsewhere."""
    return await db.scalar(
        select(BudgetLease)
        .where(
            BudgetLease.id == lease_id,
            BudgetLease.workspace_id == workspace_id,
            BudgetLease.released_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _item_key(item: BudgetLeaseItem) -> UsageKey:
    if item.run_id is not None:
        return UsageKey.for_run(item.budget_id, item.run_id)
    assert item.period_start is not None
    return UsageKey.for_period(item.budget_id, item.period_start)


async def _items(db: AsyncSession, lease_id: uuid.UUID) -> list[BudgetLeaseItem]:
    return list(
        await db.scalars(select(BudgetLeaseItem).where(BudgetLeaseItem.lease_id == lease_id))
    )


async def release_lease(
    db: AsyncSession,
    lease: BudgetLease,
    *,
    reason: ReleaseReason,
    now: datetime,
    rate: Rate | None = None,
    reported_consumed_usd: Decimal | None = None,
) -> bool:
    """Give back what the lease no longer needs. The caller holds the lease row's lock
    (get_open_lease, or a FOR UPDATE select). False if it was already released.

    What the SDK reports it spent, minus what ingest already settled, stays reserved (as
    `held`) until the spans arrive: without that, a renewal would free money that was already
    spent and a fast agent could overshoot by many calls before ingest catches up."""
    deltas = await _release(
        db, lease, reason=reason, now=now, rate=rate, reported_consumed_usd=reported_consumed_usd
    )
    if deltas is None:
        return False
    if deltas:
        await adjust_usage(db, deltas)
    await db.flush()
    return True


async def _release(
    db: AsyncSession,
    lease: BudgetLease,
    *,
    reason: ReleaseReason,
    now: datetime,
    rate: Rate | None = None,
    reported_consumed_usd: Decimal | None = None,
) -> dict[UsageKey, tuple[Decimal, Decimal]] | None:
    """Mark the lease released and return the `reserved` deltas it implies, without touching
    usage rows, so batches can merge them and lock every row once, in global order. None if
    it was already released."""
    if lease.released_at is not None:
        return None
    unsettled = Decimal(0)
    if reported_consumed_usd is not None and rate is not None and lease.amount is not None:
        unsettled = max(usd_to_local(reported_consumed_usd, rate) - lease.settled, Decimal(0))
    items = await _items(db, lease.id)
    delta = unsettled - lease.held
    deltas: dict[UsageKey, tuple[Decimal, Decimal]] = {}
    if items and delta != 0:
        deltas = {_item_key(i): (Decimal(0), delta) for i in items}
    lease.held = unsettled if items else Decimal(0)
    lease.released_at = now
    lease.release_reason = reason
    lease.reported_consumed_usd = reported_consumed_usd
    return deltas


def _merge(
    into: dict[UsageKey, tuple[Decimal, Decimal]], more: dict[UsageKey, tuple[Decimal, Decimal]]
) -> None:
    for key, (spent, reserved) in more.items():
        old_spent, old_reserved = into.get(key, (Decimal(0), Decimal(0)))
        into[key] = (old_spent + spent, old_reserved + reserved)


async def _release_batch(
    db: AsyncSession, leases: list[BudgetLease], *, reason: ReleaseReason, now: datetime
) -> None:
    """Release locked leases, adjusting all their usage rows in one call (global lock order)."""
    merged: dict[UsageKey, tuple[Decimal, Decimal]] = {}
    for lease in leases:
        deltas = await _release(db, lease, reason=reason, now=now)
        if deltas:
            _merge(merged, deltas)
    if merged:
        await adjust_usage(db, merged)
    await db.flush()


async def release_run_leases(
    db: AsyncSession, run_ids: Iterable[uuid.UUID], *, reason: ReleaseReason, now: datetime
) -> int:
    ids = sorted(set(run_ids))
    if not ids:
        return 0
    leases = list(
        await db.scalars(
            select(BudgetLease)
            .where(BudgetLease.run_id.in_(ids), BudgetLease.released_at.is_(None))
            .order_by(BudgetLease.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    await _release_batch(db, leases, reason=reason, now=now)
    return len(leases)


async def expire_leases(db: AsyncSession, now: datetime, *, limit: int = 500) -> set[uuid.UUID]:
    """Release leases past their expiry (a process that died holding one). Returns the
    workspaces touched, for live signals."""
    leases = list(
        await db.scalars(
            select(BudgetLease)
            .where(BudgetLease.released_at.is_(None), BudgetLease.expires_at < now)
            .order_by(BudgetLease.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    )
    await _release_batch(db, leases, reason="expired", now=now)
    return {lease.workspace_id for lease in leases}


async def drop_stale_holds(db: AsyncSession, now: datetime, *, limit: int = 500) -> set[uuid.UUID]:
    """Released leases still holding reported spend after HOLD_TTL: the spans were lost (the
    process died before exporting them). Stop reserving it."""
    leases = list(
        await db.scalars(
            select(BudgetLease)
            .where(
                BudgetLease.released_at.is_not(None),
                BudgetLease.released_at < now - HOLD_TTL,
                BudgetLease.held > 0,
            )
            .order_by(BudgetLease.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    )
    merged: dict[UsageKey, tuple[Decimal, Decimal]] = {}
    for lease in leases:
        items = await _items(db, lease.id)
        _merge(merged, {_item_key(i): (Decimal(0), -lease.held) for i in items})
        lease.held = Decimal(0)
    if merged:
        await adjust_usage(db, merged)
    await db.flush()
    return {lease.workspace_id for lease in leases}


async def settle_lease_holds(
    db: AsyncSession, costs: dict[uuid.UUID, Decimal], *, workspace_id: uuid.UUID
) -> dict[UsageKey, Decimal]:
    """Spend ingest just settled, per lease (workspace currency). Locks those leases (lock
    order: leases before usage rows) and returns how much `reserved` each usage row should
    drop by (negative deltas); the caller applies them with the spend in one adjust_usage."""
    deltas: dict[UsageKey, Decimal] = defaultdict(Decimal)
    if not costs:
        return deltas
    leases = list(
        await db.scalars(
            select(BudgetLease)
            .where(BudgetLease.id.in_(sorted(costs)), BudgetLease.workspace_id == workspace_id)
            .order_by(BudgetLease.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    for lease in leases:
        cost = costs[lease.id]
        freed = min(lease.held, cost)
        lease.held -= freed
        lease.settled += cost
        if freed:
            for item in await _items(db, lease.id):
                deltas[_item_key(item)] -= freed
    await db.flush()
    return deltas
