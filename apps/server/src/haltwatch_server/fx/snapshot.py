"""The ECB rates bundled with the server, loaded when `fx_rates` is empty."""

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import FxRate
from haltwatch_server.fx.frankfurter import parse_frankfurter

SNAPSHOT_PATH = Path(__file__).parent / "data" / "ecb-rates.json"


async def load_fx_snapshot_if_empty(db: AsyncSession, data: bytes | None = None) -> int:
    """Insert the bundled rates if the table is empty. Returns rows added; the caller commits."""
    if await db.scalar(select(func.count()).select_from(FxRate)):
        return 0
    quote = parse_frankfurter(data if data is not None else SNAPSHOT_PATH.read_bytes())
    fetched_at = datetime.fromisoformat(quote.date).replace(tzinfo=UTC)
    if quote.rates:
        await db.execute(
            insert(FxRate),
            [
                {"currency": c, "fetched_at": fetched_at, "rate_to_usd": r, "source": "bundled"}
                for c, r in sorted(quote.rates.items())
            ],
        )
    return len(quote.rates)
