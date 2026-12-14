"""m4b approvals: tool rules constraints, approval request columns, approval messages

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-11 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS_BEFORE = ("alert", "reply", "digest", "test", "system")
ACTIONS_BEFORE = (
    "resume",
    "resume_confirm",
    "pause",
    "kill",
    "kill_confirm",
    "cancel",
    "acknowledge",
)


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, condition)


def _replace_fk(table: str, column: str, target: str, ondelete: str) -> None:
    name = op.f(f"fk_{table}_{column}_{target}")
    op.drop_constraint(name, table, type_="foreignkey")
    op.create_foreign_key(name, table, target, [column], ["id"], ondelete=ondelete)


def upgrade() -> None:
    """Upgrade schema."""
    # Both tables were never written before this migration.
    op.execute("DELETE FROM approval_requests")
    op.execute("DELETE FROM tool_rules")

    # --- agents ----------------------------------------------------------------------
    op.add_column(
        "agents", sa.Column("rules_version", sa.Integer(), server_default="0", nullable=False)
    )

    # --- tool_rules ------------------------------------------------------------------
    op.add_column("tool_rules", sa.Column("created_by", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_tool_rules_created_by_users"),
        "tool_rules",
        "users",
        ["created_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        op.f("uq_tool_rules_agent_id_tool_pattern"), "tool_rules", ["agent_id", "tool_pattern"]
    )
    op.create_check_constraint(
        op.f("ck_tool_rules_approval_timeout_s_range"),
        "tool_rules",
        "approval_timeout_s BETWEEN 60 AND 3600",
    )
    op.create_check_constraint(
        op.f("ck_tool_rules_tool_pattern_format"),
        "tool_rules",
        "tool_pattern ~ '^[A-Za-z0-9_.:/*-]{1,100}$'",
    )

    # --- approval_requests -----------------------------------------------------------
    op.add_column("approval_requests", sa.Column("workspace_id", sa.Uuid(), nullable=False))
    op.create_foreign_key(
        op.f("fk_approval_requests_workspace_id_workspaces"),
        "approval_requests",
        "workspaces",
        ["workspace_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.add_column("approval_requests", sa.Column("trace_id", sa.Text(), nullable=True))
    op.add_column(
        "approval_requests",
        sa.Column("preview", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    for column in ("preview_wiped_at", "waiting_seen_at"):
        op.add_column(
            "approval_requests", sa.Column(column, sa.DateTime(timezone=True), nullable=True)
        )
    op.add_column("approval_requests", sa.Column("rule_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_approval_requests_rule_id_tool_rules"),
        "approval_requests",
        "tool_rules",
        ["rule_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column("approval_requests", sa.Column("rule_pattern", sa.Text(), nullable=False))
    op.add_column("approval_requests", sa.Column("timeout_s", sa.Integer(), nullable=False))
    op.add_column("approval_requests", sa.Column("reason", sa.Text(), nullable=True))
    op.create_index(
        "ix_approval_requests_workspace_requested",
        "approval_requests",
        ["workspace_id", "requested_at"],
    )
    op.create_index(
        "uq_approval_requests_pending_call",
        "approval_requests",
        ["agent_id", "tool_name", "input_fp"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    # --- notifications and action_tokens -------------------------------------------
    _replace_check("notifications", "kind", _in("kind", (*KINDS_BEFORE, "approval")))
    _replace_fk("notifications", "approval_request_id", "approval_requests", "CASCADE")
    op.create_index(
        "uq_notifications_approval_channel",
        "notifications",
        ["approval_request_id", "channel_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'approval'"),
    )
    _replace_check("action_tokens", "action", _in("action", (*ACTIONS_BEFORE, "approve", "deny")))
    op.add_column("action_tokens", sa.Column("approval_request_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_action_tokens_approval_request_id_approval_requests"),
        "action_tokens",
        "approval_requests",
        ["approval_request_id"],
        ["id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DELETE FROM action_tokens WHERE action IN ('approve', 'deny')")
    op.drop_constraint(
        op.f("fk_action_tokens_approval_request_id_approval_requests"),
        "action_tokens",
        type_="foreignkey",
    )
    op.drop_column("action_tokens", "approval_request_id")
    _replace_check("action_tokens", "action", _in("action", ACTIONS_BEFORE))
    op.execute("DELETE FROM notifications WHERE kind = 'approval'")
    op.drop_index("uq_notifications_approval_channel", table_name="notifications")
    _replace_fk("notifications", "approval_request_id", "approval_requests", "RESTRICT")
    _replace_check("notifications", "kind", _in("kind", KINDS_BEFORE))

    op.execute("DELETE FROM approval_requests")
    op.drop_index("uq_approval_requests_pending_call", table_name="approval_requests")
    op.drop_index("ix_approval_requests_workspace_requested", table_name="approval_requests")
    for name, kind in (
        ("fk_approval_requests_rule_id_tool_rules", "foreignkey"),
        ("fk_approval_requests_workspace_id_workspaces", "foreignkey"),
    ):
        op.drop_constraint(op.f(name), "approval_requests", type_=kind)
    for column in (
        "reason",
        "timeout_s",
        "rule_pattern",
        "rule_id",
        "waiting_seen_at",
        "preview_wiped_at",
        "preview",
        "trace_id",
        "workspace_id",
    ):
        op.drop_column("approval_requests", column)

    op.drop_constraint(op.f("ck_tool_rules_tool_pattern_format"), "tool_rules", type_="check")
    op.drop_constraint(op.f("ck_tool_rules_approval_timeout_s_range"), "tool_rules", type_="check")
    op.drop_constraint(op.f("uq_tool_rules_agent_id_tool_pattern"), "tool_rules", type_="unique")
    op.drop_constraint(op.f("fk_tool_rules_created_by_users"), "tool_rules", type_="foreignkey")
    op.drop_column("tool_rules", "created_by")
    op.drop_column("agents", "rules_version")
