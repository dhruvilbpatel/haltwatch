"""fx.refresh: fetch ECB reference rates (through Frankfurter) daily. Rows are only added,
so history stays; a failed or short fetch only logs, and the previous rates stay in effect."""

from datetime import datetime

import httpx
import structlog
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import FxRate, Job
from haltwatch_server.fx.frankfurter import FxFormatError, parse_frankfurter
from haltwatch_server.worker.jobs.prices import Fetch, next_day
from haltwatch_server.worker.registry import JobSpec

log = structlog.get_logger(__name__)

FX_JOB_KIND = "fx.refresh"
MIN_CURRENCIES = 20


async def refresh_fx(db: AsyncSession, fetch: Fetch, *, now: datetime) -> int:
    try:
        quote = parse_frankfurter(await fetch())
    except (httpx.HTTPError, FxFormatError) as exc:
        log.warning("fx_refresh_skipped", reason=f"{type(exc).__name__}: {exc}")
        return 0
    if len(quote.rates) < MIN_CURRENCIES:
        log.error("fx_refresh_skipped", reason="too few currencies", fetched=len(quote.rates))
        return 0
    await db.execute(
        insert(FxRate),
        [
            {"currency": c, "fetched_at": now, "rate_to_usd": r, "source": "ecb"}
            for c, r in sorted(quote.rates.items())
        ],
    )
    log.info("fx_refreshed", currencies=len(quote.rates), date=quote.date)
    return len(quote.rates)


def make_fx_job(fetch: Fetch) -> JobSpec:
    async def refresh(db: AsyncSession, job: Job) -> None:
        await refresh_fx(db, fetch, now=utcnow())

    return JobSpec(kind=FX_JOB_KIND, handler=refresh, next_run=next_day)
