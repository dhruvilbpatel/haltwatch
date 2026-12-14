import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import ModelPrice
from haltwatch_server.pricing.litellm import LiteLLMFormatError, parse_litellm
from haltwatch_server.pricing.lookup import (
    Price,
    PriceBook,
    PriceCache,
    compute_cost,
    normalize_model,
    without_date_suffix,
)
from haltwatch_server.pricing.snapshot import SNAPSHOT_PATH, load_snapshot_if_empty

WS = uuid.UUID("00000000-0000-7000-8000-000000000001")
OTHER_WS = uuid.UUID("00000000-0000-7000-8000-000000000002")
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def price(
    model: str = "gpt-4o",
    provider: str = "openai",
    inp: str = "2.5",
    out: str = "10",
    cached: str | None = "1.25",
    write: str | None = None,
    workspace_id: uuid.UUID | None = None,
    valid_from: datetime = T0,
) -> Price:
    return Price(
        provider=provider,
        model=model,
        input_per_mtok=Decimal(inp),
        output_per_mtok=Decimal(out),
        cached_input_per_mtok=Decimal(cached) if cached is not None else None,
        cache_write_input_per_mtok=Decimal(write) if write is not None else None,
        workspace_id=workspace_id,
        valid_from=valid_from,
    )


@pytest.mark.parametrize(
    ("name", "normalized"),
    [
        ("GPT-4o", "gpt-4o"),
        ("openai/gpt-4o", "gpt-4o"),
        ("models/gemini-1.5-pro", "gemini-1.5-pro"),
        ("  claude-3-5-sonnet-20241022 ", "claude-3-5-sonnet-20241022"),
    ],
)
def test_normalize_model(name: str, normalized: str) -> None:
    assert normalize_model(name) == normalized


@pytest.mark.parametrize(
    ("model", "stripped"),
    [
        ("gpt-4o-2024-08-06", "gpt-4o"),
        ("claude-3-5-sonnet-20241022", "claude-3-5-sonnet"),
        ("claude-3-5-sonnet@20241022", "claude-3-5-sonnet"),
        ("gpt-4o", None),
    ],
)
def test_without_date_suffix(model: str, stripped: str | None) -> None:
    assert without_date_suffix(model) == stripped


def test_override_beats_global_and_other_workspaces_are_ignored() -> None:
    book = PriceBook(
        [
            price(inp="2.5"),
            price(inp="1.0", workspace_id=WS),
            price(inp="0.1", workspace_id=OTHER_WS),
        ]
    )
    found = book.find("gpt-4o", provider="openai", workspace_id=WS, at=T0 + timedelta(days=1))
    assert found is not None and found.input_per_mtok == Decimal("1.0")
    other = book.find("gpt-4o", provider=None, workspace_id=uuid.uuid4(), at=T0)
    assert other is not None and other.input_per_mtok == Decimal("2.5")


def test_price_valid_at_the_spans_time_is_used() -> None:
    later = T0 + timedelta(days=10)
    book = PriceBook([price(inp="5"), price(inp="2.5", valid_from=later)])
    before = book.find("gpt-4o", provider="openai", workspace_id=WS, at=T0 + timedelta(days=1))
    after = book.find("gpt-4o", provider="openai", workspace_id=WS, at=later + timedelta(days=1))
    assert before is not None and before.input_per_mtok == Decimal("5")
    assert after is not None and after.input_per_mtok == Decimal("2.5")
    assert book.find("gpt-4o", provider=None, workspace_id=WS, at=T0 - timedelta(days=1)) is None


def test_date_suffix_fallback_and_provider_prefix() -> None:
    book = PriceBook([price()])
    found = book.find("openai/gpt-4o-2024-08-06", provider=None, workspace_id=WS, at=T0)
    assert found is not None and found.model == "gpt-4o"


def test_matching_provider_wins_then_preference_order() -> None:
    book = PriceBook([price(provider="azure", inp="9"), price(provider="openai", inp="2.5")])
    azure = book.find("gpt-4o", provider="azure", workspace_id=WS, at=T0)
    assert azure is not None and azure.provider == "azure"
    default = book.find("gpt-4o", provider=None, workspace_id=WS, at=T0)
    assert default is not None and default.provider == "openai"
    gemini = PriceBook(
        [
            price("gemini-2.0-flash", provider="gemini"),
            price("gemini-2.0-flash", provider="vertex_ai"),
        ]
    )
    found = gemini.find("gemini-2.0-flash", provider="gcp.gemini", workspace_id=WS, at=T0)
    assert found is not None and found.provider == "gemini"


def test_unknown_model() -> None:
    assert PriceBook([price()]).find("mystery", provider=None, workspace_id=WS, at=T0) is None


def test_cache_writes_are_charged_at_their_rate() -> None:
    p = price(inp="1", out="5", cached="0.1", write="1.25")
    # 500 plain * 1 + 300 cached * 0.1 + 200 written * 1.25 + 100 output * 5, per million
    expected = (Decimal(500) + Decimal(300) * Decimal("0.1") + 250 + 500) / 1_000_000
    assert compute_cost(p, 1000, 100, 300, 200) == expected.quantize(Decimal("0.00000001"))
    # cached and written together can't exceed the input
    assert compute_cost(p, 100, 0, 80, 80) == compute_cost(p, 100, 0, 80, 20)


def test_cache_writes_without_a_rate_use_the_input_rate() -> None:
    p = price(inp="2", out="0", cached="0.5", write=None)
    # 500 plain * 2 + 300 cached * 0.5 + 200 written * 2, per million
    assert compute_cost(p, 1000, 0, 300, 200) == Decimal("0.00155000")


def test_litellm_cache_creation_cost_is_parsed() -> None:
    parsed = {(p.provider, p.model): p for p in parse_litellm(SNAPSHOT_PATH.read_bytes())}
    haiku = parsed[("anthropic", "claude-haiku-5-5")]
    assert haiku.cache_write_input_per_mtok == Decimal("0.125")
    assert haiku.cached_input_per_mtok == Decimal("0.01")


def test_compute_cost() -> None:
    p = price(inp="2.5", out="10", cached="1.25")
    # 800 uncached * 2.5 + 200 cached * 1.25 + 300 output * 10, per million
    assert compute_cost(p, 1000, 300, 200) == Decimal("0.00525000")
    assert compute_cost(price(cached=None), 1000, 0, 200) == Decimal("0.00250000")
    assert compute_cost(p, None, 300, None) == Decimal("0.00300000")
    assert compute_cost(p, 100, 0, 500) == Decimal("0.00012500")  # cached can't exceed input


def litellm_json(entries: dict[str, object]) -> bytes:
    return json.dumps({"sample_spec": {"mode": "chat"}, **entries}).encode()


def test_parse_litellm() -> None:
    data = litellm_json(
        {
            "gpt-4o": {
                "litellm_provider": "openai",
                "mode": "chat",
                "input_cost_per_token": 2.5e-06,
                "output_cost_per_token": 1e-05,
                "cache_read_input_token_cost": 1.25e-06,
            },
            "azure/gpt-4o": {
                "litellm_provider": "azure",
                "mode": "chat",
                "input_cost_per_token": 2.5e-06,
                "output_cost_per_token": 1e-05,
            },
            "openai/gpt-4o": {  # duplicate of gpt-4o after normalization: first wins
                "litellm_provider": "openai",
                "mode": "chat",
                "input_cost_per_token": 9,
                "output_cost_per_token": 9,
            },
            "dall-e-3": {"litellm_provider": "openai", "mode": "image_generation"},
            "text-embedding-3-small": {
                "litellm_provider": "openai",
                "mode": "embedding",
                "input_cost_per_token": 2e-08,
            },
            "broken": {"mode": "chat", "input_cost_per_token": "free"},
            "negative": {"mode": "chat", "input_cost_per_token": -1, "output_cost_per_token": 0},
            "boolean": {"mode": "chat", "input_cost_per_token": True, "output_cost_per_token": 0},
        }
    )
    parsed = {(p.provider, p.model): p for p in parse_litellm(data)}
    assert set(parsed) == {
        ("openai", "gpt-4o"),
        ("azure", "gpt-4o"),
        ("openai", "text-embedding-3-small"),
    }
    gpt = parsed[("openai", "gpt-4o")]
    assert gpt.input_per_mtok == Decimal("2.5")
    assert gpt.output_per_mtok == Decimal("10")
    assert gpt.cached_input_per_mtok == Decimal("1.25")
    assert parsed[("openai", "text-embedding-3-small")].output_per_mtok == Decimal("0")


@pytest.mark.parametrize("data", [b"not json", b"[1, 2]"])
def test_parse_litellm_rejects_garbage(data: bytes) -> None:
    with pytest.raises(LiteLLMFormatError):
        parse_litellm(data)


def test_bundled_snapshot_parses() -> None:
    prices = parse_litellm(SNAPSHOT_PATH.read_bytes())
    assert len(prices) > 500
    assert any(p.provider == "openai" and p.model == "gpt-4o" for p in prices)


async def test_snapshot_loads_once(db: AsyncSession) -> None:
    data = litellm_json(
        {
            "m1": {
                "litellm_provider": "p",
                "mode": "chat",
                "input_cost_per_token": 1e-06,
                "output_cost_per_token": 2e-06,
            }
        }
    )
    assert await load_snapshot_if_empty(db, data) == 1
    assert await load_snapshot_if_empty(db, data) == 0
    row = await db.scalar(select(ModelPrice).where(ModelPrice.model == "m1"))
    assert row is not None
    assert row.source == "litellm" and row.workspace_id is None
    assert row.valid_from == datetime(2000, 1, 1, tzinfo=UTC)
    assert row.input_per_mtok_usd == Decimal("1")


async def test_price_cache_reloads_after_ttl_or_invalidate(db: AsyncSession) -> None:
    now = [100.0]
    cache = PriceCache(ttl_seconds=60, clock=lambda: now[0])
    assert (await cache.book(db)).find(
        "cached-model", provider=None, workspace_id=WS, at=T0
    ) is None
    db.add(
        ModelPrice(
            provider="p",
            model="cached-model",
            input_per_mtok_usd=Decimal("1"),
            output_per_mtok_usd=Decimal("1"),
            source="manual",
            valid_from=T0 - timedelta(days=1),
        )
    )
    await db.flush()
    assert (await cache.book(db)).find(
        "cached-model", provider=None, workspace_id=WS, at=T0
    ) is None
    now[0] += 61
    assert (await cache.book(db)).find(
        "cached-model", provider=None, workspace_id=WS, at=T0
    ) is not None
    count = await db.scalar(select(func.count()).select_from(ModelPrice))
    assert count is not None and count >= 1
    cache.invalidate()
    assert cache._book is None


GOOD = {
    "litellm_provider": "openai",
    "mode": "chat",
    "input_cost_per_token": 1e-06,
    "output_cost_per_token": 1e-06,
}


@pytest.mark.parametrize(
    "bad",
    [
        {**GOOD, "input_cost_per_token": float("nan")},
        {**GOOD, "input_cost_per_token": float("inf")},
        {**GOOD, "input_cost_per_token": "1e999999"},
        {**GOOD, "input_cost_per_token": 1e30},
        {**GOOD, "input_cost_per_token": 1e4},
        {**GOOD, "output_cost_per_token": 1e4},
        {**GOOD, "mode": []},
        {**GOOD, "mode": {}},
        {**GOOD, "litellm_provider": ["openai"]},
    ],
)
def test_parse_litellm_skips_bad_entries_and_keeps_good_ones(bad: dict[str, object]) -> None:
    data = json.dumps({"bad": bad, "good": GOOD}, allow_nan=True).encode()
    assert [(p.provider, p.model) for p in parse_litellm(data)] == [("openai", "good")]


def test_parse_litellm_rejects_deeply_nested_json() -> None:
    with pytest.raises(LiteLLMFormatError):
        parse_litellm(b"[" * 100_000)
