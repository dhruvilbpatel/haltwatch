"""Writing one OTLP export in one transaction: agents, runs, spans, then run totals.

Only spans actually inserted add to run totals, so a retried export never double-counts.
Locks are taken in a fixed order (agents by ID, then runs by agent and trace, then budget
usage rows) so concurrent exports can't deadlock.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import case, func, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Run, Span
from haltwatch_server.detection.loops import find_loops
from haltwatch_server.errors import AgentLimitError
from haltwatch_server.ingest.agents import get_agent_in_workspace, touch_agents, upsert_agent
from haltwatch_server.ingest.mapping import MAX_NAME_LENGTH, MappedSpan, clean_text, map_span
from haltwatch_server.ingest.otlp import ResourceSpans
from haltwatch_server.ingest.runs import FUTURE_WINDOW, PAST_WINDOW, upsert_run
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.budgets import Spend, settle_spend
from haltwatch_server.pricing.lookup import COST_MAX, PriceBook, compute_cost

log = structlog.get_logger(__name__)

# 21 columns per row: 1,000 rows stay well below asyncpg's 32,767 bind parameters.
INSERT_CHUNK = 1000
STATEMENT_TIMEOUT = "10s"
AGENT_NAME_KEYS = ("gen_ai.agent.name", "service.name")
UNKNOWN_AGENT = "unknown_service"
AGENT_ID_KEY = "haltwatch.agent.id"
STATUS_MESSAGE_KEY = "haltwatch.status_message"
RUN_OUTCOME_KEY = "haltwatch.run.outcome"
STOP_REASON_KEY = "haltwatch.run.stop_reason"
LEASE_ID_KEY = "haltwatch.lease.id"
MAX_SUMMARY = 500


def _lease_id(attributes: dict[str, Any]) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(attributes[LEASE_ID_KEY]))
    except (KeyError, ValueError):
        return None


@dataclass
class IngestResult:
    accepted: int = 0
    duplicates: int = 0
    rejected: int = 0
    reasons: set[str] = field(default_factory=set)
    exhaustions: list[uuid.UUID] = field(default_factory=list)
    loops: list[uuid.UUID] = field(default_factory=list)

    def reject(self, count: int, reason: str) -> None:
        if count > 0:
            self.rejected += count
            self.reasons.add(reason)

    @property
    def message(self) -> str:
        return "; ".join(sorted(self.reasons))


@dataclass(frozen=True)
class _Accepted:
    span: MappedSpan
    agent_id: uuid.UUID
    cost: Decimal | None


def _agent_name(attributes: dict[str, Any]) -> str:
    for key in AGENT_NAME_KEYS:
        value = attributes.get(key)
        if isinstance(value, str):
            cleaned = clean_text(value).strip()[:MAX_NAME_LENGTH]
            if cleaned:
                return cleaned
    return UNKNOWN_AGENT


async def _resolve_agent(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    resource: ResourceSpans,
    now: datetime,
    result: IngestResult,
) -> uuid.UUID | None:
    raw_id = resource.attributes.get(AGENT_ID_KEY)
    if raw_id is not None:
        try:
            agent_id = uuid.UUID(str(raw_id))
        except ValueError:
            agent_id = None
        agent = await get_agent_in_workspace(db, workspace_id, agent_id) if agent_id else None
        if agent is None:
            result.reject(len(resource.spans), "unknown haltwatch.agent.id")
            return None
        return agent.id
    try:
        return await upsert_agent(
            db, workspace_id, _agent_name(resource.attributes), connection="otel", now=now
        )
    except AgentLimitError:
        result.reject(len(resource.spans), "agent limit reached")
        return None


def _price(prices: PriceBook, span: MappedSpan, workspace_id: uuid.UUID) -> Decimal | None:
    if span.kind != "model" or span.model is None:
        return None
    if span.tokens_in is None and span.tokens_out is None:
        return None
    price = prices.find(
        span.model, provider=span.provider, workspace_id=workspace_id, at=span.start_time
    )
    if price is None:
        return None
    return compute_cost(
        price, span.tokens_in, span.tokens_out, span.cached_input_tokens, span.cache_write_tokens
    )


async def _upsert_runs(
    db: AsyncSession, workspace_id: uuid.UUID, accepted: list[_Accepted]
) -> dict[tuple[uuid.UUID, str], uuid.UUID]:
    starts: dict[tuple[uuid.UUID, str], datetime] = {}
    for item in accepted:
        key = (item.agent_id, item.span.trace_id)
        if key not in starts or item.span.start_time < starts[key]:
            starts[key] = item.span.start_time
    run_ids: dict[tuple[uuid.UUID, str], uuid.UUID] = {}
    for key in sorted(starts):
        run_ids[key] = await upsert_run(
            db,
            agent_id=key[0],
            workspace_id=workspace_id,
            trace_id=key[1],
            started_at=starts[key],
        )
    return run_ids


def _row(item: _Accepted, workspace_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    span = item.span
    attributes = span.attributes
    if span.status_message:
        attributes = attributes | {STATUS_MESSAGE_KEY: span.status_message}
    return {
        "start_time": span.start_time,
        "trace_id": span.trace_id,
        "span_id": span.span_id,
        "run_id": run_id,
        "agent_id": item.agent_id,
        "workspace_id": workspace_id,
        "parent_span_id": span.parent_span_id,
        "kind": span.kind,
        "name": span.name,
        "provider": span.provider,
        "model": span.model,
        "tool_name": span.tool_name,
        "status": span.status,
        "duration_ms": span.duration_ms,
        "tokens_in": span.tokens_in,
        "tokens_out": span.tokens_out,
        "cost_usd": item.cost,
        "priced": item.cost is not None,
        "tool_input_fp": span.tool_input_fp,
        "attributes": attributes,
        "truncated": span.truncated,
    }


async def _insert_spans(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    accepted: list[_Accepted],
    run_ids: dict[tuple[uuid.UUID, str], uuid.UUID],
) -> list[_Accepted]:
    by_key: dict[tuple[datetime, uuid.UUID, str, str], _Accepted] = {}
    for item in accepted:
        by_key.setdefault(
            (item.span.start_time, workspace_id, item.span.trace_id, item.span.span_id), item
        )
    items = list(by_key.values())
    inserted: list[_Accepted] = []
    for offset in range(0, len(items), INSERT_CHUNK):
        chunk = items[offset : offset + INSERT_CHUNK]
        rows = [
            _row(item, workspace_id, run_ids[(item.agent_id, item.span.trace_id)]) for item in chunk
        ]
        stmt = (
            insert(Span)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["start_time", "workspace_id", "trace_id", "span_id"]
            )
            .returning(Span.start_time, Span.workspace_id, Span.trace_id, Span.span_id)
        )
        for start_time, ws_id, trace_id, span_id in await db.execute(stmt):
            inserted.append(by_key[(start_time, ws_id, trace_id, span_id)])
    return inserted


async def _update_runs(
    db: AsyncSession,
    run_ids: dict[tuple[uuid.UUID, str], uuid.UUID],
    inserted: list[_Accepted],
    now: datetime,
) -> None:
    per_run: dict[uuid.UUID, list[_Accepted]] = defaultdict(list)
    for item in inserted:
        per_run[run_ids[(item.agent_id, item.span.trace_id)]].append(item)
    for run_id in sorted(per_run):
        items = per_run[run_id]
        # Tokens and cost come from model spans only: agent spans often repeat the totals.
        models = [i for i in items if i.span.kind == "model"]
        batch_cost = sum((i.cost for i in models if i.cost is not None), Decimal(0))
        values: dict[str, Any] = {
            "model_calls": Run.model_calls + len(models),
            "tool_calls": Run.tool_calls + sum(1 for i in items if i.span.kind == "tool"),
            "tokens_in": Run.tokens_in + sum(i.span.tokens_in or 0 for i in models),
            "tokens_out": Run.tokens_out + sum(i.span.tokens_out or 0 for i in models),
            # The batch's sum is clamped too: the bind parameter is itself a Numeric(18, 8).
            "cost_usd": func.least(Run.cost_usd + min(batch_cost, COST_MAX), COST_MAX),
            "last_activity_at": now,
        }
        root = next((i.span for i in items if i.span.is_root), None)
        if root is not None:
            stopped = Run.status == "stopped"  # a run stopped by Haltwatch stays stopped
            if root.attributes.get(RUN_OUTCOME_KEY) == "stopped":
                outcome = "stopped"
                reason = str(root.attributes.get(STOP_REASON_KEY) or "Stopped by Haltwatch")
                summary: str | None = reason[:MAX_SUMMARY]
            else:
                outcome = "failed" if root.status == "error" else "succeeded"
                summary = root.status_message or None
            values["status"] = case((stopped, Run.status), else_=outcome)
            values["ended_at"] = case((stopped, Run.ended_at), else_=root.end_time)
            values["error_summary"] = case((stopped, Run.error_summary), else_=summary)
        await db.execute(update(Run).where(Run.id == run_id).values(**values))


async def ingest(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    resources: list[ResourceSpans],
    prices: PriceBook,
    now: datetime,
) -> IngestResult:
    """Write one export. The caller commits; on an exception the caller's session rolls back."""
    await db.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
    result = IngestResult()
    accepted: list[_Accepted] = []
    agent_ids: set[uuid.UUID] = set()
    for resource in resources:
        result.reject(resource.invalid_spans, "malformed span")
        if not resource.spans:
            continue
        agent_id = await _resolve_agent(db, workspace_id, resource, now, result)
        if agent_id is None:
            continue
        agent_ids.add(agent_id)
        for raw in resource.spans:
            try:
                span = map_span(raw)
            except ValueError:
                result.reject(1, "invalid timestamp")
                continue
            if not now - PAST_WINDOW <= span.start_time <= now + FUTURE_WINDOW:
                result.reject(1, "start time outside the last 48 hours")
                continue
            accepted.append(_Accepted(span, agent_id, _price(prices, span, workspace_id)))

    await touch_agents(db, agent_ids, now)
    if not accepted:
        return result
    run_ids = await _upsert_runs(db, workspace_id, accepted)
    inserted = await _insert_spans(db, workspace_id, accepted, run_ids)
    result.accepted = len(inserted)
    result.duplicates = len(accepted) - len(inserted)
    await _update_runs(db, run_ids, inserted, now)
    settled = await settle_spend(
        db,
        workspace_id=workspace_id,
        spends=[
            Spend(
                agent_id=item.agent_id,
                run_id=run_ids[(item.agent_id, item.span.trace_id)],
                start_time=item.span.start_time,
                cost_usd=item.cost,
                lease_id=_lease_id(item.span.attributes),
            )
            for item in inserted
            if item.span.kind == "model" and item.cost is not None
        ],
        now=now,
    )
    result.exhaustions = settled.incident_ids
    loop_runs = {
        run_ids[(item.agent_id, item.span.trace_id)]
        for item in inserted
        if item.span.kind == "tool" and item.span.tool_input_fp
    }
    try:
        async with db.begin_nested():
            result.loops = await find_loops(db, workspace_id, loop_runs, now)
    except DBAPIError:
        # Loop detection must never lose the spans: they stay written.
        log.warning("loop_check_failed", workspace_id=str(workspace_id), exc_info=True)
        result.loops = []
    if inserted:
        await notify_changes(
            db,
            workspace_id,
            {item.agent_id for item in inserted},
            {run_ids[(item.agent_id, item.span.trace_id)] for item in inserted},
            incident_ids=[*settled.incident_ids, *result.loops],
            budgets=settled.settled,
        )
    return result
