"""The agent API, authenticated with an API key: registration, run start and whoami."""

import uuid
from typing import Annotated, Any, cast

import structlog
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from pydantic import AwareDatetime, BaseModel, StringConstraints
from sqlalchemy.exc import DBAPIError

from haltwatch_server.api.deps import DbSession
from haltwatch_server.auth.api_keys import ApiKeyContext
from haltwatch_server.auth.deps import AgentKey
from haltwatch_server.clock import utcnow
from haltwatch_server.detection.loops import apply_loop
from haltwatch_server.errors import (
    AppError,
    NotFoundError,
    PayloadTooLargeError,
    RateLimitedError,
    UnsupportedMediaTypeError,
)
from haltwatch_server.ingest.agents import get_agent_in_workspace, touch_agents, upsert_agent
from haltwatch_server.ingest.otlp import OtlpParseError, parse_json, parse_protobuf
from haltwatch_server.ingest.runs import check_start_window, upsert_run
from haltwatch_server.ingest.writer import IngestResult, ingest
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.budgets import apply_exhaustion
from haltwatch_server.pricing.lookup import PriceCache
from haltwatch_server.ratelimit.body import read_body
from haltwatch_server.ratelimit.bucket import TokenBucketLimiter, retry_after_seconds

router = APIRouter(prefix="/v1", tags=["agent"])
log = structlog.get_logger(__name__)

AgentName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]

MAX_SPANS_PER_REQUEST = 5000
JSON_TYPE = "application/json"
PROTOBUF_TYPES = frozenset({"application/x-protobuf", "application/protobuf"})


class WhoAmI(BaseModel):
    workspace_id: uuid.UUID
    workspace_name: str
    key_prefix: str
    scopes: list[str]


class AgentRegistration(BaseModel):
    name: AgentName
    framework: ShortText | None = None
    framework_version: ShortText | None = None
    sdk_version: ShortText | None = None


class AgentRegistered(BaseModel):
    agent_id: uuid.UUID
    name: str
    workspace_id: uuid.UUID


class RunStart(BaseModel):
    agent_id: uuid.UUID
    trace_id: TraceId
    trigger: ShortText | None = None
    started_at: AwareDatetime


class RunStarted(BaseModel):
    run_id: uuid.UUID


def check_control_rate(request: Request, context: ApiKeyContext) -> None:
    limiter = cast(TokenBucketLimiter, request.app.state.control_limiter)
    wait = limiter.take(str(context.api_key.id))
    if wait:
        raise RateLimitedError(
            "Too many requests; retry later", retry_after=retry_after_seconds(wait)
        )


def check_approval_rate(request: Request, context: ApiKeyContext) -> None:
    limiter = cast(TokenBucketLimiter, request.app.state.approval_limiter)
    wait = limiter.take(str(context.api_key.id))
    if wait:
        raise RateLimitedError(
            "Too many requests; retry later", retry_after=retry_after_seconds(wait)
        )


@router.get("/whoami")
async def whoami(context: AgentKey) -> WhoAmI:
    return WhoAmI(
        workspace_id=context.workspace.id,
        workspace_name=context.workspace.name,
        key_prefix=context.api_key.prefix,
        scopes=list(context.api_key.scopes),
    )


@router.post("/agents")
async def register_agent(
    body: AgentRegistration, context: AgentKey, request: Request, db: DbSession
) -> AgentRegistered:
    check_control_rate(request, context)
    now = utcnow()
    agent_id = await upsert_agent(
        db,
        context.workspace.id,
        body.name,
        connection="sdk",
        framework=body.framework,
        framework_version=body.framework_version,
        sdk_version=body.sdk_version,
        now=now,
    )
    await touch_agents(db, [agent_id], now)
    await notify_changes(db, context.workspace.id, [agent_id], [])
    await db.commit()
    log.info("agent_registered", agent_id=str(agent_id), sdk_version=body.sdk_version)
    return AgentRegistered(agent_id=agent_id, name=body.name, workspace_id=context.workspace.id)


@router.post("/runs")
async def start_run(
    body: RunStart, context: AgentKey, request: Request, db: DbSession
) -> RunStarted:
    check_control_rate(request, context)
    now = utcnow()
    check_start_window(body.started_at, now)
    agent = await get_agent_in_workspace(db, context.workspace.id, body.agent_id)
    if agent is None:
        raise NotFoundError("Agent not found")
    await touch_agents(db, [agent.id], now)  # agents before runs: the lock order
    run_id = await upsert_run(
        db,
        agent_id=agent.id,
        workspace_id=context.workspace.id,
        trace_id=body.trace_id,
        started_at=body.started_at,
        trigger=body.trigger,
    )
    await notify_changes(db, context.workspace.id, [agent.id], [run_id])
    await db.commit()
    return RunStarted(run_id=run_id)


def _export_response(result: IngestResult, *, protobuf: bool) -> Response:
    if protobuf:
        message = ExportTraceServiceResponse()
        if result.rejected:
            message.partial_success.rejected_spans = result.rejected
            message.partial_success.error_message = result.message
        return Response(message.SerializeToString(), media_type="application/x-protobuf")
    content: dict[str, Any] = {}
    if result.rejected:
        content["partialSuccess"] = {
            "rejectedSpans": result.rejected,
            "errorMessage": result.message,
        }
    return JSONResponse(content)


@router.post("/traces")
async def export_traces(request: Request, context: AgentKey, db: DbSession) -> Response:
    """OTLP/HTTP trace export. Standard OTel exporters can point straight at it."""
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    protobuf = content_type in PROTOBUF_TYPES
    if not protobuf and content_type != JSON_TYPE:
        raise UnsupportedMediaTypeError("Send OTLP as application/json or application/x-protobuf")
    raw = await read_body(request)
    try:
        resources = parse_protobuf(raw) if protobuf else parse_json(raw)
    except OtlpParseError as exc:
        raise AppError(str(exc)) from exc
    total = sum(resource.span_count for resource in resources)
    if total > MAX_SPANS_PER_REQUEST:
        raise PayloadTooLargeError(f"At most {MAX_SPANS_PER_REQUEST} spans per request")
    limiter = cast(TokenBucketLimiter, request.app.state.ingest_limiter)
    wait = limiter.take(str(context.api_key.id), total) if total else 0.0
    if wait:
        log.warning(
            "ingest_throttled",
            api_key_prefix=context.api_key.prefix,
            spans=total,
            agents=sorted({str(r.attributes.get("service.name", "")) for r in resources}),
        )
        raise RateLimitedError(
            "Span rate limit reached; retry later", retry_after=retry_after_seconds(wait)
        )
    prices = await cast(PriceCache, request.app.state.price_cache).book(db)
    result = await ingest(
        db, workspace_id=context.workspace.id, resources=resources, prices=prices, now=utcnow()
    )
    await db.commit()
    for incident_id in result.exhaustions:
        try:
            await apply_exhaustion(db, incident_id, utcnow())
            await db.commit()
        except DBAPIError:
            # The spans are stored; the next refusal or crossing applies the action again.
            await db.rollback()
            log.warning("exhaustion_apply_failed", incident_id=str(incident_id), exc_info=True)
    for incident_id in result.loops:
        try:
            await apply_loop(db, incident_id, utcnow())
            await db.commit()
        except DBAPIError:
            # The incident is stored; the run's next tool span matches it and retries.
            await db.rollback()
            log.warning("loop_apply_failed", incident_id=str(incident_id), exc_info=True)
    if result.rejected:
        log.info("ingest_partial", rejected=result.rejected, reasons=sorted(result.reasons))
    return _export_response(result, protobuf=protobuf)
