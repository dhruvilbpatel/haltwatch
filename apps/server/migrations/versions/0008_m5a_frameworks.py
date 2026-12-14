"""m5a frameworks: the agent's framework version and SDK version

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-12 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("agents", sa.Column("framework_version", sa.Text(), nullable=True))
    op.add_column("agents", sa.Column("sdk_version", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("agents", "sdk_version")
    op.drop_column("agents", "framework_version")
