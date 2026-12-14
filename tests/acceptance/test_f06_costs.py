"""F6: each model call is priced from a model price table; cost rolls up per run, agent, day
and workspace. Exact, in USD, with Decimal.

The runs are every finished run in the demo workspace when this runs: the demo's framework
samples (the F3 agents), plus F2's plain-Python agent and F4's OTel-only agent when those
checks ran first.
"""

import re
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from conftest import CheckStart, Owner, Psql
from stack import items

pytestmark = pytest.mark.acceptance
ID = "F6"
PER_MILLION = Decimal(1_000_000)
QUANTUM = Decimal("0.00000001")  # spans.cost_usd is NUMERIC(18, 8)
# The span attributes ingest reads cached and cache-write input tokens from.
CACHED_KEYS = (
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.cached_input_tokens",
    "llm.token_count.prompt_details.cache_read",
)
WRITE_KEYS = (
    "gen_ai.usage.cache_creation.input_tokens",
    "gen_ai.usage.cache_creation_input_tokens",
)
PROVIDER_PREFERENCE = ("openai", "anthropic", "gemini", "vertex_ai", "mistral")
DATE_SUFFIX = re.compile(r"(?:[-@]\d{4}-\d{2}-\d{2}|[-@]\d{8})$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9._:@/-]+$")
# The SDK's stops (haltwatch.errors). A model call the gate refused never reached the model:
# the SDK still records its span, with this error type and no token counts, so there is
# nothing to price. Any other model span without a price fails F6.
REFUSED_BEFORE_CALL = frozenset(
    {"BudgetExceeded", "AgentPaused", "AgentKilled", "HaltwatchUnavailable"}
)


def dec(value: Any) -> Decimal:
    return Decimal(str(value))


@dataclass(frozen=True)
class PriceRow:
    provider: str
    model: str
    workspace_id: str  # "" for a global price
    valid_from: datetime
    input: Decimal
    output: Decimal
    cached: Decimal | None
    write: Decimal | None


def _names(model: str) -> list[str]:
    name = model.strip().lower().removeprefix("models/")
    if "/" in name:
        name = name.split("/", 1)[1]
    stripped = DATE_SUFFIX.sub("", name)
    return [name] if stripped == name else [name, stripped]


def load_prices(psql: Psql, models: set[str]) -> list[PriceRow]:
    names = sorted({n for m in models for n in _names(m)})
    assert all(SAFE_NAME.match(n) for n in names), names
    if not names:
        return []
    listed = ", ".join(f"'{n}'" for n in names)
    out = psql(
        "SELECT provider, model, coalesce(workspace_id::text, ''), "
        "to_char(valid_from AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US+00:00'), "
        "input_per_mtok_usd, output_per_mtok_usd, "
        "coalesce(cached_input_per_mtok_usd::text, ''), "
        "coalesce(cache_write_input_per_mtok_usd::text, '') "
        f"FROM model_prices WHERE model IN ({listed})"
    )
    rows = []
    for line in out.splitlines():
        provider, model, ws, valid, inp, outp, cached, write = line.split("|")
        rows.append(
            PriceRow(
                provider, model, ws, datetime.fromisoformat(valid), dec(inp), dec(outp),
                dec(cached) if cached else None, dec(write) if write else None,
            )
        )  # fmt: skip
    return rows


def price_at(
    rows: list[PriceRow], model: str, provider: str | None, workspace_id: str, at: datetime
) -> PriceRow | None:
    """The row valid at `at`: the workspace's override, else the global price (then the same
    for the model without a date suffix); among providers, the span's own, else the maker."""
    for name in _names(model):
        for scope in (workspace_id, ""):
            valid = [r for r in rows if r.model == name and r.workspace_id == scope]
            valid = [r for r in valid if r.valid_from <= at]
            if not valid:
                continue
            latest: dict[str, PriceRow] = {}
            for row in valid:
                if row.provider not in latest or row.valid_from > latest[row.provider].valid_from:
                    latest[row.provider] = row
            wanted = (provider or "").strip().lower()
            if wanted:
                if wanted in latest:
                    return latest[wanted]
                for p in sorted(latest):
                    if p in wanted or wanted in p:
                        return latest[p]
            for p in PROVIDER_PREFERENCE:
                if p in latest:
                    return latest[p]
            return latest[min(latest)]
    return None


def _count(attributes: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        if isinstance(attributes.get(key), int):
            return int(attributes[key])
    return 0


def expected_cost(row: PriceRow, span: dict[str, Any]) -> Decimal:
    inputs = span["tokens_in"] or 0
    cached = min(_count(span["attributes"], CACHED_KEYS), inputs)
    written = min(_count(span["attributes"], WRITE_KEYS), inputs - cached)
    cached_rate = row.cached if row.cached is not None else row.input
    write_rate = row.write if row.write is not None else row.input
    total = (
        (inputs - cached - written) * row.input
        + cached * cached_rate
        + written * write_rate
        + (span["tokens_out"] or 0) * row.output
    ) / PER_MILLION
    return total.quantize(QUANTUM)


def _snapshot(owner: Owner, zone: ZoneInfo) -> tuple[list[dict[str, Any]], Any, Any] | None:
    """Runs plus both cost reports, read while no run changed (the demo keeps running)."""
    ws = f"/api/workspaces/{owner.workspace_id}"
    before = list(items(owner.client, f"{ws}/runs"))
    days = [datetime.fromisoformat(r["started_at"]).astimezone(zone).date() for r in before]
    span = {"from": min(days).isoformat(), "to": max(days).isoformat()}
    by_agent = owner.client.get(f"{ws}/costs", params={**span, "group_by": "agent"})
    by_day = owner.client.get(f"{ws}/costs", params=span)
    by_agent.raise_for_status()
    by_day.raise_for_status()
    after = list(items(owner.client, f"{ws}/runs"))

    def key(runs: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
        return [(r["id"], r["status"], str(r["cost_usd"])) for r in runs]

    if key(before) != key(after):
        return None
    return before, by_agent.json(), by_day.json()


def test_f6_costs_priced_and_rolled_up_exactly(owner: Owner, psql: Psql, check: CheckStart) -> None:
    ws = f"/api/workspaces/{owner.workspace_id}"
    workspace = owner.client.get(ws).json()
    zone = ZoneInfo(workspace["time_zone"])
    agents = {a["id"]: a["name"] for a in items(owner.client, f"{ws}/agents")}
    finished = [r for r in items(owner.client, f"{ws}/runs") if r["status"] != "running"]
    assert finished, "no finished runs to check"
    details = {r["id"]: owner.client.get(f"{ws}/runs/{r['id']}").json() for r in finished}
    models = {
        s["model"]
        for d in details.values()
        for s in d["spans"]
        if s["kind"] == "model" and s["model"]
    }
    prices = load_prices(psql, models)

    how = (
        "Every model span's cost = its tokens × the price row valid at its start "
        "time (model_prices via psql), exactly in USD"
    )
    with check(ID, how) as c:
        priced, unpriced, refused, wrong = 0, [], [], []
        used: Counter[str] = Counter()
        for detail in details.values():
            for span in detail["spans"]:
                if span["kind"] != "model":
                    assert span["cost_usd"] is None, f"a {span['kind']} span has a cost"
                    continue
                at = datetime.fromisoformat(span["start_time"])
                row = price_at(
                    prices, span["model"] or "", span["provider"], owner.workspace_id, at
                )
                has_tokens = span["tokens_in"] is not None or span["tokens_out"] is not None
                agent = agents.get(detail["run"]["agent_id"], detail["run"]["agent_id"])
                where = (
                    f"span {span['span_id']} model={span['model']!r} "
                    f"provider={span['provider']!r} tokens={span['tokens_in']}/"
                    f"{span['tokens_out']} agent={agent} trace={span['trace_id']}"
                )
                stop = span["attributes"].get("error.type")
                if not has_tokens and span["status"] == "error" and stop in REFUSED_BEFORE_CALL:
                    if span["priced"] or span["cost_usd"] is not None:
                        wrong.append(f"{where}: refused before the call, yet priced")
                    refused.append(f"{agent} {span['model']} ({stop}, trace {span['trace_id']})")
                    continue
                if row is None or not has_tokens:
                    reason = "no price row" if row is None else "no token counts"
                    unpriced.append(f"{where} ({reason})")
                    continue
                want = expected_cost(row, span)
                got = None if span["cost_usd"] is None else dec(span["cost_usd"])
                if got != want:
                    wrong.append(f"{span['span_id']} {span['model']}: {got} != {want}")
                priced += 1
                used[f"{row.provider}/{row.model} in {row.input} out {row.output} per Mtok"] += 1
        assert priced > 0, "no priced model span"
        c.evidence = (
            f"{priced} priced model spans in {len(details)} finished runs match, "
            f"{len(unpriced)} unpriced; price rows used: "
            + "; ".join(f"{k} ×{n}" for k, n in sorted(used.items()))
            + f"; {len(refused)} refused by the gate before reaching the model (no tokens, "
            "no cost): " + ("; ".join(refused) or "none")
        )
        # Every model call must be priced (F6): an unpriced one fails, named.
        assert not unpriced, f"{len(unpriced)} unpriced model spans: {'; '.join(unpriced[:5])}"
        assert not wrong, f"{len(wrong)} wrong: {wrong[:5]}"

    with check(ID, "Each run's cost = the sum of its spans' costs") as c:
        wrong = []
        for run_id, detail in details.items():
            if detail["spans_truncated"]:
                continue
            spans_sum = sum(
                (dec(s["cost_usd"]) for s in detail["spans"] if s["cost_usd"]), Decimal(0)
            )
            if dec(detail["run"]["cost_usd"]) != spans_sum:
                wrong.append(f"{run_id}: run {detail['run']['cost_usd']} != spans {spans_sum}")
        names = sorted({agents.get(d["run"]["agent_id"], "?") for d in details.values()})
        total = sum((dec(d["run"]["cost_usd"]) for d in details.values()), Decimal(0))
        c.evidence = f"{len(details)} runs, {total} USD in all, agents: {', '.join(names)}"
        assert not wrong, f"{len(wrong)} wrong: {wrong[:5]}"

    snapshot = None
    for _ in range(40):
        snapshot = _snapshot(owner, zone)
        if snapshot is not None:
            break
        time.sleep(0.3)
    assert snapshot is not None, "the runs never held still long enough to compare"
    runs, by_agent, by_day = snapshot
    agent_day: dict[tuple[date, str], list[Decimal]] = defaultdict(list)
    for run in runs:
        day = datetime.fromisoformat(run["started_at"]).astimezone(zone).date()
        agent_day[(day, run["agent_id"])].append(dec(run["cost_usd"]))

    with check(ID, "Agent totals (/costs?group_by=agent, per day) = the sums of their runs") as c:
        reported = {
            (date.fromisoformat(r["day"]), r["agent_id"]): (dec(r["cost_usd"]), r["runs"])
            for r in by_agent["rows"]
        }
        expected = {k: (sum(v, Decimal(0)), len(v)) for k, v in agent_day.items()}
        assert reported == expected, _diff(reported, expected)
        per_agent: dict[str, Decimal] = defaultdict(Decimal)
        for (_, agent_id), (cost, _n) in reported.items():
            per_agent[agent_id] += cost
        c.evidence = f"{len(reported)} agent-day rows equal; " + ", ".join(
            f"{agents.get(a, a)} {v}"
            for a, v in sorted(per_agent.items(), key=lambda i: agents.get(i[0], ""))
        )

    with check(ID, "Day totals (/costs, workspace time zone) = the sums of their runs") as c:
        day_sums: dict[date, list[Decimal]] = defaultdict(list)
        for (day, _), costs in agent_day.items():
            day_sums[day] += costs
        reported_days = {
            date.fromisoformat(r["day"]): (dec(r["cost_usd"]), r["runs"]) for r in by_day["rows"]
        }
        expected_days = {d: (sum(v, Decimal(0)), len(v)) for d, v in day_sums.items()}
        assert reported_days == expected_days, _diff(reported_days, expected_days)
        c.evidence = f"time zone {by_day['time_zone']}: " + ", ".join(
            f"{d} {cost} USD / {n} runs" for d, (cost, n) in sorted(reported_days.items())
        )

    with check(ID, "The workspace total = the sum of all its runs") as c:
        total_runs = sum((dec(r["cost_usd"]) for r in runs), Decimal(0))
        total_days = sum((dec(r["cost_usd"]) for r in by_day["rows"]), Decimal(0))
        total_agents = sum((dec(r["cost_usd"]) for r in by_agent["rows"]), Decimal(0))
        assert total_runs == total_days == total_agents, (total_runs, total_days, total_agents)
        c.evidence = f"{total_runs} USD over {len(runs)} runs = Σ day rows = Σ agent rows"


def _diff(reported: dict[Any, Any], expected: dict[Any, Any]) -> str:
    keys = sorted(set(reported) | set(expected), key=str)
    lines = [
        f"{k}: reported {reported.get(k)} vs runs {expected.get(k)}"
        for k in keys
        if reported.get(k) != expected.get(k)
    ]
    return "; ".join(lines[:5])
