"""The local allowance: money this process may spend on one run before asking Haltwatch again
. Checks against it never touch the network."""

import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

PER_MILLION = Decimal(1_000_000)
RENEW_BEFORE_EXPIRY = 30.0  # seconds
MAX_AGE = 240.0  # renew every 4 minutes so prices and state stay fresh
MAX_TTL = 300.0
MAX_LEASE_MODELS = 20  # the server refuses a lease request naming more models
# The server's pricing rule (pricing/lookup.py): an unpriced name is retried without it.
DATE_SUFFIX = re.compile(r"(?:[-@]\d{4}-\d{2}-\d{2}|[-@]\d{8})$")


def without_date_suffix(model: str) -> str | None:
    stripped = DATE_SUFFIX.sub("", model)
    return stripped if stripped != model else None


@dataclass(frozen=True)
class ModelPrice:
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_input_per_mtok: Decimal | None
    cache_write_input_per_mtok: Decimal | None = None


def cost_usd(
    price: ModelPrice,
    tokens_in: int | None,
    tokens_out: int | None,
    cached: int | None,
    cache_write: int | None = None,
) -> Decimal:
    """The same arithmetic as the server's pricing (pricing/lookup.py compute_cost): cached
    and cache-write tokens are both counted in `tokens_in`, cached first, and a missing rate
    falls back to the input rate."""
    inputs = tokens_in or 0
    cached_tokens = min(cached or 0, inputs)
    written = min(cache_write or 0, inputs - cached_tokens)
    cached_rate = price.cached_input_per_mtok
    if cached_rate is None:
        cached_rate = price.input_per_mtok
    write_rate = price.cache_write_input_per_mtok
    if write_rate is None:
        write_rate = price.input_per_mtok
    return (
        (inputs - cached_tokens - written) * price.input_per_mtok
        + cached_tokens * cached_rate
        + written * write_rate
        + (tokens_out or 0) * price.output_per_mtok
    ) / PER_MILLION


class Lease:
    def __init__(
        self,
        lease_id: str | None,
        amount_usd: Decimal | None,
        *,
        ttl: float,
        prices: dict[str, ModelPrice],
        asked: Iterable[str],
        granted_at: float,
        remaining_usd: Decimal | None = None,
    ) -> None:
        self.lease_id = lease_id
        self.amount_usd = amount_usd  # None: unlimited (no blocking budget)
        self.granted_at = granted_at
        # The run's budget left when the lease was granted (None: no run budget, or an older
        # server that doesn't say). Spend since then is `consumed_usd`.
        self.remaining_usd = remaining_usd
        self.expires_at = granted_at + ttl
        self.prices = dict(prices)
        self.asked = frozenset(asked)  # models we asked prices for, priced or not
        self.consumed_usd = Decimal(0)
        self.missing_price = False  # a model was spent that the lease neither priced nor asked

    @property
    def unlimited(self) -> bool:
        return self.amount_usd is None

    @property
    def balance(self) -> Decimal | None:
        return None if self.amount_usd is None else self.amount_usd - self.consumed_usd

    def _price(self, model: str | None, requested: str | None) -> ModelPrice | None:
        """The reported model's price, else the requested model's, else the reported name's
        without a date suffix: ingest prices a dated name (`gpt-4o-2024-08-06`) as the
        undated one, so it is charged even when the lease only priced `gpt-4o`."""
        stripped = without_date_suffix(model) if model else None
        for name in (model, requested, stripped):
            if name and name in self.prices:
                return self.prices[name]
        return None

    def spend(
        self,
        model: str | None,
        tokens_in: int | None,
        tokens_out: int | None,
        cached: int | None,
        *,
        requested: str | None = None,
        cache_write: int | None = None,
    ) -> Decimal:
        """Charge one call. A spent model that the lease neither priced nor asked about marks
        it for renewal, so the next request names it and gets its price."""
        if model and model not in self.prices and model not in self.asked:
            self.missing_price = True
        price = self._price(model, requested)
        if price is None:
            return Decimal(0)  # unpriced under every name: the server won't charge it either
        cost = cost_usd(price, tokens_in, tokens_out, cached, cache_write)
        self.consumed_usd += cost
        return cost

    def needs_renewal(self, now: float, model: str | None) -> bool:
        if now >= self.expires_at - RENEW_BEFORE_EXPIRY or now - self.granted_at >= MAX_AGE:
            return True
        if self.unlimited:
            return False
        if self.missing_price:
            return True
        balance = self.balance
        if balance is not None and balance <= 0:
            return True
        return model is not None and model not in self.prices and model not in self.asked


class RecentModels:
    """The models a process has called, most recent first, for a lease request's `models`."""

    def __init__(self, limit: int = MAX_LEASE_MODELS) -> None:
        self._limit = limit
        self._order: dict[str, None] = {}  # insertion order: oldest first
        self._lock = threading.Lock()

    def use(self, model: str | None) -> None:
        if not model:
            return
        with self._lock:
            self._order.pop(model, None)
            self._order[model] = None
            while len(self._order) > self._limit:
                del self._order[next(iter(self._order))]

    def latest(self) -> list[str]:
        with self._lock:
            return list(reversed(self._order))


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def parse_lease(
    data: dict[str, Any], *, now: float, wall_now: datetime, asked: Iterable[str]
) -> Lease:
    ttl = MAX_TTL
    expires = data.get("expires_at")
    if isinstance(expires, str):
        try:
            remaining = (datetime.fromisoformat(expires) - wall_now).total_seconds()
            ttl = max(0.0, min(remaining, MAX_TTL))
        except (ValueError, TypeError):  # TypeError: a timestamp without a zone
            ttl = MAX_TTL
    prices: dict[str, ModelPrice] = {}
    raw_prices = data.get("prices")
    if isinstance(raw_prices, dict):
        for model, raw in raw_prices.items():
            if not isinstance(raw, dict):
                continue
            inp, out = (
                _decimal(raw.get("input_per_mtok_usd")),
                _decimal(raw.get("output_per_mtok_usd")),
            )
            if inp is None or out is None:
                continue
            prices[str(model)] = ModelPrice(
                inp,
                out,
                _decimal(raw.get("cached_input_per_mtok_usd")),
                _decimal(raw.get("cache_write_input_per_mtok_usd")),
            )
    lease_id = data.get("lease_id")
    return Lease(
        str(lease_id) if lease_id else None,
        _decimal(data.get("amount_usd")),
        ttl=ttl,
        prices=prices,
        asked=asked,
        granted_at=now,
        remaining_usd=_decimal(data.get("remaining_usd")),
    )
