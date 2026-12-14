"""F4: an agent that only emits OpenTelemetry (a recorded Pydantic AI run) shows up with its
run, tokens and cost through /v1/traces, without the Haltwatch SDK."""

import json
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, ModelPrice, Run, Span
from haltwatch_server.onboarding import CreatedOrg

FIXTURE = Path(__file__).parent / "fixtures" / "otlp" / "pydantic_ai.json"
INPUT_PRICE, OUTPUT_PRICE = Decimal("0.15"), Decimal("0.60")  # USD per million tokens


@pytest.fixture
async def org(make_org: MakeOrg) -> CreatedOrg:
    return await make_org()


@pytest.fixture
async def key(org: CreatedOrg, make_api_key: MakeApiKey) -> str:
    return await make_api_key(org)


@pytest.fixture(autouse=True)
async def gpt4o_mini_price(db: AsyncSession) -> None:
    db.add(
        ModelPrice(
            provider="openai",
            model="gpt-4o-mini",
            input_per_mtok_usd=INPUT_PRICE,
            output_per_mtok_usd=OUTPUT_PRICE,
            cached_input_per_mtok_usd=Decimal("0.075"),
            source="litellm",
            valid_from=utcnow() - timedelta(days=1),
        )
    )
    await db.flush()


def recorded_now() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The fixture with its timestamps moved to a minute ago (ingest refuses old spans)."""
    payload = json.loads(FIXTURE.read_text())
    spans = [s for r in payload["resourceSpans"] for sc in r["scopeSpans"] for s in sc["spans"]]
    shift = time.time_ns() - 60 * 10**9 - max(int(s["endTimeUnixNano"]) for s in spans)
    for span in spans:
        span["startTimeUnixNano"] = str(int(span["startTimeUnixNano"]) + shift)
        span["endTimeUnixNano"] = str(int(span["endTimeUnixNano"]) + shift)
    return payload, spans


def attribute(span: dict[str, Any], key: str) -> Any:
    for item in span.get("attributes", []):
        if item["key"] == key:
            return next(iter(item["value"].values()))
    return None


async def test_a_pydantic_ai_otel_run_shows_up_with_tokens_and_cost(
    client: httpx.AsyncClient, key: str, org: CreatedOrg, db: AsyncSession
) -> None:
    payload, spans = recorded_now()
    response = await client.post(
        "/v1/traces",
        content=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {}

    agent = (await db.scalars(select(Agent).where(Agent.workspace_id == org.workspace_id))).one()
    assert (agent.name, agent.connection) == ("pydantic-ai-otel", "otel")

    models = [s for s in spans if attribute(s, "gen_ai.operation.name") == "chat"]
    tokens_in = [int(attribute(s, "gen_ai.usage.input_tokens")) for s in models]
    tokens_out = [int(attribute(s, "gen_ai.usage.output_tokens")) for s in models]
    cost = sum(
        (Decimal(i) * INPUT_PRICE + Decimal(o) * OUTPUT_PRICE) / Decimal(10**6)
        for i, o in zip(tokens_in, tokens_out, strict=True)
    )
    run = (await db.scalars(select(Run).where(Run.agent_id == agent.id))).one()
    await db.refresh(run)
    assert run.status == "succeeded"
    assert (run.model_calls, run.tool_calls) == (2, 1)
    assert (run.tokens_in, run.tokens_out) == (sum(tokens_in), sum(tokens_out))
    assert run.cost_usd == cost.quantize(Decimal("0.00000001"))

    stored = list(await db.scalars(select(Span).where(Span.run_id == run.id)))
    [tool] = [s for s in stored if s.kind == "tool"]
    assert tool.tool_name == "lookup_order" and tool.tool_input_fp is not None
    for span in stored:
        assert "gen_ai.tool.call.arguments" not in span.attributes
        assert "gen_ai.tool.call.result" not in span.attributes
