"""Finding the price that applied to a model call, and computing its cost in USD."""

import re
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import ModelPrice

PER_MILLION = Decimal(1_000_000)
COST_QUANTUM = Decimal("0.00000001")
# Numeric(18, 8) holds just under 1e10; a cost beyond that is clamped, never an overflow.
COST_MAX = Decimal("9999999999.99999999")
DATE_SUFFIX = re.compile(r"(?:[-@]\d{4}-\d{2}-\d{2}|[-@]\d{8})$")
# When several providers price a model and the span doesn't say which, prefer the maker.
PROVIDER_PREFERENCE = ("openai", "anthropic", "gemini", "vertex_ai", "mistral")


def normalize_model(name: str) -> str:
    """Lower case, without a `models/` prefix (Gemini) or a leading `provider/` segment."""
    name = name.strip().lower()
    if name.startswith("models/"):
        name = name.removeprefix("models/")
    if "/" in name:
        name = name.split("/", 1)[1]
    return name


def without_date_suffix(model: str) -> str | None:
    stripped = DATE_SUFFIX.sub("", model)
    return stripped if stripped != model else None


@dataclass(frozen=True)
class Price:
    provider: str
    model: str
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cached_input_per_mtok: Decimal | None
    workspace_id: uuid.UUID | None
    valid_from: datetime
    id: uuid.UUID | None = None
    cache_write_input_per_mtok: Decimal | None = None


class PriceBook:
    """All prices in memory, indexed by normalized model name."""

    def __init__(self, prices: Iterable[Price]) -> None:
        self._by_model: dict[str, list[Price]] = defaultdict(list)
        for price in prices:
            self._by_model[price.model].append(price)

    def find(
        self, model: str, *, provider: str | None, workspace_id: uuid.UUID, at: datetime
    ) -> Price | None:
        """The workspace override, else the global price, valid at `at`; then the same
        two for the model name without a date suffix."""
        normalized = normalize_model(model)
        names = [normalized]
        if (alternative := without_date_suffix(normalized)) is not None:
            names.append(alternative)
        for name in names:
            rows = self._by_model.get(name, [])
            for scope in (workspace_id, None):
                valid = [p for p in rows if p.workspace_id == scope and p.valid_from <= at]
                if valid:
                    return _pick(valid, provider)
        return None


def _pick(prices: list[Price], provider: str | None) -> Price:
    latest: dict[str, Price] = {}
    for price in prices:
        current = latest.get(price.provider)
        if current is None or price.valid_from > current.valid_from:
            latest[price.provider] = price
    if provider:
        wanted = provider.strip().lower()
        if wanted in latest:
            return latest[wanted]
        for name in sorted(latest):
            if name in wanted or wanted in name:
                return latest[name]
    for name in PROVIDER_PREFERENCE:
        if name in latest:
            return latest[name]
    return latest[min(latest)]


def compute_cost(
    price: Price,
    tokens_in: int | None,
    tokens_out: int | None,
    cached_input_tokens: int | None,
    cache_write_tokens: int | None = None,
) -> Decimal:
    """Cached and cache-write tokens are both counted in `tokens_in`."""
    inputs = tokens_in or 0
    cached = min(cached_input_tokens or 0, inputs)
    written = min(cache_write_tokens or 0, inputs - cached)
    cached_rate = price.cached_input_per_mtok
    if cached_rate is None:
        cached_rate = price.input_per_mtok
    write_rate = price.cache_write_input_per_mtok
    if write_rate is None:
        write_rate = price.input_per_mtok
    total = (
        (inputs - cached - written) * price.input_per_mtok
        + cached * cached_rate
        + written * write_rate
        + (tokens_out or 0) * price.output_per_mtok
    ) / PER_MILLION
    return min(total.quantize(COST_QUANTUM), COST_MAX)


class PriceCache:
    """The price book, reloaded at most every `ttl_seconds`. One per API process."""

    def __init__(
        self, ttl_seconds: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._book: PriceBook | None = None
        self._loaded_at = 0.0

    async def book(self, db: AsyncSession) -> PriceBook:
        now = self._clock()
        if self._book is None or now - self._loaded_at >= self._ttl:
            rows = await db.scalars(select(ModelPrice))
            self._book = PriceBook(
                Price(
                    provider=row.provider,
                    model=row.model,
                    input_per_mtok=row.input_per_mtok_usd,
                    output_per_mtok=row.output_per_mtok_usd,
                    cached_input_per_mtok=row.cached_input_per_mtok_usd,
                    cache_write_input_per_mtok=row.cache_write_input_per_mtok_usd,
                    workspace_id=row.workspace_id,
                    valid_from=row.valid_from,
                    id=row.id,
                )
                for row in rows
            )
            self._loaded_at = now
        return self._book

    def invalidate(self) -> None:
        self._book = None
