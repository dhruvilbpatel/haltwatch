"""m2a watch: run uniqueness, abandoned runs, price lookup, partitions two days back

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-09 10:00:00.000000

"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PARTITIONED_TABLES = ("spans", "span_contents", "heartbeats")
DAYS_BEHIND = 2  # ingest accepts spans from up to 48 hours ago

OLD_RUN_STATUSES = "status IN ('running', 'succeeded', 'failed', 'stopped')"
NEW_RUN_STATUSES = "status IN ('running', 'succeeded', 'failed', 'stopped', 'abandoned')"


def create_past_partitions() -> None:
    today = datetime.now(UTC).date()
    for table in PARTITIONED_TABLES:
        for offset in range(1, DAYS_BEHIND + 1):
            day = today - timedelta(days=offset)
            next_day = day + timedelta(days=1)
            op.execute(
                f"CREATE TABLE IF NOT EXISTS {table}_p{day:%Y%m%d} PARTITION OF {table} "
                f"FOR VALUES FROM ('{day} 00:00:00+00') TO ('{next_day} 00:00:00+00')"
            )


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column("runs", "trace_id", existing_type=sa.CHAR(length=32), nullable=False)
    op.drop_constraint(op.f("ck_runs_status"), "runs", type_="check")
    op.create_check_constraint(op.f("ck_runs_status"), "runs", NEW_RUN_STATUSES)
    op.create_unique_constraint(op.f("uq_runs_agent_id_trace_id"), "runs", ["agent_id", "trace_id"])
    op.create_index(
        "ix_runs_workspace_started", "runs", ["workspace_id", "started_at"], unique=False
    )
    op.create_index(
        "ix_model_prices_model_lookup",
        "model_prices",
        ["model", "workspace_id", "valid_from"],
        unique=False,
    )
    # Span identity is per workspace: the same ids in two workspaces are two spans.
    op.drop_constraint(op.f("pk_spans"), "spans", type_="primary")
    op.create_primary_key(
        op.f("pk_spans"), "spans", ["start_time", "workspace_id", "trace_id", "span_id"]
    )
    create_past_partitions()


def downgrade() -> None:
    """Downgrade schema. Past partitions are left in place; 0001's downgrade drops them."""
    op.drop_constraint(op.f("pk_spans"), "spans", type_="primary")
    op.create_primary_key(op.f("pk_spans"), "spans", ["start_time", "trace_id", "span_id"])
    op.drop_index("ix_model_prices_model_lookup", table_name="model_prices")
    op.drop_index("ix_runs_workspace_started", table_name="runs")
    op.drop_constraint(op.f("uq_runs_agent_id_trace_id"), "runs", type_="unique")
    op.execute("UPDATE runs SET status = 'stopped' WHERE status = 'abandoned'")
    op.drop_constraint(op.f("ck_runs_status"), "runs", type_="check")
    op.create_check_constraint(op.f("ck_runs_status"), "runs", OLD_RUN_STATUSES)
    op.alter_column("runs", "trace_id", existing_type=sa.CHAR(length=32), nullable=True)
