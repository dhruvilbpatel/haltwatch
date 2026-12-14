"""The control API agents call: leases, releases and the control poll."""

import json
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal, cast

import structlog
from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, StringConstraints, field_validator
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.agent import TraceId, check_approval_rate, check_control_rate
from haltwatch_server.api.deps import DbSession
from haltwatch_server.auth.deps import AgentKey
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Workspace
from haltwatch_server.detection.heartbeat import record_heartbeat
from haltwatch_server.errors import NotFoundError
from haltwatch_server.fx.rates import Rate, effective_rate, local_to_usd
from haltwatch_server.ingest.agents import get_agent_in_workspace, touch_agents
from haltwatch_server.ingest.runs import upsert_run_status
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.approvals import Answer, CallIn, approval_status, request_approval
from haltwatch_server.policy.budgets import apply_exhaustion, on_exhausted
from haltwatch_server.policy.control import (
    ControlState,
    acknowledge_commands,
    control_state,
    lock_agents,
)
from haltwatch_server.policy.leases import Refused, get_open_lease, grant_lease, release_lease
from haltwatch_server.policy.rules import list_rules
from haltwatch_server.pricing.lookup import PriceBook, PriceCache

router = APIRouter(prefix="/v1", tags=["control"])
log = structlog.get_logger(__name__)
# A lease writes the agent's last_seen_at only when it is older than this (spec R2).
LEASE_TOUCH_INTERVAL = timedelta(seconds=5)

STATEMENT_TIMEOUT = "2s"
ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Usd = Annotated[Decimal, Field(ge=0, le=1_000_000)]


class LeaseRequest(BaseModel):
    agent_id: uuid.UUID
    trace_id: TraceId
    release_lease_id: uuid.UUID | None = None
    reported_consumed_usd: Usd | None = None
    models: Annotated[list[ModelName], Field(max_length=20)] = []


class ReleaseRequest(BaseModel):
    lease_id: uuid.UUID
    reported_consumed_usd: Usd | None = None
    reason: Literal["run_ended"] = "run_ended"


class ControlRequest(BaseModel):
    agent_id: uuid.UUID
    ack: uuid.UUID | None = None
    shutdown: bool = False  # the SDK's last poll before a clean exit


class ControlOut(BaseModel):
    status: str
    cause: str | None
    reason: str | None
    failure_mode: str
    latest_command_id: uuid.UUID | None
    poll_s: int
    rules_version: int

    @classmethod
    def of(cls, state: ControlState) -> "ControlOut":
        data = state.as_dict()
        return cls(**data)


class PriceOut(BaseModel):
    input_per_mtok_usd: Decimal
    output_per_mtok_usd: Decimal
    cached_input_per_mtok_usd: Decimal | None
    cache_write_input_per_mtok_usd: Decimal | None


class BudgetRef(BaseModel):
    id: uuid.UUID
    period: str
    scope: Literal["workspace", "agent"]
    limit: Decimal
    spent: Decimal = Field(
        description="Settled spend plus spend the SDK reported that ingest hasn't settled yet."
    )
    currency: str


class LeaseOut(BaseModel):
    verdict: Literal["allow", "deny"]
    reason: Literal["budget_exceeded", "paused", "killed", "run_stopped"] | None = None
    lease_id: uuid.UUID | None = None
    amount: Decimal | None = None
    currency: str
    amount_usd: Decimal | None = None
    remaining: Decimal | None = None
    remaining_usd: Decimal | None = None
    expires_at: datetime | None = None
    prices: dict[str, PriceOut] = {}
    budget: BudgetRef | None = None
    control: ControlOut


class ReleaseOut(BaseModel):
    released: bool


async def _begin(db: AsyncSession) -> None:
    await db.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))


async def _locked_agent(db: AsyncSession, workspace_id: uuid.UUID, agent_id: uuid.UUID) -> Agent:
    """The lease path's agent, found and locked in one statement. FOR NO KEY UPDATE still
    serialises it with every other writer of the agent (they take FOR UPDATE), but not with
    inserts that only reference it (runs, spans, leases), which take FOR KEY SHARE."""
    agent = await db.scalar(
        select(Agent)
        .where(Agent.id == agent_id, Agent.workspace_id == workspace_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if agent is None:
        raise NotFoundError("Agent not found")
    return agent


async def _agent(db: AsyncSession, workspace_id: uuid.UUID, agent_id: uuid.UUID) -> Agent:
    agent = await get_agent_in_workspace(db, workspace_id, agent_id)
    if agent is None:
        raise NotFoundError("Agent not found")
    return agent


def _prices(
    book: PriceBook, models: list[str], workspace_id: uuid.UUID, now: datetime
) -> dict[str, PriceOut]:
    out: dict[str, PriceOut] = {}
    for model in sorted(set(models)):
        price = book.find(model, provider=None, workspace_id=workspace_id, at=now)
        if price is not None:
            out[model] = PriceOut(
                input_per_mtok_usd=price.input_per_mtok,
                output_per_mtok_usd=price.output_per_mtok,
                cached_input_per_mtok_usd=price.cached_input_per_mtok,
                cache_write_input_per_mtok_usd=price.cache_write_input_per_mtok,
            )
    return out


async def handle_lease(
    db: AsyncSession, *, workspace: Workspace, body: LeaseRequest, book: PriceBook, now: datetime
) -> LeaseOut:
    """Grant or refuse a lease. Commits: once for the grant or the incident, then once per
    exhaustion applied."""
    await _begin(db)
    # Lock order: agent, run (the upsert), the old lease, then usage rows (grant_lease).
    agent = await _locked_agent(db, workspace.id, body.agent_id)
    if agent.last_seen_at is None or now - agent.last_seen_at >= LEASE_TOUCH_INTERVAL:
        await touch_agents(db, [agent.id], now)  # a fresh one is a write saved (spec R2)
    run_id, run_status = await upsert_run_status(
        db, agent_id=agent.id, workspace_id=workspace.id, trace_id=body.trace_id, started_at=now
    )
    # Budgets can't be created without a rate (api/budgets.py), so a workspace with no rate
    # has none: its lease is unlimited and the placeholder rate is never used for money.
    rate = await effective_rate(db, workspace) or Rate(
        workspace.currency, Decimal(1), "identity", None
    )
    if body.release_lease_id is not None:
        old = await get_open_lease(db, body.release_lease_id, workspace_id=workspace.id)
        if old is not None and old.agent_id == agent.id:
            await release_lease(
                db,
                old,
                reason="renewed",
                now=now,
                rate=rate,
                reported_consumed_usd=body.reported_consumed_usd,
            )
    if agent.status in ("paused", "killed") or run_status == "stopped":
        reason: Literal["paused", "killed", "run_stopped"] = (
            "paused"
            if agent.status == "paused"
            else "killed"
            if agent.status == "killed"
            else "run_stopped"
        )
        state = await control_state(db, agent)
        await db.commit()
        return LeaseOut(
            verdict="deny", reason=reason, currency=workspace.currency, control=ControlOut.of(state)
        )
    result = await grant_lease(
        db, workspace=workspace, agent=agent, run_id=run_id, rate=rate, now=now
    )
    if isinstance(result, Refused):
        incident_ids = [
            await on_exhausted(
                db,
                applicable,
                workspace=workspace,
                usage=usage,
                used=usage.spent + usage.reserved,
                rate=rate,
                now=now,
            )
            for applicable, usage in result.exhausted
        ]
        await db.commit()
        for incident_id in incident_ids:
            try:
                await apply_exhaustion(db, incident_id, now)
                await db.commit()
            except DBAPIError:
                await db.rollback()
                log.warning("exhaustion_apply_failed", incident_id=str(incident_id), exc_info=True)
        await db.refresh(agent)
        state = await control_state(db, agent)
        applicable, usage = result.exhausted[0]
        budget = applicable.budget
        await db.commit()
        return LeaseOut(
            verdict="deny",
            reason="budget_exceeded",
            currency=workspace.currency,
            budget=BudgetRef(
                id=budget.id,
                period=budget.period,
                scope="agent" if budget.agent_id else "workspace",
                limit=budget.limit_amount,
                spent=usage.spent + usage.reserved,
                currency=budget.currency,
            ),
            control=ControlOut.of(state),
        )
    lease = result.lease
    if lease.amount is not None:
        await notify_changes(db, workspace.id, [agent.id], [run_id], budgets=True)
    state = await control_state(db, agent)
    await db.commit()
    return LeaseOut(
        verdict="allow",
        lease_id=lease.id,
        amount=lease.amount,
        currency=workspace.currency,
        amount_usd=lease.amount_usd,
        remaining=result.remaining,
        remaining_usd=(
            local_to_usd(result.remaining, rate) if result.remaining is not None else None
        ),
        expires_at=lease.expires_at,
        prices=_prices(book, body.models, workspace.id, now),
        control=ControlOut.of(state),
    )


@router.post("/control/lease")
async def request_lease(
    body: LeaseRequest, context: AgentKey, request: Request, db: DbSession
) -> LeaseOut:
    check_control_rate(request, context)
    book = await cast(PriceCache, request.app.state.price_cache).book(db)
    return await handle_lease(db, workspace=context.workspace, body=body, book=book, now=utcnow())


@router.post("/control/release")
async def release(
    body: ReleaseRequest, context: AgentKey, request: Request, db: DbSession
) -> ReleaseOut:
    check_control_rate(request, context)
    await _begin(db)
    lease = await get_open_lease(db, body.lease_id, workspace_id=context.workspace.id)
    released = False
    if lease is not None:
        released = await release_lease(
            db,
            lease,
            reason="run_ended",
            now=utcnow(),
            rate=await effective_rate(db, context.workspace),
            reported_consumed_usd=body.reported_consumed_usd,
        )
        if lease.amount is not None:
            await notify_changes(db, context.workspace.id, [lease.agent_id], [], budgets=True)
    await db.commit()
    return ReleaseOut(released=released)


@router.post("/control")
async def poll_control(
    body: ControlRequest, context: AgentKey, request: Request, db: DbSession
) -> ControlOut:
    check_control_rate(request, context)
    await _begin(db)
    now = utcnow()
    agent = await _agent(db, context.workspace.id, body.agent_id)
    [agent] = await lock_agents(db, [agent.id])  # agents first: the lock order
    await record_heartbeat(db, agent, context.workspace, shutdown=body.shutdown, now=now)
    if body.ack is not None:
        await acknowledge_commands(db, agent, body.ack, now)
    state = await control_state(db, agent)
    await db.commit()
    return ControlOut.of(state)


ToolName = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Fingerprint = Annotated[str, StringConstraints(min_length=1, max_length=128)]
MAX_PREVIEW_BYTES = 2048


class AgentOnly(BaseModel):
    agent_id: uuid.UUID


class RuleOut(BaseModel):
    pattern: str
    action: str
    timeout_s: int


class RulesOut(BaseModel):
    version: int
    rules: list[RuleOut]


class ApprovalCreate(BaseModel):
    agent_id: uuid.UUID
    trace_id: TraceId | None = None
    tool_name: ToolName
    input_fp: Fingerprint
    preview: dict[str, Any] = {}
    call_key: uuid.UUID

    @field_validator("preview")
    @classmethod
    def _small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, ensure_ascii=False).encode()) > MAX_PREVIEW_BYTES:
            raise ValueError("preview is larger than 2 KB")
        return value


class ApprovalOut(BaseModel):
    id: uuid.UUID | None
    status: str
    tool_name: str
    expires_in_s: int
    reason: str | None
    decided_by: str | None
    decided_via: str | None
    rules_version: int

    @classmethod
    def of(cls, answer: Answer) -> "ApprovalOut":
        return cls(**answer.__dict__)


@router.post("/control/rules")
async def control_rules(
    body: AgentOnly, context: AgentKey, request: Request, db: DbSession
) -> RulesOut:
    check_control_rate(request, context)
    agent = await _agent(db, context.workspace.id, body.agent_id)
    rules = await list_rules(db, agent.id)
    return RulesOut(
        version=agent.rules_version,
        rules=[
            RuleOut(pattern=r.tool_pattern, action=r.action, timeout_s=r.approval_timeout_s)
            for r in rules
        ],
    )


@router.post("/control/approvals")
async def create_approval(
    body: ApprovalCreate, context: AgentKey, request: Request, db: DbSession
) -> ApprovalOut:
    check_approval_rate(request, context)
    await _begin(db)
    agent = await _agent(db, context.workspace.id, body.agent_id)
    call = CallIn(
        tool_name=body.tool_name,
        input_fp=body.input_fp,
        preview=body.preview,
        call_key=body.call_key,
        trace_id=body.trace_id,
    )
    answer = await request_approval(db, agent, call, utcnow())
    await db.commit()
    return ApprovalOut.of(answer)


@router.post("/control/approvals/{request_id}")
async def approval_state(
    request_id: uuid.UUID, body: AgentOnly, context: AgentKey, request: Request, db: DbSession
) -> ApprovalOut:
    check_approval_rate(request, context)
    await _begin(db)
    agent = await _agent(db, context.workspace.id, body.agent_id)
    answer = await approval_status(db, agent, request_id, utcnow())
    await db.commit()
    return ApprovalOut.of(answer)
