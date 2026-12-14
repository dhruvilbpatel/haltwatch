"""m3a control: budgets, leases, incidents, commands and exchange rates

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-10 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERIOD_ACTION_CHECK = (
    "(period = 'run' AND action_on_exceed IN ('stop_run', 'alert')) OR "
    "(period IN ('day', 'month') AND action_on_exceed IN ('pause', 'kill', 'alert'))"
)

APPEND_ONLY = """
CREATE FUNCTION incident_events_no_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'incident_events is append-only';
END;
$$
"""


def upgrade() -> None:
    """Upgrade schema."""
    # --- budgets ---------------------------------------------------------------------
    op.drop_constraint(op.f("ck_budgets_action_on_exceed"), "budgets", type_="check")
    op.create_check_constraint(
        op.f("ck_budgets_action_on_exceed"),
        "budgets",
        "action_on_exceed IN ('pause', 'kill', 'alert', 'stop_run')",
    )
    op.create_check_constraint(op.f("ck_budgets_period_action"), "budgets", PERIOD_ACTION_CHECK)
    op.create_index(
        "ux_budgets_workspace_period",
        "budgets",
        ["workspace_id", "period"],
        unique=True,
        postgresql_where=sa.text("agent_id IS NULL"),
    )
    op.create_index(
        "ux_budgets_agent_period",
        "budgets",
        ["agent_id", "period"],
        unique=True,
        postgresql_where=sa.text("agent_id IS NOT NULL"),
    )
    op.drop_constraint(
        op.f("fk_budget_usage_budget_id_budgets"), "budget_usage", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_budget_usage_budget_id_budgets"),
        "budget_usage",
        "budgets",
        ["budget_id"],
        ["id"],
        ondelete="CASCADE",
    )

    # --- incidents and their events --------------------------------------------------
    op.add_column("incidents", sa.Column("summary", sa.Text(), server_default="", nullable=False))
    op.add_column("incidents", sa.Column("dedupe_key", sa.Text(), nullable=True))
    op.add_column("incidents", sa.Column("acknowledged_by", sa.Uuid(), nullable=True))
    op.add_column("incidents", sa.Column("resolved_by", sa.Uuid(), nullable=True))
    op.add_column("incidents", sa.Column("resolution", sa.Text(), nullable=True))
    op.create_unique_constraint(op.f("uq_incidents_dedupe_key"), "incidents", ["dedupe_key"])
    op.create_foreign_key(
        op.f("fk_incidents_acknowledged_by_users"),
        "incidents",
        "users",
        ["acknowledged_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_incidents_resolved_by_users"),
        "incidents",
        "users",
        ["resolved_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_incidents_resolution"), "incidents", "resolution IN ('manual', 'period_reset')"
    )
    op.create_table(
        "incident_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("incident_id", sa.Uuid(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("actor_type", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('opened', 'action', 'acknowledged', 'resolved', 'note')",
            name=op.f("ck_incident_events_kind"),
        ),
        sa.CheckConstraint(
            "actor_type IN ('system', 'user', 'agent')",
            name=op.f("ck_incident_events_actor_type"),
        ),
        sa.ForeignKeyConstraint(
            ["incident_id"],
            ["incidents.id"],
            name=op.f("fk_incident_events_incident_id_incidents"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_incident_events")),
    )
    op.create_index(
        "ix_incident_events_incident_at", "incident_events", ["incident_id", "at"], unique=False
    )
    op.execute(APPEND_ONLY)
    op.execute(
        "CREATE TRIGGER incident_events_no_update BEFORE UPDATE ON incident_events "
        "FOR EACH ROW EXECUTE FUNCTION incident_events_no_update()"
    )

    # --- agents ----------------------------------------------------------------------
    op.add_column("agents", sa.Column("status_cause", sa.Text(), nullable=True))
    op.add_column("agents", sa.Column("status_incident_id", sa.Uuid(), nullable=True))
    op.add_column(
        "agents", sa.Column("status_changed_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_agents_status_cause"), "agents", "status_cause IN ('manual', 'budget')"
    )
    op.create_foreign_key(
        op.f("fk_agents_status_incident_id_incidents"),
        "agents",
        "incidents",
        ["status_incident_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # --- commands --------------------------------------------------------------------
    op.add_column(
        "commands", sa.Column("source", sa.Text(), server_default="dashboard", nullable=False)
    )
    op.add_column("commands", sa.Column("incident_id", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        op.f("ck_commands_source"), "commands", "source IN ('dashboard', 'system')"
    )
    op.create_foreign_key(
        op.f("fk_commands_incident_id_incidents"),
        "commands",
        "incidents",
        ["incident_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_commands_agent_issued", "commands", ["agent_id", "issued_at"], unique=False)

    # --- exchange rates and workspace control settings --------------------------------
    op.add_column("fx_rates", sa.Column("source", sa.Text(), server_default="ecb", nullable=False))
    op.create_check_constraint(
        op.f("ck_fx_rates_source"), "fx_rates", "source IN ('ecb', 'bundled')"
    )
    op.add_column(
        "workspaces",
        sa.Column("fx_override_per_usd", sa.Numeric(precision=18, scale=8), nullable=True),
    )
    op.add_column(
        "workspaces", sa.Column("lease_cap", sa.Numeric(precision=14, scale=2), nullable=True)
    )
    op.create_check_constraint(
        op.f("ck_workspaces_fx_override_positive"), "workspaces", "fx_override_per_usd > 0"
    )
    op.create_check_constraint(
        op.f("ck_workspaces_lease_cap_positive"), "workspaces", "lease_cap > 0"
    )

    # --- run budget usage and leases --------------------------------------------------
    op.create_table(
        "run_budget_usage",
        sa.Column("budget_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("spent", sa.Numeric(precision=14, scale=4), server_default="0", nullable=False),
        sa.Column(
            "reserved", sa.Numeric(precision=14, scale=4), server_default="0", nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("spent >= 0", name=op.f("ck_run_budget_usage_spent_non_negative")),
        sa.CheckConstraint("reserved >= 0", name=op.f("ck_run_budget_usage_reserved_non_negative")),
        sa.ForeignKeyConstraint(
            ["budget_id"],
            ["budgets.id"],
            name=op.f("fk_run_budget_usage_budget_id_budgets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_run_budget_usage_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("budget_id", "run_id", name=op.f("pk_run_budget_usage")),
    )
    op.create_table(
        "budget_leases",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuidv7()"), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=14, scale=4), nullable=True),
        sa.Column("amount_usd", sa.Numeric(precision=18, scale=8), nullable=True),
        sa.Column("held", sa.Numeric(precision=14, scale=4), server_default="0", nullable=False),
        sa.Column("settled", sa.Numeric(precision=14, scale=4), server_default="0", nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("release_reason", sa.Text(), nullable=True),
        sa.Column("reported_consumed_usd", sa.Numeric(precision=18, scale=8), nullable=True),
        sa.CheckConstraint(
            "release_reason IN ('released', 'renewed', 'expired', 'run_ended')",
            name=op.f("ck_budget_leases_release_reason"),
        ),
        sa.CheckConstraint("held >= 0", name=op.f("ck_budget_leases_held_non_negative")),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            name=op.f("fk_budget_leases_workspace_id_workspaces"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.id"],
            name=op.f("fk_budget_leases_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_budget_leases_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_budget_leases")),
    )
    op.create_index(
        "ix_budget_leases_open_expires",
        "budget_leases",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("released_at IS NULL"),
    )
    op.create_index(op.f("ix_budget_leases_run_id"), "budget_leases", ["run_id"], unique=False)
    op.create_index(
        "ix_budget_leases_released_held",
        "budget_leases",
        ["released_at"],
        unique=False,
        postgresql_where=sa.text("held > 0 AND released_at IS NOT NULL"),
    )
    op.create_table(
        "budget_lease_items",
        sa.Column("lease_id", sa.Uuid(), nullable=False),
        sa.Column("budget_id", sa.Uuid(), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column("amount", sa.Numeric(precision=14, scale=4), nullable=False),
        sa.CheckConstraint(
            "(period_start IS NULL) <> (run_id IS NULL)",
            name=op.f("ck_budget_lease_items_one_scope"),
        ),
        sa.ForeignKeyConstraint(
            ["lease_id"],
            ["budget_leases.id"],
            name=op.f("fk_budget_lease_items_lease_id_budget_leases"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["budget_id"],
            ["budgets.id"],
            name=op.f("fk_budget_lease_items_budget_id_budgets"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_budget_lease_items_run_id_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("lease_id", "budget_id", name=op.f("pk_budget_lease_items")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("budget_lease_items")
    op.drop_index("ix_budget_leases_released_held", table_name="budget_leases")
    op.drop_index(op.f("ix_budget_leases_run_id"), table_name="budget_leases")
    op.drop_index("ix_budget_leases_open_expires", table_name="budget_leases")
    op.drop_table("budget_leases")
    op.drop_table("run_budget_usage")
    op.drop_constraint(op.f("ck_workspaces_lease_cap_positive"), "workspaces", type_="check")
    op.drop_constraint(op.f("ck_workspaces_fx_override_positive"), "workspaces", type_="check")
    op.drop_column("workspaces", "lease_cap")
    op.drop_column("workspaces", "fx_override_per_usd")
    op.drop_constraint(op.f("ck_fx_rates_source"), "fx_rates", type_="check")
    op.drop_column("fx_rates", "source")
    op.drop_index("ix_commands_agent_issued", table_name="commands")
    op.drop_constraint(op.f("fk_commands_incident_id_incidents"), "commands", type_="foreignkey")
    op.drop_constraint(op.f("ck_commands_source"), "commands", type_="check")
    op.drop_column("commands", "incident_id")
    op.drop_column("commands", "source")
    op.drop_constraint(op.f("fk_agents_status_incident_id_incidents"), "agents", type_="foreignkey")
    op.drop_constraint(op.f("ck_agents_status_cause"), "agents", type_="check")
    op.drop_column("agents", "status_changed_at")
    op.drop_column("agents", "status_incident_id")
    op.drop_column("agents", "status_cause")
    op.execute("DROP TRIGGER IF EXISTS incident_events_no_update ON incident_events")
    op.execute("DROP FUNCTION IF EXISTS incident_events_no_update()")
    op.drop_index("ix_incident_events_incident_at", table_name="incident_events")
    op.drop_table("incident_events")
    op.drop_constraint(op.f("ck_incidents_resolution"), "incidents", type_="check")
    op.drop_constraint(op.f("fk_incidents_resolved_by_users"), "incidents", type_="foreignkey")
    op.drop_constraint(op.f("fk_incidents_acknowledged_by_users"), "incidents", type_="foreignkey")
    op.drop_constraint(op.f("uq_incidents_dedupe_key"), "incidents", type_="unique")
    op.drop_column("incidents", "resolution")
    op.drop_column("incidents", "resolved_by")
    op.drop_column("incidents", "acknowledged_by")
    op.drop_column("incidents", "dedupe_key")
    op.drop_column("incidents", "summary")
    op.drop_constraint(
        op.f("fk_budget_usage_budget_id_budgets"), "budget_usage", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_budget_usage_budget_id_budgets"),
        "budget_usage",
        "budgets",
        ["budget_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.drop_index("ux_budgets_agent_period", table_name="budgets")
    op.drop_index("ux_budgets_workspace_period", table_name="budgets")
    op.drop_constraint(op.f("ck_budgets_period_action"), "budgets", type_="check")
    op.drop_constraint(op.f("ck_budgets_action_on_exceed"), "budgets", type_="check")
    op.create_check_constraint(
        op.f("ck_budgets_action_on_exceed"),
        "budgets",
        "action_on_exceed IN ('pause', 'kill', 'alert')",
    )
