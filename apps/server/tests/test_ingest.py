import gzip
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.api.errors import is_unavailable
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, ModelPrice, Run, Span
from haltwatch_server.ingest.agents import MAX_AGENTS_PER_WORKSPACE
from haltwatch_server.onboarding import CreatedOrg
from haltwatch_server.ratelimit.bucket import TokenBucketLimiter
from otlp_helpers import (
    NOW_NS,
    body,
    export,
    model_span,
    new_span_id,
    new_trace_id,
    span,
    tool_span,
)

HOUR_NS = 3600 * 10**9


@pytest.fixture
async def org(make_org: MakeOrg) -> CreatedOrg:
    return await make_org()


@pytest.fixture
async def key(org: CreatedOrg, make_api_key: MakeApiKey) -> str:
    return await make_api_key(org)


@pytest.fixture(autouse=True)
async def gpt4o_price(db: AsyncSession) -> None:
    db.add(
        ModelPrice(
            provider="openai",
            model="gpt-4o",
            input_per_mtok_usd=Decimal("2.5"),
            output_per_mtok_usd=Decimal("10"),
            cached_input_per_mtok_usd=Decimal("1.25"),
            source="litellm",
            valid_from=utcnow() - timedelta(days=1),
        )
    )
    await db.flush()


async def send(
    client: httpx.AsyncClient,
    key: str,
    payload: dict[str, Any] | bytes,
    *,
    content_type: str = "application/json",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    content = payload if isinstance(payload, bytes) else body(payload)
    return await client.post(
        "/v1/traces",
        content=content,
        headers={"Authorization": f"Bearer {key}", "Content-Type": content_type} | (headers or {}),
    )


async def run_for(db: AsyncSession, trace_id: str) -> Run:
    run = (await db.scalars(select(Run).where(Run.trace_id == trace_id))).one()
    await db.refresh(run)
    return run


async def spans_for(db: AsyncSession, trace_id: str) -> list[Span]:
    return list(await db.scalars(select(Span).where(Span.trace_id == trace_id)))


async def test_an_otel_trace_becomes_an_agent_a_run_and_priced_spans(
    client: httpx.AsyncClient, key: str, org: CreatedOrg, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    payload = export(
        span(
            trace,
            span_id=root,
            name="invoke_agent",
            status=1,
            duration_ms=3000,
            attributes={"gen_ai.operation.name": "invoke_agent"},
        ),
        model_span(
            trace,
            parent=root,
            extra={"gen_ai.input.messages": "secret", "gen_ai.usage.cache_read.input_tokens": 200},
        ),
        tool_span(trace, parent=root),
    )
    response = await send(client, key, payload)
    assert response.status_code == 200, response.text
    assert response.json() == {}

    agent = (await db.scalars(select(Agent).where(Agent.workspace_id == org.workspace_id))).one()
    assert (agent.name, agent.connection) == ("otel-agent", "otel")
    assert agent.last_seen_at is not None
    run = await run_for(db, trace)
    assert run.status == "succeeded" and run.ended_at is not None
    assert (run.model_calls, run.tool_calls, run.tokens_in, run.tokens_out) == (1, 1, 1000, 100)
    # 800 * 2.5 + 200 * 1.25 + 100 * 10, per million
    assert run.cost_usd == Decimal("0.00325000")
    spans = {s.kind: s for s in await spans_for(db, trace)}
    assert spans["model"].priced and spans["model"].cost_usd == Decimal("0.00325000")
    assert "gen_ai.input.messages" not in spans["model"].attributes
    assert spans["tool"].tool_input_fp is not None
    assert "gen_ai.tool.call.arguments" not in spans["tool"].attributes
    assert spans["agent"].run_id == run.id


async def test_ingest_prices_a_claude_span_with_cache_writes(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    db.add(
        ModelPrice(
            provider="anthropic",
            model="claude-haiku-5-5",
            input_per_mtok_usd=Decimal("0.1"),
            output_per_mtok_usd=Decimal("0.5"),
            cached_input_per_mtok_usd=Decimal("0.01"),
            cache_write_input_per_mtok_usd=Decimal("0.125"),
            source="litellm",
            valid_from=utcnow() - timedelta(days=1),
        )
    )
    await db.flush()
    trace = new_trace_id()
    payload = export(
        model_span(
            trace,
            parent=None,
            model="claude-haiku-5-5",
            extra={
                "gen_ai.provider.name": "anthropic",
                "gen_ai.usage.cache_read.input_tokens": 300,
                "gen_ai.usage.cache_creation.input_tokens": 200,
            },
        )
    )
    assert (await send(client, key, payload)).status_code == 200
    stored = (await spans_for(db, trace))[0]
    # 500 plain * 0.1 + 300 cached * 0.01 + 200 written * 0.125 + 100 output * 0.5, per million
    assert stored.priced and stored.cost_usd == Decimal("0.00012800")


async def test_root_error_fails_the_run(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    await send(client, key, export(span(trace, status=2, message="tool exploded")))
    run = await run_for(db, trace)
    assert run.status == "failed" and run.error_summary == "tool exploded"


async def test_run_stays_running_until_its_root_arrives(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    await send(client, key, export(model_span(trace, parent=root)))
    assert (await run_for(db, trace)).status == "running"
    await send(client, key, export(span(trace, span_id=root, status=1)))
    run = await run_for(db, trace)
    assert run.status == "succeeded" and run.model_calls == 1


async def test_a_repeated_export_does_not_double_count(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    payload = export(span(trace, span_id=root), model_span(trace, parent=root))
    await send(client, key, payload)
    await send(client, key, payload)
    run = await run_for(db, trace)
    assert (run.model_calls, run.tokens_in) == (1, 1000)
    assert len(await spans_for(db, trace)) == 2


async def test_the_same_span_twice_in_one_export_counts_once(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    duplicate = model_span(trace, parent=new_span_id())
    await send(client, key, export(duplicate, duplicate))
    assert (await run_for(db, trace)).model_calls == 1


async def test_a_late_root_closes_an_abandoned_run(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    await send(client, key, export(model_span(trace, parent=root)))
    run = await run_for(db, trace)
    run.status = "abandoned"
    await db.flush()
    await send(client, key, export(span(trace, span_id=root, status=1)))
    assert (await run_for(db, trace)).status == "succeeded"


async def test_a_span_after_the_run_closed_still_counts(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    await send(client, key, export(span(trace, span_id=root, status=1)))
    await send(client, key, export(model_span(trace, parent=root)))
    run = await run_for(db, trace)
    assert run.status == "succeeded" and run.model_calls == 1


async def test_usage_on_agent_spans_is_not_double_counted(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    agent_span = span(
        trace,
        span_id=root,
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.usage.input_tokens": 1000,
            "gen_ai.usage.output_tokens": 100,
        },
    )
    await send(client, key, export(agent_span, model_span(trace, parent=root)))
    run = await run_for(db, trace)
    assert (run.tokens_in, run.tokens_out, run.model_calls) == (1000, 100, 1)


async def test_out_of_range_timestamps_are_partly_rejected(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    payload = export(
        span(trace, parent=new_span_id(), start_ns=NOW_NS() - 72 * HOUR_NS),
        span(trace, parent=new_span_id(), start_ns=NOW_NS() + HOUR_NS),
        span(trace, parent=new_span_id()),
        span(trace, parent=new_span_id(), start_ns=10**30),
    )
    response = await send(client, key, payload)
    assert response.status_code == 200
    partial = response.json()["partialSuccess"]
    assert partial["rejectedSpans"] == 3
    assert "48 hours" in partial["errorMessage"] and "invalid timestamp" in partial["errorMessage"]
    assert len(await spans_for(db, trace)) == 1


async def test_malformed_spans_are_counted_as_rejected(client: httpx.AsyncClient, key: str) -> None:
    payload = export(span(new_trace_id()), {"traceId": "short", "spanId": "x"})
    response = await send(client, key, payload)
    assert response.json()["partialSuccess"]["rejectedSpans"] == 1


async def test_sdk_spans_use_the_registered_agent(
    client: httpx.AsyncClient, key: str, org: CreatedOrg, db: AsyncSession
) -> None:
    registered = await client.post(
        "/v1/agents", json={"name": "sdk-bot"}, headers={"Authorization": f"Bearer {key}"}
    )
    agent_id = registered.json()["agent_id"]
    trace = new_trace_id()
    resource = {"service.name": "sdk-bot", "haltwatch.agent.id": agent_id}
    await send(client, key, export(span(trace), resource=resource))
    assert str((await run_for(db, trace)).agent_id) == agent_id
    count = await db.scalar(
        select(func.count()).select_from(Agent).where(Agent.workspace_id == org.workspace_id)
    )
    assert count == 1


async def test_unknown_or_foreign_agent_ids_are_rejected(
    client: httpx.AsyncClient, key: str, make_org: MakeOrg, db: AsyncSession
) -> None:
    other = await make_org()
    foreign = Agent(
        workspace_id=other.workspace_id, name="theirs", connection="sdk", lifecycle="short_lived"
    )
    db.add(foreign)
    await db.flush()
    for agent_id in (str(uuid.uuid4()), str(foreign.id), "not-a-uuid"):
        trace = new_trace_id()
        response = await send(
            client, key, export(span(trace), resource={"haltwatch.agent.id": agent_id})
        )
        assert response.json()["partialSuccess"]["rejectedSpans"] == 1
        assert await spans_for(db, trace) == []


async def test_agent_cap_rejects_only_new_agents(
    client: httpx.AsyncClient, key: str, org: CreatedOrg, db: AsyncSession
) -> None:
    for n in range(MAX_AGENTS_PER_WORKSPACE):
        db.add(
            Agent(
                workspace_id=org.workspace_id,
                name=f"agent-{n}",
                connection="otel",
                lifecycle="short_lived",
            )
        )
    await db.flush()
    known, unknown = new_trace_id(), new_trace_id()
    payload = {
        "resourceSpans": export(span(unknown), resource={"service.name": "newcomer"})[
            "resourceSpans"
        ]
        + export(span(known), resource={"service.name": "agent-3"})["resourceSpans"]
    }
    response = await send(client, key, payload)
    partial = response.json()["partialSuccess"]
    assert partial["rejectedSpans"] == 1 and "agent limit" in partial["errorMessage"]
    assert len(await spans_for(db, known)) == 1


@pytest.mark.parametrize(
    ("resource", "name"),
    [
        ({"gen_ai.agent.name": "named", "service.name": "svc"}, "named"),
        ({"service.name": "svc"}, "svc"),
        ({}, "unknown_service"),
        ({"service.name": "  \x00  "}, "unknown_service"),
        ({"service.name": "bot\ud800"}, "bot?"),
    ],
)
async def test_agent_names(
    client: httpx.AsyncClient,
    key: str,
    org: CreatedOrg,
    db: AsyncSession,
    resource: dict[str, Any],
    name: str,
) -> None:
    await send(client, key, export(span(new_trace_id()), resource=resource))
    names = set(await db.scalars(select(Agent.name).where(Agent.workspace_id == org.workspace_id)))
    assert names == {name}


async def test_a_lone_surrogate_in_an_agent_name_does_not_fail_the_export(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    good, bad = new_trace_id(), new_trace_id()
    payload = {
        "resourceSpans": export(span(bad), resource={"service.name": "bot\ud800"})["resourceSpans"]
        + export(span(good), resource={"service.name": "fine"})["resourceSpans"]
    }
    response = await send(client, key, payload)
    assert response.status_code == 200, response.text
    assert len(await spans_for(db, good)) == 1 and len(await spans_for(db, bad)) == 1


async def test_the_same_span_ids_in_two_workspaces_are_both_stored(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org_a, org_b = await make_org(), await make_org()
    key_a, key_b = await make_api_key(org_a), await make_api_key(org_b)
    trace, root = new_trace_id(), new_span_id()
    start = NOW_NS() - 60 * 10**9
    payload = export(
        span(trace, span_id=root, start_ns=start, status=1),
        model_span(trace, parent=root, start_ns=start, span_id="a" * 16),
    )
    for api_key in (key_a, key_b):
        response = await send(client, api_key, payload)
        assert response.status_code == 200 and response.json() == {}
    runs = list(await db.scalars(select(Run).where(Run.trace_id == trace)))
    assert {r.workspace_id for r in runs} == {org_a.workspace_id, org_b.workspace_id}
    for run in runs:
        await db.refresh(run)
        assert (run.model_calls, run.tokens_in, run.status) == (1, 1000, "succeeded")
    assert len(await spans_for(db, trace)) == 4


async def test_workspaces_are_isolated(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org_a, org_b = await make_org(), await make_org()
    key_a, key_b = await make_api_key(org_a), await make_api_key(org_b)
    trace = new_trace_id()
    await send(client, key_a, export(span(trace, span_id="1" * 16)))
    await send(client, key_b, export(span(trace, span_id="2" * 16)))
    runs = list(await db.scalars(select(Run).where(Run.trace_id == trace)))
    assert {r.workspace_id for r in runs} == {org_a.workspace_id, org_b.workspace_id}
    for run in runs:
        agent = await db.get_one(Agent, run.agent_id)
        assert agent.workspace_id == run.workspace_id


async def test_values_postgres_cannot_hold_are_stored_sanitized(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    payload = export(span(trace, name="bad\x00name", attributes={"x": float("nan"), "y": "a\x00b"}))
    response = await send(client, key, payload)
    assert response.status_code == 200, response.text
    [stored] = await spans_for(db, trace)
    assert stored.name == "badname"
    assert stored.attributes == {"x": "nan", "y": "ab"}


async def test_a_full_batch_of_5000_spans_is_accepted(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, root = new_trace_id(), new_span_id()
    spans = [model_span(trace, parent=root, tokens_in=1, tokens_out=1) for _ in range(5000)]
    response = await send(client, key, export(*spans))
    assert response.status_code == 200, response.text
    run = await run_for(db, trace)
    assert run.model_calls == 5000


async def test_absurd_token_counts_are_capped(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    await send(client, key, export(model_span(trace, parent=new_span_id(), tokens_in=10**12)))
    [stored] = await spans_for(db, trace)
    assert stored.tokens_in == 2**31 - 1


async def test_absurd_costs_are_clamped_not_a_500(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    db.add(
        ModelPrice(
            provider="openai",
            model="gold-plated",
            input_per_mtok_usd=Decimal(1_000_000),
            output_per_mtok_usd=Decimal(1_000_000),
            source="litellm",
            valid_from=utcnow() - timedelta(days=1),
        )
    )
    await db.flush()
    trace, root = new_trace_id(), new_span_id()
    huge = 2**31 - 1

    def call() -> dict[str, Any]:
        return model_span(trace, parent=root, model="gold-plated", tokens_in=huge, tokens_out=huge)

    response = await send(client, key, export(call(), call(), call()))
    assert response.status_code == 200, response.text
    run = await run_for(db, trace)
    assert run.cost_usd == Decimal("9999999999.99999999")
    assert (await send(client, key, export(call()))).status_code == 200
    assert (await run_for(db, trace)).cost_usd == Decimal("9999999999.99999999")


async def test_unpriced_models_still_count_tokens(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    await send(client, key, export(model_span(trace, parent=new_span_id(), model="mystery-model")))
    [stored] = await spans_for(db, trace)
    assert not stored.priced and stored.cost_usd is None
    assert (await run_for(db, trace)).tokens_in == 1000


async def test_request_errors(client: httpx.AsyncClient, key: str, app: FastAPI) -> None:
    payload = export(span(new_trace_id()))
    no_key = await client.post(
        "/v1/traces", content=body(payload), headers={"Content-Type": "application/json"}
    )
    assert no_key.status_code == 401
    assert (await send(client, key, payload, content_type="text/plain")).status_code == 415
    malformed = await send(client, key, b"{not json")
    assert malformed.status_code == 400
    assert malformed.json()["error"]["code"] == "bad_request"
    too_many = export(*[span(new_trace_id()) for _ in range(5001)])
    big = await send(client, key, too_many)
    assert big.status_code == 413 and big.json()["error"]["code"] == "payload_too_large"


async def test_gzip_bodies_are_accepted(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace = new_trace_id()
    compressed = gzip.compress(body(export(span(trace))))
    response = await send(client, key, compressed, headers={"Content-Encoding": "gzip"})
    assert response.status_code == 200
    assert len(await spans_for(db, trace)) == 1


async def test_rate_limit(client: httpx.AsyncClient, key: str, app: FastAPI) -> None:
    app.state.ingest_limiter = TokenBucketLimiter(rate=1, capacity=2)
    payload = export(span(new_trace_id()), span(new_trace_id()))
    assert (await send(client, key, payload)).status_code == 200
    refused = await send(client, key, payload)
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) >= 1


async def test_protobuf_in_protobuf_out(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    request = ExportTraceServiceRequest()
    resource_spans = request.resource_spans.add()
    scope = resource_spans.scope_spans.add()
    good = scope.spans.add()
    trace = new_trace_id()
    good.trace_id = bytes.fromhex(trace)
    good.span_id = bytes.fromhex(new_span_id())
    good.name = "pb"
    good.start_time_unix_nano = NOW_NS() - 10**9
    good.end_time_unix_nano = NOW_NS()
    bad = scope.spans.add()
    bad.trace_id = b"\x01"
    response = await send(
        client, key, request.SerializeToString(), content_type="application/x-protobuf"
    )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-protobuf"
    decoded = ExportTraceServiceResponse.FromString(response.content)
    assert decoded.partial_success.rejected_spans == 1
    assert len(await spans_for(db, trace)) == 1


async def test_database_outage_is_a_503(
    client: httpx.AsyncClient, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*args: object, **kwargs: object) -> None:
        raise OperationalError("SELECT 1", {}, ConnectionRefusedError("database is down"))

    monkeypatch.setattr("haltwatch_server.api.agent.ingest", down)
    response = await send(client, key, export(span(new_trace_id())))
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "5"
    assert response.json()["error"]["code"] == "unavailable"


async def test_statement_timeouts_count_as_unavailable(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.begin()
        await conn.execute(text("SET LOCAL statement_timeout = '50ms'"))
        with pytest.raises(DBAPIError) as caught:
            await conn.execute(text("SELECT pg_sleep(1)"))
        await conn.rollback()
    assert is_unavailable(caught.value)
    assert not is_unavailable(ValueError("a bug"))


class _Sqlstate(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def test_is_unavailable_classification() -> None:
    assert is_unavailable(PoolTimeoutError("pool exhausted"))
    assert is_unavailable(ConnectionRefusedError("down"))
    assert is_unavailable(DBAPIError("SELECT 1", {}, _Sqlstate("40P01")))
    assert is_unavailable(DBAPIError("SELECT 1", {}, _Sqlstate("40001")))
    assert is_unavailable(DBAPIError("INSERT", {}, _Sqlstate("23514")))  # no partition yet
    assert not is_unavailable(FileNotFoundError("nope"))
    assert not is_unavailable(PermissionError("nope"))
    assert not is_unavailable(IntegrityError("INSERT", {}, _Sqlstate("23505")))


async def test_a_non_unavailable_database_error_is_a_500(
    client: httpx.AsyncClient, key: str, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise IntegrityError("INSERT", {}, _Sqlstate("23505"))

    monkeypatch.setattr("haltwatch_server.api.agent.ingest", broken)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as quiet:
        response = await send(quiet, key, export(span(new_trace_id())))
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "Retry-After" not in response.headers


async def test_a_span_with_a_remote_parent_closes_the_run(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, entry = new_trace_id(), new_span_id()
    remote_parent = new_span_id()  # lives in the calling service, never sent here
    entry_span = span(trace, span_id=entry, parent=remote_parent, status=1)
    entry_span["flags"] = 0x300
    await send(client, key, export(entry_span, model_span(trace, parent=entry)))
    run = await run_for(db, trace)
    assert run.status == "succeeded"
    assert run.ended_at is not None


async def test_a_missing_local_parent_still_leaves_the_run_running(
    client: httpx.AsyncClient, key: str, db: AsyncSession
) -> None:
    trace, entry = new_trace_id(), new_span_id()
    entry_span = span(trace, span_id=entry, parent=new_span_id(), status=1)
    entry_span["flags"] = 0x100  # parent known to be local, just not arrived yet
    await send(client, key, export(entry_span))
    assert (await run_for(db, trace)).status == "running"
