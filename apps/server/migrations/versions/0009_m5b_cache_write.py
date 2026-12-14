"""m5b cache writes: a price per million cache-write input tokens

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-17 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "model_prices",
        sa.Column("cache_write_input_per_mtok_usd", sa.Numeric(18, 8), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("model_prices", "cache_write_input_per_mtok_usd")
