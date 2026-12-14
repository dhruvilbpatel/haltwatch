"""m3b health: agent health settings, workspace defaults, loop counting, auto resolution

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-10 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, condition)


def upgrade() -> None:
    """Upgrade schema."""
    # --- agents ----------------------------------------------------------------------
    _replace_check(
        "agents", "health", "health IN ('healthy', 'stuck', 'dead', 'stopped', 'unknown')"
    )
    _replace_check("agents", "status_cause", "status_cause IN ('manual', 'budget', 'loop')")
    op.drop_column("agents", "heartbeat_interval_s")
    op.add_column("agents", sa.Column("dead_after_s", sa.Integer(), nullable=True))
    op.add_column("agents", sa.Column("stuck_after_min", sa.Integer(), nullable=True))
    op.add_column("agents", sa.Column("loop_threshold", sa.Integer(), nullable=True))
    op.add_column(
        "agents",
        sa.Column("schedule_grace_min", sa.Integer(), server_default="5", nullable=False),
    )
    op.add_column("agents", sa.Column("stopped_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("agents", sa.Column("next_due_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        op.f("ck_agents_dead_after_s_range"), "agents", "dead_after_s BETWEEN 30 AND 86400"
    )
    op.create_check_constraint(
        op.f("ck_agents_stuck_after_min_range"), "agents", "stuck_after_min BETWEEN 1 AND 1440"
    )
    op.create_check_constraint(
        op.f("ck_agents_loop_threshold_range"),
        "agents",
        "loop_threshold = 0 OR loop_threshold BETWEEN 2 AND 100",
    )
    op.create_check_constraint(
        op.f("ck_agents_schedule_grace_min_range"),
        "agents",
        "schedule_grace_min BETWEEN 1 AND 1440",
    )
    op.create_index(
        "ix_agents_always_on_last_seen",
        "agents",
        ["last_seen_at"],
        postgresql_where=sa.text("lifecycle = 'always_on'"),
    )
    op.create_index(
        "ix_agents_next_due",
        "agents",
        ["next_due_at"],
        postgresql_where=sa.text("next_due_at IS NOT NULL"),
    )

    # --- workspaces ------------------------------------------------------------------
    op.add_column(
        "workspaces",
        sa.Column("dead_after_s", sa.Integer(), server_default="120", nullable=False),
    )
    op.add_column(
        "workspaces",
        sa.Column("stuck_after_min", sa.Integer(), server_default="10", nullable=False),
    )
    op.add_column(
        "workspaces",
        sa.Column("loop_threshold", sa.Integer(), server_default="5", nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_workspaces_dead_after_s_range"), "workspaces", "dead_after_s BETWEEN 30 AND 86400"
    )
    op.create_check_constraint(
        op.f("ck_workspaces_stuck_after_min_range"),
        "workspaces",
        "stuck_after_min BETWEEN 1 AND 1440",
    )
    op.create_check_constraint(
        op.f("ck_workspaces_loop_threshold_range"),
        "workspaces",
        "loop_threshold BETWEEN 2 AND 100",
    )

    # --- runs and incidents ----------------------------------------------------------
    op.add_column("runs", sa.Column("loop_checked_from", sa.DateTime(timezone=True), nullable=True))
    _replace_check("incidents", "resolution", "resolution IN ('manual', 'period_reset', 'auto')")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("UPDATE incidents SET resolution = 'manual' WHERE resolution = 'auto'")
    _replace_check("incidents", "resolution", "resolution IN ('manual', 'period_reset')")
    op.drop_column("runs", "loop_checked_from")
    for name in ("loop_threshold_range", "stuck_after_min_range", "dead_after_s_range"):
        op.drop_constraint(op.f(f"ck_workspaces_{name}"), "workspaces", type_="check")
    op.drop_column("workspaces", "loop_threshold")
    op.drop_column("workspaces", "stuck_after_min")
    op.drop_column("workspaces", "dead_after_s")
    op.drop_index("ix_agents_next_due", table_name="agents")
    op.drop_index("ix_agents_always_on_last_seen", table_name="agents")
    for name in (
        "schedule_grace_min_range",
        "loop_threshold_range",
        "stuck_after_min_range",
        "dead_after_s_range",
    ):
        op.drop_constraint(op.f(f"ck_agents_{name}"), "agents", type_="check")
    op.drop_column("agents", "next_due_at")
    op.drop_column("agents", "stopped_at")
    op.drop_column("agents", "schedule_grace_min")
    op.drop_column("agents", "loop_threshold")
    op.drop_column("agents", "stuck_after_min")
    op.drop_column("agents", "dead_after_s")
    op.add_column("agents", sa.Column("heartbeat_interval_s", sa.Integer(), nullable=True))
    op.execute("UPDATE agents SET status_cause = 'manual' WHERE status_cause = 'loop'")
    _replace_check("agents", "status_cause", "status_cause IN ('manual', 'budget')")
    op.execute("UPDATE agents SET health = 'unknown' WHERE health = 'stopped'")
    _replace_check("agents", "health", "health IN ('healthy', 'stuck', 'dead', 'unknown')")
