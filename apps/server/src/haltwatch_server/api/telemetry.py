"""Read APIs for the dashboard: agents, runs, run timelines and costs (session auth)."""

import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, literal, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.deps import DbSession
from haltwatch_server.api.pagination import (
    DEFAULT_LIMIT,
    Limit,
    decode_cursor,
    encode_cursor,
    parse_aware_datetime,
    parse_uuid,
)
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    ApprovalRequest,
    Command,
    Incident,
    Run,
    Span,
    Workspace,
)
from haltwatch_server.db.scoped import (
    WorkspaceAccess,
    get_agent,
    get_run,
    get_workspace_for_user,
    select_agents,
    select_runs,
    select_spans,
)
from haltwatch_server.detection.settings import InvalidSchedule, check_schedule, effective
from haltwatch_server.errors import AppError

router = APIRouter(prefix="/api/workspaces/{workspace_id}", tags=["telemetry"])

MAX_RUN_SPANS = 2000
MAX_COST_RANGE_DAYS = 92
MIN_COST_DATE = date(2000, 1, 1)
MAX_COST_DATE = date(2100, 12, 31)
RunStatus = Literal["running", "succeeded", "failed", "stopped", "abandoned"]


class PendingCommand(BaseModel):
    id: uuid.UUID
    type: str
    issued_at: datetime


class HealthOverrides(BaseModel):
    dead_after_s: int | None
    stuck_after_min: int | None
    loop_threshold: int | None


class HealthSettingsOut(BaseModel):
    """Effective values at the top level; the agent's own values in `overrides`."""

    dead_after_s: int
    stuck_after_min: int
    loop_threshold: int
    schedule_grace_min: int
    schedule: str | None
    schedule_valid: bool
    next_due_at: datetime | None
    overrides: HealthOverrides


def health_settings_out(agent: Agent, workspace: Workspace) -> HealthSettingsOut:
    settings = effective(agent, workspace)
    valid = True
    if agent.schedule is not None:
        try:
            check_schedule(agent.schedule)
        except InvalidSchedule:
            valid = False
    return HealthSettingsOut(
        dead_after_s=settings.dead_after_s,
        stuck_after_min=settings.stuck_after_min,
        loop_threshold=settings.loop_threshold,
        schedule_grace_min=settings.schedule_grace_min,
        schedule=agent.schedule,
        schedule_valid=valid,
        next_due_at=agent.next_due_at,
        overrides=HealthOverrides(
            dead_after_s=agent.dead_after_s,
            stuck_after_min=agent.stuck_after_min,
            loop_threshold=agent.loop_threshold,
        ),
    )


class AgentOut(BaseModel):
    id: uuid.UUID
    name: str
    framework: str | None
    framework_version: str | None
    sdk_version: str | None
    connection: str
    status: str
    health: str
    lifecycle: str
    last_seen_at: datetime | None
    created_at: datetime
    today_cost_usd: Decimal
    today_runs: int
    running_runs: int
    failure_mode: str
    status_cause: str | None
    status_changed_at: datetime | None
    open_incidents: int
    pending_approvals: int
    pending_command: PendingCommand | None
    stopped_at: datetime | None
    status_incident_id: uuid.UUID | None
    health_settings: HealthSettingsOut


class AgentPage(BaseModel):
    items: list[AgentOut]
    next_cursor: str | None


class RunOut(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    trace_id: str
    status: str
    trigger: str | None
    started_at: datetime
    ended_at: datetime | None
    duration_ms: int | None
    model_calls: int
    tool_calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    unpriced_spans: int
    error_summary: str | None
    last_activity_at: datetime


class RunPage(BaseModel):
    items: list[RunOut]
    next_cursor: str | None


class SpanOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    span_id: str
    parent_span_id: str | None
    trace_id: str
    kind: str
    name: str
    provider: str | None
    model: str | None
    tool_name: str | None
    status: str
    start_time: datetime
    duration_ms: int | None
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: Decimal | None
    priced: bool
    tool_input_fp: str | None
    attributes: dict[str, Any]
    truncated: bool


class RunDetail(BaseModel):
    run: RunOut
    spans: list[SpanOut]
    spans_truncated: bool


class CostRow(BaseModel):
    day: date
    agent_id: uuid.UUID | None
    cost_usd: Decimal
    tokens_in: int
    tokens_out: int
    runs: int


class CostReport(BaseModel):
    currency: Literal["USD"] = "USD"
    time_zone: str
    rows: list[CostRow]


def _day_start(time_zone: str, now: datetime) -> datetime:
    zone = ZoneInfo(time_zone)
    return datetime.combine(now.astimezone(zone).date(), time.min, tzinfo=zone)


async def agents_out(
    db: AsyncSession, access: WorkspaceAccess, agents: list[Agent]
) -> list[AgentOut]:
    totals: dict[uuid.UUID, tuple[Decimal, int]] = {}
    running: dict[uuid.UUID, int] = {}
    open_incidents: dict[uuid.UUID, int] = {}
    pending: dict[uuid.UUID, Command] = {}
    pending_approvals: dict[uuid.UUID, int] = {}
    if agents:
        agent_ids = [a.id for a in agents]
        today = _day_start(access.workspace.time_zone, utcnow())
        rows = await db.execute(
            select_runs(access)
            .with_only_columns(Run.agent_id, func.sum(Run.cost_usd), func.count())
            .where(Run.agent_id.in_(agent_ids), Run.started_at >= today)
            .group_by(Run.agent_id)
        )
        totals = {a_id: (cost, count) for a_id, cost, count in rows if a_id is not None}
        running_rows = await db.execute(
            select_runs(access)
            .with_only_columns(Run.agent_id, func.count())
            .where(Run.agent_id.in_(agent_ids), Run.status == "running")
            .group_by(Run.agent_id)
        )
        running = {a_id: count for a_id, count in running_rows if a_id is not None}
        open_rows = await db.execute(
            select(Incident.agent_id, func.count())
            .where(
                Incident.workspace_id == access.workspace.id,
                Incident.agent_id.in_(agent_ids),
                Incident.status != "resolved",
            )
            .group_by(Incident.agent_id)
        )
        open_incidents = {a_id: count for a_id, count in open_rows if a_id is not None}
        approval_rows = await db.execute(
            select(ApprovalRequest.agent_id, func.count())
            .where(
                ApprovalRequest.workspace_id == access.workspace.id,
                ApprovalRequest.agent_id.in_(agent_ids),
                ApprovalRequest.status == "pending",
            )
            .group_by(ApprovalRequest.agent_id)
        )
        pending_approvals = {a_id: count for a_id, count in approval_rows}
        pending_rows = await db.scalars(
            select(Command)
            .ext(distinct_on(Command.agent_id))
            .where(Command.agent_id.in_(agent_ids), Command.acknowledged_at.is_(None))
            .order_by(Command.agent_id, Command.id.desc())
        )
        pending = {c.agent_id: c for c in pending_rows}
    return [
        AgentOut(
            id=a.id,
            name=a.name,
            framework=a.framework,
            framework_version=a.framework_version,
            sdk_version=a.sdk_version,
            connection=a.connection,
            status=a.status,
            health=a.health,
            lifecycle=a.lifecycle,
            last_seen_at=a.last_seen_at,
            created_at=a.created_at,
            today_cost_usd=totals.get(a.id, (Decimal(0), 0))[0],
            today_runs=totals.get(a.id, (Decimal(0), 0))[1],
            running_runs=running.get(a.id, 0),
            failure_mode=a.failure_mode,
            status_cause=a.status_cause,
            status_changed_at=a.status_changed_at,
            open_incidents=open_incidents.get(a.id, 0),
            pending_approvals=pending_approvals.get(a.id, 0),
            pending_command=PendingCommand(
                id=pending[a.id].id, type=pending[a.id].type, issued_at=pending[a.id].issued_at
            )
            if a.id in pending
            else None,
            stopped_at=a.stopped_at,
            status_incident_id=a.status_incident_id,
            health_settings=health_settings_out(a, access.workspace),
        )
        for a in agents
    ]


async def _unpriced_counts(
    db: AsyncSession, access: WorkspaceAccess, runs: list[Run]
) -> dict[uuid.UUID, int]:
    if not runs:
        return {}
    rows = await db.execute(
        select_spans(access)
        .with_only_columns(Span.run_id, func.count())
        .where(
            Span.run_id.in_([r.id for r in runs]),
            Span.kind == "model",
            Span.priced.is_(False),
            Span.start_time >= min(r.started_at for r in runs),  # prunes old partitions
        )
        .group_by(Span.run_id)
    )
    return {run_id: count for run_id, count in rows if run_id is not None}


def _run_out(run: Run, unpriced: int) -> RunOut:
    duration = None
    if run.ended_at is not None:
        duration = int((run.ended_at - run.started_at).total_seconds() * 1000)
    return RunOut(
        id=run.id,
        agent_id=run.agent_id,
        trace_id=run.trace_id,
        status=run.status,
        trigger=run.trigger,
        started_at=run.started_at,
        ended_at=run.ended_at,
        duration_ms=duration,
        model_calls=run.model_calls,
        tool_calls=run.tool_calls,
        tokens_in=run.tokens_in,
        tokens_out=run.tokens_out,
        cost_usd=run.cost_usd,
        unpriced_spans=unpriced,
        error_summary=run.error_summary,
        last_activity_at=run.last_activity_at,
    )


@router.get("/agents")
async def list_agents(
    workspace_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    cursor: str | None = None,
    limit: Limit = DEFAULT_LIMIT,
) -> AgentPage:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    stmt = select_agents(access).order_by(Agent.id.desc()).limit(limit + 1)
    if cursor:
        [last_id] = decode_cursor(cursor, 1)
        stmt = stmt.where(Agent.id < parse_uuid(last_id))
    agents = list(await db.scalars(stmt))
    next_cursor = encode_cursor(str(agents[limit - 1].id)) if len(agents) > limit else None
    return AgentPage(items=await agents_out(db, access, agents[:limit]), next_cursor=next_cursor)


@router.get("/agents/{agent_id}")
async def get_agent_detail(
    workspace_id: uuid.UUID, agent_id: uuid.UUID, current: AuthUser, db: DbSession
) -> AgentOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    agent = await get_agent(db, access, agent_id)
    [out] = await agents_out(db, access, [agent])
    return out


@router.get("/runs")
async def list_runs(
    workspace_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    agent_id: uuid.UUID | None = None,
    status: RunStatus | None = None,
    cursor: str | None = None,
    limit: Limit = DEFAULT_LIMIT,
) -> RunPage:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    stmt = select_runs(access).order_by(Run.started_at.desc(), Run.id.desc()).limit(limit + 1)
    if agent_id is not None:
        stmt = stmt.where(Run.agent_id == agent_id)
    if status is not None:
        stmt = stmt.where(Run.status == status)
    if cursor:
        started_text, id_text = decode_cursor(cursor, 2)
        started, last_id = parse_aware_datetime(started_text), parse_uuid(id_text)
        stmt = stmt.where(
            or_(Run.started_at < started, and_(Run.started_at == started, Run.id < last_id))
        )
    runs = list(await db.scalars(stmt))
    next_cursor = None
    if len(runs) > limit:
        last = runs[limit - 1]
        next_cursor = encode_cursor(last.started_at.isoformat(), str(last.id))
    runs = runs[:limit]
    unpriced = await _unpriced_counts(db, access, runs)
    return RunPage(
        items=[_run_out(run, unpriced.get(run.id, 0)) for run in runs], next_cursor=next_cursor
    )


def order_ties(spans: list[Span]) -> list[Span]:
    """Spans in start order, with ties in a sensible order.

    Coarse clocks (Windows: about 15 ms) give a span and its first child, or a call and the
    next one, the same start time. Within such a tie a parent comes before its descendants,
    and otherwise the span that ended first comes first. `spans` is sorted by start time.
    """
    by_id = {span.span_id: span for span in spans}
    out: list[Span] = []
    start = 0
    while start < len(spans):
        end = start
        while end < len(spans) and spans[end].start_time == spans[start].start_time:
            end += 1
        tie = spans[start:end]
        if len(tie) == 1:
            out.extend(tie)
        else:
            out.extend(_order_tie(tie, by_id))
        start = end
    return out


def _order_tie(tie: list[Span], by_id: dict[str, Span]) -> list[Span]:
    ids = {span.span_id for span in tie}

    def ancestors_in_tie(span: Span) -> set[str]:
        found: set[str] = set()
        seen: set[str] = set()
        parent = span.parent_span_id
        while parent is not None and parent in by_id and parent not in seen:
            seen.add(parent)
            if parent in ids:
                found.add(parent)
            parent = by_id[parent].parent_span_id
        return found

    waiting = {span.span_id: ancestors_in_tie(span) for span in tie}
    remaining = sorted(tie, key=lambda s: (s.duration_ms or 0, s.span_id))
    done: set[str] = set()
    ordered: list[Span] = []
    while remaining:
        # The first span (shortest, so ended first) whose ancestors in the tie are listed.
        # A cycle in hostile parent IDs can't block: fall back to the first span.
        pick = next((s for s in remaining if waiting[s.span_id] <= done), remaining[0])
        remaining.remove(pick)
        done.add(pick.span_id)
        ordered.append(pick)
    return ordered


@router.get("/runs/{run_id}")
async def get_run_detail(
    workspace_id: uuid.UUID, run_id: uuid.UUID, current: AuthUser, db: DbSession
) -> RunDetail:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    run = await get_run(db, access, run_id)
    spans = list(
        await db.scalars(
            select_spans(access)
            .where(Span.run_id == run.id, Span.start_time >= run.started_at)
            .order_by(Span.start_time, Span.span_id)
            .limit(MAX_RUN_SPANS + 1)
        )
    )
    unpriced = await _unpriced_counts(db, access, [run])
    return RunDetail(
        run=_run_out(run, unpriced.get(run.id, 0)),
        spans=[SpanOut.model_validate(span) for span in order_ties(spans[:MAX_RUN_SPANS])],
        spans_truncated=len(spans) > MAX_RUN_SPANS,
    )


@router.get("/costs")
async def get_costs(
    workspace_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    from_: Annotated[date, Query(alias="from")],
    to: date,
    group_by: Literal["agent"] | None = None,
) -> CostReport:
    """Cost per day in the workspace's time zone, from runs by start time. Days without
    runs are left out."""
    access = await get_workspace_for_user(db, current.user, workspace_id)
    if not (MIN_COST_DATE <= from_ <= MAX_COST_DATE and MIN_COST_DATE <= to <= MAX_COST_DATE):
        raise AppError("Dates must be between 2000 and 2100")
    if to < from_:
        raise AppError("'to' can't be before 'from'")
    if (to - from_).days + 1 > MAX_COST_RANGE_DAYS:
        raise AppError(f"The date range can't be longer than {MAX_COST_RANGE_DAYS} days")
    time_zone = access.workspace.time_zone
    zone = ZoneInfo(time_zone)
    start = datetime.combine(from_, time.min, tzinfo=zone)
    end = datetime.combine(to + timedelta(days=1), time.min, tzinfo=zone)
    # Inlined, so SELECT and GROUP BY hold the same expression (bind parameters differ).
    zone_literal = literal(time_zone, literal_execute=True)
    day = func.date(func.timezone(zone_literal, Run.started_at)).label("day")
    group: list[Any] = [day]
    if group_by == "agent":
        group.append(Run.agent_id)
    stmt = (
        select_runs(access)
        .with_only_columns(
            *group,
            func.sum(Run.cost_usd),
            func.sum(Run.tokens_in),
            func.sum(Run.tokens_out),
            func.count(),
        )
        .where(Run.started_at >= start, Run.started_at < end)
        .group_by(*group)
        .order_by(*group)
    )
    rows: list[CostRow] = []
    for row in await db.execute(stmt):
        values = list(row)
        agent = values.pop(1) if group_by == "agent" else None
        row_day, cost, tokens_in, tokens_out, runs = values
        rows.append(
            CostRow(
                day=row_day,
                agent_id=agent,
                cost_usd=cost or Decimal(0),
                tokens_in=int(tokens_in or 0),
                tokens_out=int(tokens_out or 0),
                runs=runs,
            )
        )
    return CostReport(time_zone=time_zone, rows=rows)
