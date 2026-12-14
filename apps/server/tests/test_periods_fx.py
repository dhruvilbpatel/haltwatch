import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.db.models import FxRate, Workspace
from haltwatch_server.fx import rates as fx_rates
from haltwatch_server.fx.frankfurter import FxFormatError, parse_frankfurter
from haltwatch_server.fx.rates import (
    Rate,
    effective_rate,
    local_to_usd,
    market_rate,
    usd_to_local,
)
from haltwatch_server.fx.snapshot import load_fx_snapshot_if_empty
from haltwatch_server.policy.periods import period_bounds

# --- periods ------------------------------------------------------------------------


def test_day_in_kolkata_starts_at_local_midnight() -> None:
    at = datetime(2026, 10, 10, 20, 0, tzinfo=UTC)  # 01:30 on the 11th in Kolkata
    start, end = period_bounds("day", "Asia/Kolkata", at)
    assert start == datetime(2026, 10, 10, 18, 30, tzinfo=UTC)
    assert end == datetime(2026, 10, 11, 18, 30, tzinfo=UTC)


def test_month_rolls_over_the_year() -> None:
    at = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    start, end = period_bounds("month", "UTC", at)
    assert start == datetime(2026, 12, 1, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, tzinfo=UTC)


def test_day_across_a_dst_change_is_23_hours() -> None:
    at = datetime(2026, 3, 8, 12, 0, tzinfo=UTC)  # US spring-forward day
    start, end = period_bounds("day", "America/New_York", at)
    assert end - start == timedelta(hours=23)


# --- rates --------------------------------------------------------------------------


def test_conversion_rounds_to_storage_precision() -> None:
    rate = Rate("INR", Decimal("83.2"), "ecb", None)
    assert usd_to_local(Decimal("0.0012"), rate) == Decimal("0.0998")
    assert local_to_usd(Decimal("10"), rate) == Decimal("0.12019231")


def test_stale_after_seven_days() -> None:
    now = datetime(2026, 10, 10, tzinfo=UTC)
    assert Rate("INR", Decimal(83), "ecb", now - timedelta(days=8)).stale(now)
    assert not Rate("INR", Decimal(83), "ecb", now - timedelta(days=6)).stale(now)
    assert not Rate("INR", Decimal(83), "override", None).stale(now)


async def _workspace(db: AsyncSession, make_org: MakeOrg, currency: str) -> Workspace:
    org = await make_org()
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    workspace.currency = currency
    await db.flush()
    return workspace


async def test_usd_workspace_uses_identity(db: AsyncSession, make_org: MakeOrg) -> None:
    rate = await effective_rate(db, await _workspace(db, make_org, "USD"))
    assert rate is not None and rate.per_usd == 1 and rate.source == "identity"


async def test_override_wins_then_latest_ecb_then_bundled(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    workspace = await _workspace(db, make_org, "XTS")  # ISO's testing code: no real rows
    assert await effective_rate(db, workspace) is None
    old = datetime(2026, 1, 1, tzinfo=UTC)
    await db.execute(
        insert(FxRate).values(currency="XTS", fetched_at=old, rate_to_usd=2, source="bundled")
    )
    fx_rates.clear_market_rate_cache()  # market rates are cached for 60 s
    rate = await effective_rate(db, workspace)
    assert rate is not None and (rate.per_usd, rate.source) == (Decimal(2), "bundled")
    await db.execute(
        insert(FxRate).values(
            currency="XTS", fetched_at=old + timedelta(days=1), rate_to_usd=3, source="ecb"
        )
    )
    fx_rates.clear_market_rate_cache()
    rate = await market_rate(db, "XTS")
    assert rate is not None and (rate.per_usd, rate.source) == (Decimal(3), "ecb")
    workspace.fx_override_per_usd = Decimal("4.5")
    rate = await effective_rate(db, workspace)
    assert rate is not None and (rate.per_usd, rate.source) == (Decimal("4.5"), "override")


async def test_market_rates_are_cached_for_60_seconds(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(fx_rates, "_monotonic", lambda: clock[0])
    old = datetime(2026, 1, 1, tzinfo=UTC)
    await db.execute(
        insert(FxRate).values(currency="XTS", fetched_at=old, rate_to_usd=2, source="bundled")
    )
    first = await market_rate(db, "XTS")
    assert first is not None and first.per_usd == 2
    await db.execute(
        insert(FxRate).values(
            currency="XTS", fetched_at=old + timedelta(days=1), rate_to_usd=3, source="ecb"
        )
    )
    clock[0] += 59
    cached = await market_rate(db, "XTS")
    assert cached is not None and cached.per_usd == 2
    clock[0] += 2
    fresh = await market_rate(db, "XTS")
    assert fresh is not None and (fresh.per_usd, fresh.source) == (3, "ecb")


async def test_a_workspace_override_is_never_cached(db: AsyncSession, make_org: MakeOrg) -> None:
    workspace = await _workspace(db, make_org, "XTS")
    workspace.fx_override_per_usd = Decimal("4.5")
    rate = await effective_rate(db, workspace)
    assert rate is not None and rate.per_usd == Decimal("4.5")
    workspace.fx_override_per_usd = Decimal("5")
    rate = await effective_rate(db, workspace)
    assert rate is not None and (rate.per_usd, rate.source) == (Decimal(5), "override")


# --- Frankfurter and the snapshot ---------------------------------------------------

GOOD = {"amount": 1.0, "base": "USD", "date": "2026-10-09", "rates": {"INR": 83.21, "EUR": 0.92}}


def test_parse_frankfurter() -> None:
    quote = parse_frankfurter(json.dumps(GOOD).encode())
    assert quote.date == "2026-10-09"
    assert quote.rates == {"INR": Decimal("83.21"), "EUR": Decimal("0.92")}


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        json.dumps({"base": "EUR", "rates": {"INR": 90}}).encode(),
        json.dumps({"base": "USD", "rates": []}).encode(),
        json.dumps({"base": "USD", "rates": {"inr": 83}}).encode(),
        json.dumps({"base": "USD", "rates": {"INR": -1}}).encode(),
        json.dumps({"base": "USD", "rates": {"INR": "lots"}}).encode(),
    ],
)
def test_parse_frankfurter_rejects_malformed(body: bytes) -> None:
    with pytest.raises(FxFormatError):
        parse_frankfurter(body)


async def test_snapshot_loads_only_into_an_empty_table(db: AsyncSession) -> None:
    await db.execute(delete(FxRate))
    loaded = await load_fx_snapshot_if_empty(db)
    assert loaded >= 20
    inr = await market_rate(db, "INR")
    assert inr is not None and inr.source == "bundled"
    assert await load_fx_snapshot_if_empty(db) == 0
