"""The rate a workspace converts with: its override, else the latest ECB rate, else the
bundled snapshot. USD workspaces convert at exactly 1."""

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, cast

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import FxRate, Workspace

LOCAL_QUANTUM = Decimal("0.0001")
USD_QUANTUM = Decimal("0.00000001")
STALE_AFTER = timedelta(days=7)
RateSource = Literal["identity", "override", "ecb", "bundled"]
# Market rates change once a day, so each process keeps them a minute (spec R3). Overrides
# live on the workspace row, which every request loads, so they apply at once.
MARKET_RATE_TTL = timedelta(seconds=60)
_monotonic = time.monotonic  # tests patch it
_market_rates: dict[str, "tuple[float, Rate | None]"] = {}


@dataclass(frozen=True)
class Rate:
    currency: str
    per_usd: Decimal  # units of `currency` per 1 USD
    source: RateSource
    fetched_at: datetime | None

    def stale(self, now: datetime) -> bool:
        if self.source in ("identity", "override") or self.fetched_at is None:
            return False
        return now - self.fetched_at > STALE_AFTER


def usd_to_local(amount_usd: Decimal, rate: Rate) -> Decimal:
    return (amount_usd * rate.per_usd).quantize(LOCAL_QUANTUM, rounding=ROUND_HALF_UP)


def local_to_usd(amount: Decimal, rate: Rate) -> Decimal:
    return (amount / rate.per_usd).quantize(USD_QUANTUM, rounding=ROUND_HALF_UP)


def clear_market_rate_cache() -> None:
    _market_rates.clear()


async def market_rate(db: AsyncSession, currency: str) -> Rate | None:
    """The newest ECB rate, else the newest bundled one, cached for MARKET_RATE_TTL (a missing
    rate too). Ignores workspace overrides."""
    if currency == "USD":
        return Rate("USD", Decimal(1), "identity", None)
    now = _monotonic()
    cached = _market_rates.get(currency)
    if cached is not None and now - cached[0] < MARKET_RATE_TTL.total_seconds():
        return cached[1]
    rate = await _market_rate(db, currency)
    _market_rates[currency] = (now, rate)
    return rate


async def _market_rate(db: AsyncSession, currency: str) -> Rate | None:
    row = (
        await db.execute(
            select(FxRate.rate_to_usd, FxRate.source, FxRate.fetched_at)
            .where(FxRate.currency == currency)
            .order_by(case((FxRate.source == "ecb", 0), else_=1), FxRate.fetched_at.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    per_usd, source, fetched_at = row
    return Rate(currency, per_usd, cast(RateSource, source), fetched_at)


async def effective_rate(db: AsyncSession, workspace: Workspace) -> Rate | None:
    if workspace.currency == "USD":
        return Rate("USD", Decimal(1), "identity", None)
    if workspace.fx_override_per_usd is not None:
        return Rate(workspace.currency, workspace.fx_override_per_usd, "override", None)
    return await market_rate(db, workspace.currency)
