"""m4a telegram: channels, outbox columns, preferences, action tokens, link codes

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-11 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PREFERENCE_KEYS = (
    "budget_exceeded",
    "budget_soft",
    "agent_dead",
    "run_stuck",
    "schedule_missed",
    "loop_detected",
    "other",
)
ACTIONS = ("resume", "resume_confirm", "pause", "kill", "kill_confirm", "cancel", "acknowledge")


def _in(column: str, values: Sequence[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _replace_check(table: str, name: str, condition: str) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, condition)


def _now() -> sa.TextClause:
    return sa.text("now()")


def upgrade() -> None:
    """Upgrade schema."""
    # --- users ----------------------------------------------------------------------
    op.drop_column("users", "telegram_chat_id")

    # --- notification_channels ------------------------------------------------------
    op.drop_constraint(
        op.f("uq_notification_channels_user_id_type_address"),
        "notification_channels",
        type_="unique",
    )
    for column in ("external_user_id", "label", "delivery_error"):
        op.add_column("notification_channels", sa.Column(column, sa.Text(), nullable=True))
    for column in ("unlinked_at", "delivery_error_at"):
        op.add_column(
            "notification_channels", sa.Column(column, sa.DateTime(timezone=True), nullable=True)
        )
    op.create_index(
        "uq_notification_channels_user_type_active",
        "notification_channels",
        ["user_id", "type"],
        unique=True,
        postgresql_where=sa.text("unlinked_at IS NULL"),
    )
    op.create_index(
        "uq_notification_channels_type_address_active",
        "notification_channels",
        ["type", "address"],
        unique=True,
        postgresql_where=sa.text("unlinked_at IS NULL"),
    )

    # --- notifications ---------------------------------------------------------------
    op.execute("DELETE FROM notifications")  # never written before this migration
    op.add_column("notifications", sa.Column("workspace_id", sa.Uuid(), nullable=True))
    op.add_column("notifications", sa.Column("kind", sa.Text(), nullable=False))
    op.add_column("notifications", sa.Column("parent_id", sa.Uuid(), nullable=True))
    op.add_column(
        "notifications",
        sa.Column("run_after", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
    )
    op.add_column(
        "notifications",
        sa.Column("sync_pending", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    for column in ("content_hash", "pending_confirm"):
        op.add_column("notifications", sa.Column(column, sa.Text(), nullable=True))
    for column in ("edited_at", "pending_confirm_until"):
        op.add_column("notifications", sa.Column(column, sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "notifications",
        sa.Column("body", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    _replace_check(
        "notifications",
        "status",
        _in("status", ("pending", "sent", "failed", "skipped", "digested")),
    )
    op.create_check_constraint(
        op.f("ck_notifications_kind"),
        "notifications",
        _in("kind", ("alert", "reply", "digest", "test", "system")),
    )
    op.create_check_constraint(
        op.f("ck_notifications_pending_confirm"),
        "notifications",
        _in("pending_confirm", ("kill", "resume")),
    )
    op.create_foreign_key(
        op.f("fk_notifications_workspace_id_workspaces"),
        "notifications",
        "workspaces",
        ["workspace_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_notifications_parent_id_notifications"),
        "notifications",
        "notifications",
        ["parent_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(
        op.f("fk_notifications_incident_id_incidents"), "notifications", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_notifications_incident_id_incidents"),
        "notifications",
        "incidents",
        ["incident_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(
        "uq_notifications_alert_incident_channel",
        "notifications",
        ["incident_id", "channel_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'alert'"),
    )
    op.create_index(
        "ix_notifications_due",
        "notifications",
        ["run_after"],
        postgresql_where=sa.text("status = 'pending' OR sync_pending"),
    )
    op.create_index(
        "ix_notifications_workspace_created", "notifications", ["workspace_id", "created_at"]
    )

    # --- incidents, incident_events, commands ----------------------------------------
    op.add_column("incidents", sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True))
    _replace_check(
        "incident_events",
        "kind",
        _in("kind", ("opened", "action", "acknowledged", "resolved", "note", "notified")),
    )
    _replace_check("commands", "source", _in("source", ("dashboard", "system", "telegram")))

    # --- new tables ----------------------------------------------------------------
    op.create_table(
        "channel_link_codes",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("code_hash", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("type IN ('telegram')", name=op.f("ck_channel_link_codes_type")),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_channel_link_codes_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_channel_link_codes")),
        sa.UniqueConstraint("code_hash", name=op.f("uq_channel_link_codes_code_hash")),
    )
    op.create_index(
        op.f("ix_channel_link_codes_user_id"), "channel_link_codes", ["user_id"], unique=False
    )
    op.create_table(
        "alert_preferences",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "muted_types",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{budget_soft}'::text[]"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.CheckConstraint(
            "muted_types <@ ARRAY[" + ", ".join(repr(k) for k in PREFERENCE_KEYS) + "]::text[]",
            name=op.f("ck_alert_preferences_muted_types_known"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_alert_preferences_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_alert_preferences_workspace_id_workspaces"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", "workspace_id", name=op.f("pk_alert_preferences")),
    )
    op.create_table(
        "action_tokens",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("notification_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("incident_id", sa.Uuid(), nullable=True),
        sa.Column("agent_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("used_by", sa.Uuid(), nullable=True),
        sa.CheckConstraint(_in("action", ACTIONS), name=op.f("ck_action_tokens_action")),
        sa.ForeignKeyConstraint(
            ["notification_id"],
            ["notifications.id"],
            name=op.f("fk_action_tokens_notification_id_notifications"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["incident_id"],
            ["incidents.id"],
            name=op.f("fk_action_tokens_incident_id_incidents"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.id"],
            name=op.f("fk_action_tokens_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["used_by"],
            ["users.id"],
            name=op.f("fk_action_tokens_used_by_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_action_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_action_tokens_token_hash")),
    )
    op.create_index(
        "ix_action_tokens_open",
        "action_tokens",
        ["notification_id"],
        postgresql_where=sa.text("voided_at IS NULL AND used_at IS NULL"),
    )
    op.create_table(
        "channel_status",
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("bot_username", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("holder", sa.Text(), nullable=True),
        sa.Column("last_poll_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.CheckConstraint(
            _in("state", ("off", "starting", "polling", "conflict", "unauthorized", "error")),
            name=op.f("ck_channel_status_state"),
        ),
        sa.CheckConstraint("type IN ('telegram')", name=op.f("ck_channel_status_type")),
        sa.PrimaryKeyConstraint("type", name=op.f("pk_channel_status")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("channel_status")
    op.drop_index("ix_action_tokens_open", table_name="action_tokens")
    op.drop_table("action_tokens")
    op.drop_table("alert_preferences")
    op.drop_index(op.f("ix_channel_link_codes_user_id"), table_name="channel_link_codes")
    op.drop_table("channel_link_codes")
    op.execute("UPDATE commands SET source = 'dashboard' WHERE source = 'telegram'")
    _replace_check("commands", "source", "source IN ('dashboard', 'system')")
    op.execute("DELETE FROM incident_events WHERE kind = 'notified'")
    _replace_check(
        "incident_events",
        "kind",
        "kind IN ('opened', 'action', 'acknowledged', 'resolved', 'note')",
    )
    op.drop_column("incidents", "notified_at")
    op.execute("DELETE FROM notifications")
    op.drop_index("ix_notifications_workspace_created", table_name="notifications")
    op.drop_index("ix_notifications_due", table_name="notifications")
    op.drop_index("uq_notifications_alert_incident_channel", table_name="notifications")
    op.drop_constraint(
        op.f("fk_notifications_incident_id_incidents"), "notifications", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_notifications_incident_id_incidents"),
        "notifications",
        "incidents",
        ["incident_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.drop_constraint(
        op.f("fk_notifications_parent_id_notifications"), "notifications", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_notifications_workspace_id_workspaces"), "notifications", type_="foreignkey"
    )
    op.drop_constraint(op.f("ck_notifications_pending_confirm"), "notifications", type_="check")
    op.drop_constraint(op.f("ck_notifications_kind"), "notifications", type_="check")
    _replace_check("notifications", "status", "status IN ('pending', 'sent', 'failed')")
    for column in (
        "body",
        "pending_confirm_until",
        "edited_at",
        "pending_confirm",
        "content_hash",
        "sync_pending",
        "run_after",
        "parent_id",
        "kind",
        "workspace_id",
    ):
        op.drop_column("notifications", column)
    op.drop_index(
        "uq_notification_channels_type_address_active", table_name="notification_channels"
    )
    op.drop_index("uq_notification_channels_user_type_active", table_name="notification_channels")
    op.execute("DELETE FROM notification_channels WHERE unlinked_at IS NOT NULL")
    for column in (
        "delivery_error_at",
        "delivery_error",
        "unlinked_at",
        "label",
        "external_user_id",
    ):
        op.drop_column("notification_channels", column)
    op.create_unique_constraint(
        op.f("uq_notification_channels_user_id_type_address"),
        "notification_channels",
        ["user_id", "type", "address"],
    )
    op.add_column("users", sa.Column("telegram_chat_id", sa.BigInteger(), nullable=True))
