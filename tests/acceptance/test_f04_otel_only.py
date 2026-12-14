"""F4: an agent that only emits standard OTel GenAI traces shows up with runs, tokens and
cost, without the Haltwatch SDK."""

import json
import secrets
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import CheckStart, Owner
from stack import Stack, items

pytestmark = pytest.mark.acceptance
ID = "F4"
FIXTURE = Path(__file__).parent / "fixtures" / "genai_trace.json"
AGENT = "otel-genai-agent"  # the fixture's name; each run renames it to AGENT-<hex>


def _attributes(span: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in span["attributes"]:
        value = item["value"]
        out[item["key"]] = next(iter(value.values()))
    return out


def _rename(attributes: list[dict[str, Any]], name: str) -> None:
    for item in attributes:
        if item["key"] in ("service.name", "gen_ai.agent.name"):
            assert item["value"]["stringValue"] == AGENT
            item["value"]["stringValue"] = name


def fresh_trace(agent: str) -> tuple[dict[str, Any], str, int, int]:
    """The fixture under a new agent name and trace ID, its times moved to just now (ingest
    keeps the last 48 hours). Returns it, the trace ID and the chat span's tokens."""
    trace = json.loads(FIXTURE.read_text())
    _rename(trace["resourceSpans"][0]["resource"]["attributes"], agent)
    spans = trace["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for span in spans:
        _rename(span["attributes"], agent)
    trace_id = secrets.token_hex(16)
    earliest = min(int(s["startTimeUnixNano"]) for s in spans)
    shift = time.time_ns() - 3_000_000_000 - earliest
    for span in spans:
        span["traceId"] = trace_id
        span["startTimeUnixNano"] = str(int(span["startTimeUnixNano"]) + shift)
        span["endTimeUnixNano"] = str(int(span["endTimeUnixNano"]) + shift)
    chat = next(s for s in spans if "parentSpanId" in s)
    attributes = _attributes(chat)
    tokens_in = int(attributes["gen_ai.usage.input_tokens"])
    tokens_out = int(attributes["gen_ai.usage.output_tokens"])
    return trace, trace_id, tokens_in, tokens_out


def agent_named(owner: Owner, name: str) -> dict[str, Any] | None:
    ws = f"/api/workspaces/{owner.workspace_id}"
    return next((a for a in items(owner.client, f"{ws}/agents") if a["name"] == name), None)


def find_run(
    owner: Owner, agent_name: str, trace_id: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    ws = f"/api/workspaces/{owner.workspace_id}"
    agent = agent_named(owner, agent_name)
    if agent is None:
        return None
    runs = owner.client.get(f"{ws}/runs", params={"agent_id": agent["id"]}).json()["items"]
    run = next((r for r in runs if r["trace_id"] == trace_id), None)
    if run is None or run["status"] == "running":
        return None
    return agent, run


def test_f4_otel_only_agent_shows_runs_tokens_and_cost(
    stack: Stack, owner: Owner, agent_key: str, check: CheckStart
) -> None:
    assert FIXTURE.stat().st_size < 3072, "the fixture should stay under 3 KB"
    agent_name = f"{AGENT}-{secrets.token_hex(3)}"
    assert agent_named(owner, agent_name) is None, f"{agent_name} exists before the POST"
    trace, trace_id, tokens_in, tokens_out = fresh_trace(agent_name)

    with check(ID, "POST the GenAI OTLP/JSON fixture to /v1/traces with an API key") as c:
        reply = httpx.post(
            f"{stack.url}/v1/traces",
            content=json.dumps(trace),
            headers={"Authorization": f"Bearer {agent_key}", "Content-Type": "application/json"},
            timeout=15,
        )
        assert reply.status_code == 200, f"HTTP {reply.status_code}: {reply.text[:300]}"
        assert "partialSuccess" not in reply.json(), reply.text[:300]
        c.evidence = (
            f"HTTP 200, no rejected spans; trace {trace_id} (2 spans, {FIXTURE.name}) as "
            f"{agent_name}, an agent name that didn't exist before the POST"
        )

    found = None
    deadline = time.monotonic() + 10
    while found is None and time.monotonic() < deadline:
        found = find_run(owner, agent_name, trace_id)
        if found is None:
            time.sleep(0.25)

    with check(ID, "The run shows with the chat span's token counts") as c:
        assert found is not None, "no finished run for the trace within 10 s"
        agent, run = found
        assert (run["tokens_in"], run["tokens_out"]) == (tokens_in, tokens_out)
        assert run["model_calls"] == 1 and run["status"] == "succeeded"
        c.evidence = (
            f"run {run['id']} {run['status']}: tokens_in={run['tokens_in']}, "
            f"tokens_out={run['tokens_out']}, model_calls={run['model_calls']}"
        )

    with check(ID, "The run has a non-zero cost, from the model price table") as c:
        cost = Decimal(str(run["cost_usd"]))
        assert cost > 0, f"cost_usd = {cost}"
        assert run["unpriced_spans"] == 0
        c.evidence = f"cost_usd = {cost} USD for gpt-4o-mini, 0 unpriced spans"

    with check(ID, "The agent is watch-only (connected by OTel, not the SDK)") as c:
        assert agent["name"] == agent_name
        assert agent["connection"] == "otel", f"connection = {agent['connection']}"
        assert agent["sdk_version"] is None
        c.evidence = (
            f"agent {agent_name} ({agent['id']}), created by this OTLP POST: connection=otel, "
            "sdk_version=null; the agent page shows \"Watch only\" for connection != 'sdk' "
            "(control-bar.tsx)"
        )
