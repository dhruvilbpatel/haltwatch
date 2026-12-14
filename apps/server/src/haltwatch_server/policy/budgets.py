"""Budget exhaustion, spend settlement and the period reset.

Exhaustion has two phases. on_exhausted opens (or finds) the incident inside the
transaction that holds the usage locks; apply_exhaustion runs the pause, kill or run stop
after that transaction commits, in its own transaction, locking agents first.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

import structlog
from sqlalchemy import DateTime, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.db.models import (
    Agent,
    Budget,
    BudgetUsage,
    Incident,
    IncidentEvent,
    Run,
    RunBudgetUsage,
    Workspace,
)
from haltwatch_server.fx.rates import Rate, effective_rate, usd_to_local
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.control import issue_command, lock_agents
from haltwatch_server.policy.incidents import add_event, open_incident, resolve_incident
from haltwatch_server.policy.leases import release_run_leases, settle_lease_holds
from haltwatch_server.policy.periods import Period, period_bounds
from haltwatch_server.policy.usage import (
    BLOCKING_ACTIONS,
    Applicable,
    Usage,
    UsageKey,
    adjust_usage,
    applicable_for,
    lock_usage,
    workspace_budgets,
)

log = structlog.get_logger(__name__)

PERIOD_LABEL = {"day": "Daily", "month": "Monthly", "run": "Run"}
ACTION_TAKEN = {
    "pause": "Paused the agent",
    "kill": "Killed the agent",
    "stop_run": "Stopped the run",
    "alert": "Alert only",
}
BudgetState = Literal["ok", "soft_alert", "exhausted"]


def describe_budget(budget: Budget, agent_name: str | None) -> str:
    owner = f"for {agent_name}" if agent_name else "for the workspace"
    return f"{PERIOD_LABEL[budget.period]} budget {owner}"


def amount(value: Decimal) -> str:
    """A money amount to two decimals, without the currency."""
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _money(value: Decimal, currency: str) -> str:
    return f"{amount(value)} {currency}"


async def _agent_of(db: AsyncSession, budget: Budget) -> Agent | None:
    return await db.get(Agent, budget.agent_id) if budget.agent_id is not None else None


def _effective_action(applicable: Applicable) -> str:
    """For OTel-only agents every budget behaves as `alert`.

    Agent budgets and run budgets belong to one agent, so `applicable.blocking` (computed
    from that agent's connection) decides. A workspace day or month budget keeps its action
    whoever crossed it: applying it acts only on SDK agents, and degrading it to an alert
    because an OTel agent's call happened to cross would leave the period's one incident
    alert-only for the SDK agents too."""
    budget = applicable.budget
    if budget.agent_id is None and budget.period != "run":
        return budget.action_on_exceed
    return budget.action_on_exceed if applicable.blocking else "alert"


def _details(
    applicable: Applicable, usage: Usage, rate: Rate | None, action: str, *, used: Decimal
) -> dict[str, Any]:
    budget = applicable.budget
    return {
        "budget_id": str(budget.id),
        "period": budget.period,
        "scope_agent_id": str(budget.agent_id) if budget.agent_id else None,
        "run_id": str(applicable.key.run_id) if applicable.key.run_id else None,
        "period_start": applicable.key.period_start.isoformat()
        if applicable.key.period_start
        else None,
        "period_end": applicable.period_end.isoformat() if applicable.period_end else None,
        "action": action,
        "limit": str(budget.limit_amount),
        # the amount the caller compared against the limit: settled spend, plus spend the SDK
        # reported but ingest hasn't settled when a lease refusal made the comparison
        "spent": str(used),
        "settled": str(usage.spent),
        "currency": budget.currency,
        "rate_per_usd": str(rate.per_usd) if rate else None,
        "rate_source": rate.source if rate else None,
        "agent_ids": [],  # filled in by apply_exhaustion with the agents it paused or killed
    }


async def on_exhausted(
    db: AsyncSession,
    applicable: Applicable,
    *,
    workspace: Workspace,
    usage: Usage,
    used: Decimal,
    rate: Rate | None,
    now: datetime,
) -> uuid.UUID:
    """Open the budget's incident for this period, or find it. Call apply_exhaustion with the
    returned ID after committing. `used` is the amount to show: settled spend, or settled plus
    reported-unsettled spend when a lease refusal compared that sum against the limit."""
    budget = applicable.budget
    agent = await _agent_of(db, budget)
    action = _effective_action(applicable)
    label = describe_budget(budget, agent.name if agent else None)
    summary = (
        f"{label} exhausted: {_money(used, budget.currency)} of "
        f"{_money(budget.limit_amount, budget.currency)}"
    )
    dedupe_key = f"budget:{budget.id}:{applicable.period_key}"

    async def _open() -> tuple[Incident, bool]:
        return await open_incident(
            db,
            workspace_id=workspace.id,
            type="budget_exceeded",
            severity="warning" if action == "alert" else "critical",
            summary=summary,
            details=_details(applicable, usage, rate, action, used=used),
            agent_id=budget.agent_id,
            run_id=applicable.key.run_id,
            dedupe_key=dedupe_key,
            action_taken=ACTION_TAKEN[action],
            now=now,
        )

    incident, created = await _open()
    if (
        not created
        and incident.status == "resolved"
        and incident.resolution == "manual"
        and action in BLOCKING_ACTIONS
    ):
        # An owner closed this period's incident by hand and the budget is exhausted again:
        # it keeps enforcing. Retire the old incident's key and open a fresh one. Only a
        # resolved incident is touched here, which nothing locks before usage rows.
        await db.execute(
            update(Incident)
            .where(
                Incident.id == incident.id,
                Incident.dedupe_key == dedupe_key,
                Incident.status == "resolved",
            )
            .values(dedupe_key=f"{dedupe_key}:{incident.id}")
        )
        incident, _ = await _open()
    return incident.id


async def open_soft_alert(
    db: AsyncSession,
    applicable: Applicable,
    *,
    workspace: Workspace,
    usage: Usage,
    rate: Rate | None,
    now: datetime,
) -> uuid.UUID | None:
    budget = applicable.budget
    agent = await _agent_of(db, budget)
    percent = (usage.spent * 100 / budget.limit_amount).quantize(Decimal("1"))
    summary = (
        f"{describe_budget(budget, agent.name if agent else None)} at {percent}%: "
        f"{_money(usage.spent, budget.currency)} of {_money(budget.limit_amount, budget.currency)}"
    )
    incident, created = await open_incident(
        db,
        workspace_id=workspace.id,
        type="budget_exceeded",
        severity="info",
        summary=summary,
        details=_details(applicable, usage, rate, "alert", used=usage.spent),
        agent_id=budget.agent_id,
        run_id=applicable.key.run_id,
        dedupe_key=f"budget_soft:{budget.id}:{applicable.period_key}",
        action_taken=ACTION_TAKEN["alert"],
        now=now,
    )
    return incident.id if created else None


@dataclass
class Applied:
    agent_ids: set[uuid.UUID] = field(default_factory=set)
    run_ids: set[uuid.UUID] = field(default_factory=set)


async def _lock_incident(db: AsyncSession, incident_id: uuid.UUID) -> Incident | None:
    """The incident row, locked and re-read. Taken right after the agent locks, so a
    concurrent period reset or manual resolve is seen before acting, and the `agent_ids`
    merge starts from the current `details`."""
    return await db.scalar(
        select(Incident)
        .where(Incident.id == incident_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


ACTION_NOTE = {
    "pause": "pause the agent",
    "kill": "kill the agent",
    "stop_run": "stop the run",
    "alert": "alert only",
}


async def _current_action(db: AsyncSession, incident: Incident) -> str | None:
    """What the incident's budget asks for now, by the rules on_exhausted used (an owner may
    have changed the action since the incident opened). None for incidents that aren't a
    budget exhaustion, or whose budget is gone."""
    if not (incident.dedupe_key or "").startswith("budget:"):
        return None
    budget_id = incident.details.get("budget_id")
    budget = (
        await db.get(Budget, uuid.UUID(budget_id), populate_existing=True) if budget_id else None
    )
    if budget is None:
        return None
    action = budget.action_on_exceed
    if action not in BLOCKING_ACTIONS or (budget.agent_id is None and budget.period != "run"):
        return action  # see _effective_action
    owner = budget.agent_id
    run_id = incident.details.get("run_id")
    if owner is None and run_id:  # a workspace run budget: the run's agent
        owner = await db.scalar(select(Run.agent_id).where(Run.id == uuid.UUID(run_id)))
    connection = (
        await db.scalar(select(Agent.connection).where(Agent.id == owner)) if owner else None
    )
    return action if connection == "sdk" else "alert"


async def _refresh_action(db: AsyncSession, incident: Incident, action: str, now: datetime) -> bool:
    """Bring a locked incident's action up to date with its budget. True if it changed."""
    if incident.details.get("action") == action:
        return False
    # A new dict, so the JSONB change is flushed.
    incident.details = incident.details | {"action": action}
    incident.severity = "warning" if action == "alert" else "critical"
    incident.action_taken = ACTION_TAKEN[action]
    await add_event(
        db,
        incident.id,
        kind="note",
        message=f"Budget action is now: {ACTION_NOTE[action]}",
        now=now,
    )
    await notify_changes(db, incident.workspace_id, [], [], incident_ids=[incident.id])
    return True


async def _stop_run(db: AsyncSession, incident: Incident, now: datetime) -> Applied:
    applied = Applied()
    run_id = uuid.UUID(incident.details["run_id"])
    owner = await db.scalar(select(Run.agent_id).where(Run.id == run_id))
    if owner is None:
        return applied
    await lock_agents(db, [owner])  # agents, then the incident, then runs: the lock order
    locked = await _lock_incident(db, incident.id)
    if locked is None or locked.status == "resolved":
        return applied
    await _refresh_action(db, locked, "stop_run", now)
    stopped = list(
        await db.scalars(
            update(Run)
            .where(Run.id == run_id, Run.status == "running")
            .values(status="stopped", ended_at=now, error_summary="Run budget exceeded")
            .returning(Run.id)
        )
    )
    if not stopped:
        return applied
    await release_run_leases(db, stopped, reason="released", now=now)
    organization_id = await db.scalar(
        select(Workspace.organization_id).where(Workspace.id == locked.workspace_id)
    )
    await record(
        db,
        action="run.stopped",
        actor_type="system",
        organization_id=organization_id,
        workspace_id=locked.workspace_id,
        target_type="run",
        target_id=str(run_id),
        details={
            "reason": "Run budget exceeded",
            "source": "system",
            "incident_id": str(locked.id),
        },
    )
    await add_event(
        db,
        locked.id,
        kind="action",
        message="Stopped the run",
        details={"run_id": str(run_id)},
        now=now,
    )
    await notify_changes(
        db, locked.workspace_id, [owner], stopped, incident_ids=[locked.id], budgets=True
    )
    applied.run_ids.update(stopped)
    return applied


async def apply_exhaustion(db: AsyncSession, incident_id: uuid.UUID, now: datetime) -> Applied:
    """Run the incident's action on whatever still needs it. Idempotent; never commits.

    Lock order: the target agents (by ID), then the incident row, then runs, leases and
    usage rows (inside issue_command and release_run_leases)."""
    applied = Applied()
    incident = await db.get(Incident, incident_id, populate_existing=True)
    if incident is None or incident.status == "resolved":
        return applied
    action = await _current_action(db, incident) or incident.details.get("action")
    if action == "stop_run":
        return await _stop_run(db, incident, now)
    if action not in ("pause", "kill"):
        if action is not None and action != incident.details.get("action"):
            locked = await _lock_incident(db, incident_id)
            if locked is not None and locked.status != "resolved":
                await _refresh_action(db, locked, action, now)
        return applied
    scope = incident.details.get("scope_agent_id")
    if scope:
        candidates = [uuid.UUID(scope)]
    else:
        wanted = ("active",) if action == "pause" else ("active", "paused")
        candidates = list(
            await db.scalars(
                select(Agent.id).where(
                    Agent.workspace_id == incident.workspace_id,
                    Agent.connection == "sdk",
                    Agent.status.in_(wanted),
                )
            )
        )
    agents = await lock_agents(db, candidates)  # every target first, in ID order
    locked = await _lock_incident(db, incident_id)
    if locked is None or locked.status == "resolved":  # resolved while we waited
        return applied
    changed_action = await _refresh_action(db, locked, action, now)
    acted_before = not changed_action and await db.scalar(
        select(func.count())
        .select_from(IncidentEvent)
        .where(IncidentEvent.incident_id == locked.id, IncidentEvent.kind == "action")
    )
    stopped_runs: list[uuid.UUID] = []
    for agent in agents:
        if agent.connection != "sdk":
            continue
        if action == "pause" and agent.status != "active":
            continue
        if action == "kill" and agent.status in ("killed", "archived"):
            continue
        message = None
        if acted_before:
            verb = "Paused" if action == "pause" else "Killed"
            message = f"{verb} {agent.name} again: budget still exhausted"
        result = await issue_command(
            db,
            agent,
            "pause" if action == "pause" else "kill",
            source="system",
            issued_by=None,
            reason=locked.summary,
            idempotency_key=None,
            now=now,
            incident_id=locked.id,
            cause="budget",
            incident_message=message,
            release_leases=False,
        )
        if result.changed:
            applied.agent_ids.add(agent.id)
            applied.run_ids.update(result.stopped_runs)
            stopped_runs.extend(result.stopped_runs)
    # Every target's runs are locked by now; release their leases in one batch, so leases and
    # usage rows are locked once, after all runs (the lock order).
    await release_run_leases(db, stopped_runs, reason="released", now=now)
    if applied.agent_ids:
        acted_on = set(locked.details.get("agent_ids") or [])
        acted_on.update(str(agent_id) for agent_id in applied.agent_ids)
        # A new dict, so the JSONB change is flushed.
        locked.details = locked.details | {"agent_ids": sorted(acted_on)}
        await db.flush()
    return applied


@dataclass(frozen=True)
class Spend:
    agent_id: uuid.UUID
    run_id: uuid.UUID
    start_time: datetime
    cost_usd: Decimal
    lease_id: uuid.UUID | None = None  # from the span's haltwatch.lease.id


@dataclass(frozen=True)
class SettleResult:
    incident_ids: list[uuid.UUID]
    settled: bool


async def _check_crossing(
    db: AsyncSession,
    applicable: Applicable,
    usage: Usage,
    *,
    workspace: Workspace,
    rate: Rate | None,
    now: datetime,
    exhausted: list[uuid.UUID],
) -> None:
    limit = applicable.budget.limit_amount
    if usage.spent >= limit:
        exhausted.append(
            await on_exhausted(
                db,
                applicable,
                workspace=workspace,
                usage=usage,
                used=usage.spent,
                rate=rate,
                now=now,
            )
        )
    elif usage.spent * 100 >= limit * applicable.budget.soft_alert_pct:
        await open_soft_alert(db, applicable, workspace=workspace, usage=usage, rate=rate, now=now)


async def settle_spend(
    db: AsyncSession, *, workspace_id: uuid.UUID, spends: list[Spend], now: datetime
) -> SettleResult:
    """Add real spend from inserted, priced model spans to the budgets they fall in."""
    spends = [s for s in spends if s.cost_usd > 0]
    if not spends:
        return SettleResult([], False)
    agent_ids = {s.agent_id for s in spends}
    budgets = await workspace_budgets(db, workspace_id, agent_ids)
    if not budgets:
        return SettleResult([], False)
    workspace = await db.get(Workspace, workspace_id)
    assert workspace is not None
    rate = await effective_rate(db, workspace)
    if rate is None:
        log.warning("budget_settlement_skipped", workspace_id=str(workspace_id), reason="no rate")
        return SettleResult([], False)
    agents = {
        a.id: a for a in await db.scalars(select(Agent).where(Agent.id.in_(sorted(agent_ids))))
    }
    totals: dict[UsageKey, Decimal] = defaultdict(Decimal)
    applicable_by_key: dict[UsageKey, Applicable] = {}
    for item in spends:
        for applicable in applicable_for(
            budgets,
            workspace=workspace,
            agent=agents[item.agent_id],
            run_id=item.run_id,
            at=item.start_time,
        ):
            totals[applicable.key] += item.cost_usd
            applicable_by_key.setdefault(applicable.key, applicable)
    if not totals:
        return SettleResult([], False)
    lease_costs: dict[uuid.UUID, Decimal] = defaultdict(Decimal)
    for item in spends:
        if item.lease_id is not None:
            lease_costs[item.lease_id] += usd_to_local(item.cost_usd, rate)
    # Leases before usage rows (the lock order); settled spend frees what the lease held.
    freed = await settle_lease_holds(db, dict(lease_costs), workspace_id=workspace_id)
    spent = {key: usd_to_local(cost, rate) for key, cost in totals.items()}
    await lock_usage(db, set(spent) | set(freed))
    updated = await adjust_usage(
        db,
        {
            key: (spent.get(key, Decimal(0)), freed.get(key, Decimal(0)))
            for key in set(spent) | set(freed)
        },
    )
    exhausted: list[uuid.UUID] = []
    for key in sorted(k for k in updated if k in spent):
        await _check_crossing(
            db,
            applicable_by_key[key],
            updated[key],
            workspace=workspace,
            rate=rate,
            now=now,
            exhausted=exhausted,
        )
    return SettleResult(exhausted, True)


async def check_limit_change(
    db: AsyncSession, budget: Budget, workspace: Workspace, now: datetime
) -> list[uuid.UUID]:
    """After an owner edits a limit: a limit at or below current spend exhausts at once."""
    rate = await effective_rate(db, workspace)
    exhausted: list[uuid.UUID] = []
    if budget.period == "run":
        rows = await db.execute(
            select(
                RunBudgetUsage.run_id,
                RunBudgetUsage.spent,
                RunBudgetUsage.reserved,
                Agent.connection,
            )
            .join(Run, Run.id == RunBudgetUsage.run_id)
            .join(Agent, Agent.id == Run.agent_id)
            .where(RunBudgetUsage.budget_id == budget.id, Run.status == "running")
            .order_by(RunBudgetUsage.run_id)
        )
        for run_id, spent, reserved, connection in rows:
            blocking = connection == "sdk" and budget.action_on_exceed in BLOCKING_ACTIONS
            applicable = Applicable(budget, UsageKey.for_run(budget.id, run_id), None, blocking)
            usage = Usage(spent, reserved)
            if spent >= budget.limit_amount:
                exhausted.append(
                    await on_exhausted(
                        db,
                        applicable,
                        workspace=workspace,
                        usage=usage,
                        used=usage.spent,
                        rate=rate,
                        now=now,
                    )
                )
        return exhausted
    period: Period = "day" if budget.period == "day" else "month"
    start, end = period_bounds(period, workspace.time_zone, now)
    row = await db.get(BudgetUsage, (budget.id, start))
    if row is not None and row.spent >= budget.limit_amount:
        agent = await _agent_of(db, budget)
        blocking = budget.action_on_exceed in BLOCKING_ACTIONS and (
            agent is None or agent.connection == "sdk"
        )
        applicable = Applicable(budget, UsageKey.for_period(budget.id, start), end, blocking)
        exhausted.append(
            await on_exhausted(
                db,
                applicable,
                workspace=workspace,
                usage=Usage(row.spent, row.reserved),
                used=row.spent,
                rate=rate,
                now=now,
            )
        )
    return exhausted


async def period_reset(db: AsyncSession, now: datetime, *, limit: int = 200) -> set[uuid.UUID]:
    """(1) Resume agents a budget paused once their incident's period is over,
    whatever the incident's state (an owner may have resolved it by hand); (2) resolve open
    budget incidents whose period is over. Kills, manual pauses and run-budget incidents
    (no period_end) are never touched. Lock order: agents, then incidents."""
    period_end = Incident.details["period_end"].astext.cast(DateTime(timezone=True))
    over = (
        Incident.type == "budget_exceeded",
        Incident.details["period_end"].astext.is_not(None),
        period_end <= now,
    )
    paused = list(
        await db.scalars(
            select(Agent.id)
            .join(Incident, Incident.id == Agent.status_incident_id)
            .where(Agent.status == "paused", Agent.status_cause == "budget", *over)
            .order_by(Agent.id)
            .limit(limit)
        )
    )
    agent_ids: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    incident_ids: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    agents = await lock_agents(db, paused)  # all of them first, in ID order
    if agents:
        ended = set(
            await db.scalars(
                select(Incident.id).where(
                    Incident.id.in_({a.status_incident_id for a in agents}), *over
                )
            )
        )
        for agent in agents:
            if (
                agent.status == "paused"
                and agent.status_cause == "budget"
                and agent.status_incident_id in ended
            ):
                await issue_command(
                    db,
                    agent,
                    "resume",
                    source="system",
                    issued_by=None,
                    reason="Budget period reset",
                    idempotency_key=None,
                    now=now,
                )
                agent_ids[agent.workspace_id].add(agent.id)
    incidents = list(
        await db.scalars(
            select(Incident)
            .where(Incident.status != "resolved", *over)
            .order_by(Incident.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    )
    for incident in incidents:
        await resolve_incident(db, incident, resolution="period_reset", now=now)
        incident_ids[incident.workspace_id].add(incident.id)
    touched = set(agent_ids) | set(incident_ids)
    for workspace_id in sorted(touched):  # one live signal per workspace
        await notify_changes(
            db,
            workspace_id,
            agent_ids[workspace_id],
            [],
            incident_ids=incident_ids[workspace_id],
            budgets=True,
        )
    return touched


@dataclass(frozen=True)
class BudgetSnapshot:
    spent: Decimal | None
    reserved: Decimal | None
    percent: Decimal | None
    period_start: datetime | None
    period_end: datetime | None
    state: BudgetState


async def budget_snapshot(
    db: AsyncSession, budget: Budget, workspace: Workspace, now: datetime
) -> BudgetSnapshot:
    """The current period's numbers. Run budgets have no single current period."""
    if budget.period == "run":
        return BudgetSnapshot(None, None, None, None, None, "ok")
    period: Period = "day" if budget.period == "day" else "month"
    start, end = period_bounds(period, workspace.time_zone, now)
    row = await db.get(BudgetUsage, (budget.id, start))
    spent = row.spent if row is not None else Decimal(0)
    reserved = row.reserved if row is not None else Decimal(0)
    percent = (spent * 100 / budget.limit_amount).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    state: BudgetState = "ok"
    if spent >= budget.limit_amount:
        state = "exhausted"
    elif spent * 100 >= budget.limit_amount * budget.soft_alert_pct:
        state = "soft_alert"
    return BudgetSnapshot(spent, reserved, percent, start, end, state)
