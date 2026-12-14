"""prices.refresh: fetch LiteLLM's price list every few hours and add a row for each changed price.

Rows are never updated or deleted, so a span keeps the price that applied when it ran.
A failed or suspicious fetch only logs; the next run tries again. The owners' Refresh button
runs the same fetch on demand (api/prices.py) and gets the failure as an error instead.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import structlog
from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job, ModelPrice
from haltwatch_server.pricing.litellm import LiteLLMFormatError, ParsedPrice, parse_litellm
from haltwatch_server.worker.registry import JobSpec

log = structlog.get_logger(__name__)

PRICES_JOB_KIND = "prices.refresh"
FETCH_TIMEOUT = 30.0
# Skip a list that lost more than 20% of the models in the previous fetch.
MIN_MODEL_RATIO = 0.8
FETCHED_KEY = "fetched_models"  # the job payload remembers the last accepted list's size
FETCHED_AT_KEY = "fetched_at"  # ... and when it last accepted one, as an ISO timestamp
REFRESH_INTERVAL = timedelta(hours=6)


class PriceFetchError(Exception):
    """A strict refresh could not use the fetched list; the message says why."""


Fetch = Callable[[], Awaitable[bytes]]
PriceValues = tuple[Decimal, Decimal, Decimal | None, Decimal | None]


def http_fetcher(url: str, transport: httpx.AsyncBaseTransport | None = None) -> Fetch:
    async def fetch() -> bytes:
        async with httpx.AsyncClient(
            timeout=FETCH_TIMEOUT, transport=transport, follow_redirects=True
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.content

    return fetch


async def current_global_prices(db: AsyncSession) -> dict[tuple[str, str], PriceValues]:
    rows = await db.execute(
        select(
            ModelPrice.provider,
            ModelPrice.model,
            ModelPrice.input_per_mtok_usd,
            ModelPrice.output_per_mtok_usd,
            ModelPrice.cached_input_per_mtok_usd,
            ModelPrice.cache_write_input_per_mtok_usd,
        )
        .ext(distinct_on(ModelPrice.provider, ModelPrice.model))
        .where(ModelPrice.workspace_id.is_(None))
        .order_by(ModelPrice.provider, ModelPrice.model, ModelPrice.valid_from.desc())
    )
    return {
        (provider, model): (inp, out, cached, write)
        for provider, model, inp, out, cached, write in rows
    }


def _values(price: ParsedPrice) -> PriceValues:
    return (
        price.input_per_mtok,
        price.output_per_mtok,
        price.cached_input_per_mtok,
        price.cache_write_input_per_mtok,
    )


async def refresh_prices(
    db: AsyncSession,
    fetch: Fetch,
    *,
    now: datetime,
    state: dict[str, Any] | None = None,
    strict: bool = False,
) -> int:
    """Insert changed and new global prices valid from `now`. Returns rows added.

    `state` is the job's payload: it holds the size of the last accepted list, which the 80%
    guard compares against. Stored rows can't serve: retired models stay stored forever and
    each run only inserts the changed prices, so counting rows would eventually freeze
    refreshes. Before any fetch is recorded (first run after the snapshot) the stored count
    stands in. With `strict`, a fetch that can't be used raises PriceFetchError instead of
    returning 0, so a person pressing Refresh hears about it."""
    try:
        prices = parse_litellm(await fetch())
    except (httpx.HTTPError, LiteLLMFormatError) as exc:
        log.warning("prices_refresh_skipped", reason=f"{type(exc).__name__}: {exc}")
        if strict:
            raise PriceFetchError("Could not fetch the price list; try again later") from exc
        return 0
    current = await current_global_prices(db)
    known = int((state or {}).get(FETCHED_KEY) or len(current))
    if len(prices) < MIN_MODEL_RATIO * known:
        log.error(
            "prices_refresh_skipped",
            reason="model count dropped",
            fetched=len(prices),
            known=known,
        )
        if strict:
            raise PriceFetchError("The fetched price list looks incomplete, so it was not used")
        return 0
    changed = [p for p in prices if current.get((p.provider, p.model)) != _values(p)]
    if changed:
        await db.execute(
            insert(ModelPrice),
            [
                {
                    "provider": p.provider,
                    "model": p.model,
                    "input_per_mtok_usd": p.input_per_mtok,
                    "output_per_mtok_usd": p.output_per_mtok,
                    "cached_input_per_mtok_usd": p.cached_input_per_mtok,
                    "cache_write_input_per_mtok_usd": p.cache_write_input_per_mtok,
                    "source": "litellm",
                    "workspace_id": None,
                    "valid_from": now,
                }
                for p in changed
            ],
        )
    if state is not None:
        state[FETCHED_KEY] = len(prices)
        state[FETCHED_AT_KEY] = now.isoformat()
    log.info("prices_refreshed", changed=len(changed), models=len(prices))
    return len(changed)


def next_day(now: datetime) -> datetime:
    return now + timedelta(days=1)


def next_refresh(now: datetime) -> datetime:
    return now + REFRESH_INTERVAL


def make_prices_job(fetch: Fetch) -> JobSpec:
    async def refresh(db: AsyncSession, job: Job) -> None:
        state = dict(job.payload)
        await refresh_prices(db, fetch, now=utcnow(), state=state)
        job.payload = state

    return JobSpec(kind=PRICES_JOB_KIND, handler=refresh, next_run=next_refresh)
