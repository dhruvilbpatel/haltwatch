"""Budgets: list with current usage, create, edit and delete. Owners write."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Budget
from haltwatch_server.db.scoped import (
    WorkspaceAccess,
    get_agent,
    get_budget,
    get_workspace_for_user,
    select_budgets,
)
from haltwatch_server.errors import ConflictError, InvalidInputError
from haltwatch_server.fx.rates import effective_rate
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.budgets import apply_exhaustion, budget_snapshot, check_limit_change

router = APIRouter(prefix="/api/workspaces/{workspace_id}/budgets", tags=["budgets"])

Period = Literal["run", "day", "month"]
Action = Literal["pause", "kill", "alert", "stop_run"]
Amount = Annotated[Decimal, Field(gt=0, le=Decimal("999999999999.99"), decimal_places=2)]
SoftPct = Annotated[int, Field(ge=1, le=100)]
VALID_ACTIONS: dict[str, frozenset[str]] = {
    "run": frozenset({"stop_run", "alert"}),
    "day": frozenset({"pause", "kill", "alert"}),
    "month": frozenset({"pause", "kill", "alert"}),
}
PERIOD_WORD = {"run": "run", "day": "daily", "month": "monthly"}
CENT = Decimal("0.01")  # store what the column holds, so responses echo "200.00"


class BudgetCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: uuid.UUID | None = None
    period: Period
    limit: Amount
    soft_alert_pct: SoftPct = 80
    action_on_exceed: Action


class BudgetUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: Amount | None = None
    soft_alert_pct: SoftPct | None = None
    action_on_exceed: Action | None = None


class BudgetScope(BaseModel):
    kind: Literal["workspace", "agent"]
    agent_id: uuid.UUID | None
    agent_name: str | None
    agent_connection: str | None


class BudgetOut(BaseModel):
    id: uuid.UUID
    scope: BudgetScope
    period: str
    limit: Decimal
    currency: str
    soft_alert_pct: int
    action_on_exceed: str
    spent: Decimal | None
    reserved: Decimal | None
    percent: Decimal | None
    period_start: datetime | None
    period_end: datetime | None
    state: Literal["ok", "soft_alert", "exhausted"]
    created_at: datetime


def _check_pair(period: str, action: str) -> None:
    if action not in VALID_ACTIONS[period]:
        allowed = ", ".join(sorted(VALID_ACTIONS[period]))
        raise InvalidInputError(f"A {period} budget can only use: {allowed}")


async def _out(db: AsyncSession, access: WorkspaceAccess, budget: Budget) -> BudgetOut:
    agent = await db.get(Agent, budget.agent_id) if budget.agent_id else None
    snap = await budget_snapshot(db, budget, access.workspace, utcnow())
    return BudgetOut(
        id=budget.id,
        scope=BudgetScope(
            kind="agent" if agent else "workspace",
            agent_id=agent.id if agent else None,
            agent_name=agent.name if agent else None,
            agent_connection=agent.connection if agent else None,
        ),
        period=budget.period,
        limit=budget.limit_amount,
        currency=budget.currency,
        soft_alert_pct=budget.soft_alert_pct,
        action_on_exceed=budget.action_on_exceed,
        spent=snap.spent,
        reserved=snap.reserved,
        percent=snap.percent,
        period_start=snap.period_start,
        period_end=snap.period_end,
        state=snap.state,
        created_at=budget.created_at,
    )


def _fields(budget: Budget) -> dict[str, str | int]:
    return {
        "limit": str(budget.limit_amount),
        "soft_alert_pct": budget.soft_alert_pct,
        "action_on_exceed": budget.action_on_exceed,
    }


async def _audit(
    db: AsyncSession,
    access: WorkspaceAccess,
    current: AuthUser,
    request: Request,
    action: str,
    budget: Budget,
    details: dict[str, Any],
) -> None:
    await record(
        db,
        action=action,
        actor_type="user",
        actor_id=current.user.id,
        organization_id=access.workspace.organization_id,
        workspace_id=access.workspace.id,
        target_type="budget",
        target_id=str(budget.id),
        ip=client_ip(request),
        details=details,
    )


@router.get("")
async def list_budgets(
    workspace_id: uuid.UUID, current: AuthUser, db: DbSession
) -> list[BudgetOut]:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    budgets = list(await db.scalars(select_budgets(access)))
    out = [await _out(db, access, b) for b in budgets]
    return sorted(
        out,
        key=lambda b: (b.scope.kind != "workspace", b.scope.agent_name or "", b.period),
    )


@router.post("", status_code=201)
async def create_budget(
    workspace_id: uuid.UUID, body: BudgetCreate, current: AuthUser, request: Request, db: DbSession
) -> BudgetOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    _check_pair(body.period, body.action_on_exceed)
    if body.agent_id is not None:
        await get_agent(db, access, body.agent_id)
    if await effective_rate(db, access.workspace) is None:
        raise ConflictError(
            f"Haltwatch has no exchange rate for {access.workspace.currency}. "
            "Set one in Settings → Control first."
        )
    duplicate = await db.scalar(
        select_budgets(access).where(
            Budget.agent_id.is_(None)
            if body.agent_id is None
            else Budget.agent_id == body.agent_id,
            Budget.period == body.period,
        )
    )
    scope = "This agent" if body.agent_id else "This workspace"
    if duplicate is not None:
        raise ConflictError(f"{scope} already has a {PERIOD_WORD[body.period]} budget")
    budget = Budget(
        workspace_id=access.workspace.id,
        agent_id=body.agent_id,
        period=body.period,
        limit_amount=body.limit.quantize(CENT),
        currency=access.workspace.currency,
        soft_alert_pct=body.soft_alert_pct,
        action_on_exceed=body.action_on_exceed,
    )
    db.add(budget)
    try:
        await db.flush()
    except IntegrityError as exc:  # a concurrent create won
        raise ConflictError(f"{scope} already has a {PERIOD_WORD[body.period]} budget") from exc
    await _audit(db, access, current, request, "budget.created", budget, _fields(budget))
    await notify_changes(db, access.workspace.id, [], [], budgets=True)
    await db.commit()
    return await _out(db, access, budget)


@router.patch("/{budget_id}")
async def update_budget(
    workspace_id: uuid.UUID,
    budget_id: uuid.UUID,
    body: BudgetUpdate,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> BudgetOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    budget = await get_budget(db, access, budget_id)
    old = _fields(budget)
    if body.action_on_exceed is not None:
        _check_pair(budget.period, body.action_on_exceed)
        budget.action_on_exceed = body.action_on_exceed
    if body.limit is not None:
        budget.limit_amount = body.limit.quantize(CENT)
    if body.soft_alert_pct is not None:
        budget.soft_alert_pct = body.soft_alert_pct
    new = _fields(budget)
    limit_changed = new["limit"] != old["limit"]
    if new == old:
        return await _out(db, access, budget)
    await db.flush()
    await _audit(db, access, current, request, "budget.updated", budget, {"old": old, "new": new})
    now = utcnow()
    # Spec 5.6: only saving a limit can exhaust a budget; other edits never re-trigger it.
    incident_ids = (
        await check_limit_change(db, budget, access.workspace, now) if limit_changed else []
    )
    await notify_changes(db, access.workspace.id, [], [], incident_ids=incident_ids, budgets=True)
    await db.commit()
    for incident_id in incident_ids:
        await apply_exhaustion(db, incident_id, now)
        await db.commit()
    return await _out(db, access, budget)


@router.delete("/{budget_id}", status_code=204)
async def delete_budget(
    workspace_id: uuid.UUID,
    budget_id: uuid.UUID,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> Response:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    budget = await get_budget(db, access, budget_id)
    await _audit(db, access, current, request, "budget.deleted", budget, _fields(budget))
    await db.delete(budget)
    await notify_changes(db, access.workspace.id, [], [], budgets=True)
    await db.commit()
    return Response(status_code=204)
