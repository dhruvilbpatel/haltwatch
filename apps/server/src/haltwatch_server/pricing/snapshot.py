"""The LiteLLM price list bundled with the server, loaded when no global prices exist."""

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import ModelPrice
from haltwatch_server.pricing.litellm import parse_litellm

SNAPSHOT_PATH = Path(__file__).parent / "data" / "litellm-prices.json"
# Old enough that any span Haltwatch accepts can be priced from the snapshot.
SNAPSHOT_VALID_FROM = datetime(2000, 1, 1, tzinfo=UTC)


async def load_snapshot_if_empty(db: AsyncSession, data: bytes | None = None) -> int:
    """Insert the bundled prices if there are no global prices. Returns rows added.

    The caller commits.
    """
    existing = await db.scalar(
        select(func.count()).select_from(ModelPrice).where(ModelPrice.workspace_id.is_(None))
    )
    if existing:
        return 0
    prices = parse_litellm(data if data is not None else SNAPSHOT_PATH.read_bytes())
    if prices:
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
                    "valid_from": SNAPSHOT_VALID_FROM,
                }
                for p in prices
            ],
        )
    return len(prices)
