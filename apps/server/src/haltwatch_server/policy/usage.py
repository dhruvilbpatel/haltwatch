"""Which budgets apply to a call, and locking and changing their usage rows.

Every path that changes usage rows goes through lock_usage/adjust_usage, which work in one
order: run-budget rows by budget, then period rows by (budget, period start).
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent, Budget, BudgetUsage, RunBudgetUsage, Workspace
from haltwatch_server.policy.periods import Period, period_bounds

BLOCKING_ACTIONS = frozenset({"pause", "kill", "stop_run"})


@dataclass(frozen=True, order=True)
class UsageKey:
    rank: int  # 0: a run budget's row, 1: a day or month row. Sorting gives the lock order.
    budget_id: uuid.UUID
    period_start: datetime | None
    run_id: uuid.UUID | None

    @staticmethod
    def for_run(budget_id: uuid.UUID, run_id: uuid.UUID) -> "UsageKey":
        return UsageKey(0, budget_id, None, run_id)

    @staticmethod
    def for_period(budget_id: uuid.UUID, start: datetime) -> "UsageKey":
        return UsageKey(1, budget_id, start, None)


@dataclass(frozen=True)
class Applicable:
    budget: Budget
    key: UsageKey
    period_end: datetime | None
    blocking: bool  # refuses leases for this agent (pause, kill, stop_run on an SDK agent)

    @property
    def period_key(self) -> str:
        if self.key.run_id is not None:
            return str(self.key.run_id)
        assert self.key.period_start is not None
        return self.key.period_start.isoformat()


@dataclass(frozen=True)
class Usage:
    spent: Decimal
    reserved: Decimal


async def workspace_budgets(
    db: AsyncSession, workspace_id: uuid.UUID, agent_ids: Iterable[uuid.UUID]
) -> list[Budget]:
    """The workspace's own budgets plus those of the given agents."""
    ids = list(agent_ids)
    stmt = select(Budget).where(
        Budget.workspace_id == workspace_id,
        or_(Budget.agent_id.is_(None), Budget.agent_id.in_(ids)),
    )
    return list(await db.scalars(stmt.order_by(Budget.id)))


def applicable_for(
    budgets: Iterable[Budget],
    *,
    workspace: Workspace,
    agent: Agent,
    run_id: uuid.UUID,
    at: datetime,
) -> list[Applicable]:
    out: list[Applicable] = []
    for budget in budgets:
        if budget.agent_id is not None and budget.agent_id != agent.id:
            continue
        blocking = agent.connection == "sdk" and budget.action_on_exceed in BLOCKING_ACTIONS
        if budget.period == "run":
            out.append(Applicable(budget, UsageKey.for_run(budget.id, run_id), None, blocking))
            continue
        period: Period = "day" if budget.period == "day" else "month"
        start, end = period_bounds(period, workspace.time_zone, at)
        out.append(Applicable(budget, UsageKey.for_period(budget.id, start), end, blocking))
    return sorted(out, key=lambda a: a.key)


async def applicable_budgets(
    db: AsyncSession, *, workspace: Workspace, agent: Agent, run_id: uuid.UUID, at: datetime
) -> list[Applicable]:
    budgets = await workspace_budgets(db, workspace.id, [agent.id])
    return applicable_for(budgets, workspace=workspace, agent=agent, run_id=run_id, at=at)


async def lock_usage(db: AsyncSession, keys: Iterable[UsageKey]) -> dict[UsageKey, Usage]:
    """Create missing rows, then lock every row, in lock order. Returns current values."""
    ordered = sorted(set(keys))
    out: dict[UsageKey, Usage] = {}
    for key in ordered:
        if key.run_id is not None:
            await db.execute(
                insert(RunBudgetUsage)
                .values(budget_id=key.budget_id, run_id=key.run_id)
                .on_conflict_do_nothing()
            )
            row = (
                await db.execute(
                    select(RunBudgetUsage.spent, RunBudgetUsage.reserved)
                    .where(
                        RunBudgetUsage.budget_id == key.budget_id,
                        RunBudgetUsage.run_id == key.run_id,
                    )
                    .with_for_update()
                )
            ).one()
        else:
            await db.execute(
                insert(BudgetUsage)
                .values(budget_id=key.budget_id, period_start=key.period_start)
                .on_conflict_do_nothing()
            )
            row = (
                await db.execute(
                    select(BudgetUsage.spent, BudgetUsage.reserved)
                    .where(
                        BudgetUsage.budget_id == key.budget_id,
                        BudgetUsage.period_start == key.period_start,
                    )
                    .with_for_update()
                )
            ).one()
        out[key] = Usage(spent=row[0], reserved=row[1])
    return out


async def adjust_usage(
    db: AsyncSession, deltas: dict[UsageKey, tuple[Decimal, Decimal]]
) -> dict[UsageKey, Usage]:
    """Add (spent, reserved) deltas, in lock order. Rows that no longer exist (a deleted
    budget) are skipped. `reserved` never goes below zero."""
    out: dict[UsageKey, Usage] = {}
    for key in sorted(deltas):
        spent_delta, reserved_delta = deltas[key]
        if key.run_id is not None:
            run_stmt = (
                update(RunBudgetUsage)
                .where(
                    RunBudgetUsage.budget_id == key.budget_id,
                    RunBudgetUsage.run_id == key.run_id,
                )
                .values(
                    spent=RunBudgetUsage.spent + spent_delta,
                    reserved=func.greatest(RunBudgetUsage.reserved + reserved_delta, 0),
                )
                .returning(RunBudgetUsage.spent, RunBudgetUsage.reserved)
            )
            row = (await db.execute(run_stmt)).one_or_none()
        else:
            period_stmt = (
                update(BudgetUsage)
                .where(
                    BudgetUsage.budget_id == key.budget_id,
                    BudgetUsage.period_start == key.period_start,
                )
                .values(
                    spent=BudgetUsage.spent + spent_delta,
                    reserved=func.greatest(BudgetUsage.reserved + reserved_delta, 0),
                )
                .returning(BudgetUsage.spent, BudgetUsage.reserved)
            )
            row = (await db.execute(period_stmt)).one_or_none()
        if row is not None:
            out[key] = Usage(spent=row[0], reserved=row[1])
    return out
