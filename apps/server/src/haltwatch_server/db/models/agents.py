"""Agents and the policies attached to them: budgets, usage, leases and tool rules."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    ForeignKey,
    Index,
    Numeric,
    SmallInteger,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from haltwatch_server.db.models.base import (
    Base,
    check_in,
    created_at_column,
    fk,
    updated_at_column,
    uuid_pk,
)

AGENT_CONNECTIONS = ("sdk", "otel", "n8n", "heartbeat")
AGENT_LIFECYCLES = ("short_lived", "always_on", "scheduled")
FAILURE_MODES = ("fail_open", "fail_closed")
AGENT_STATUSES = ("active", "paused", "killed", "archived")
AGENT_HEALTH = ("healthy", "stuck", "dead", "stopped", "unknown")
STATUS_CAUSES = ("manual", "budget", "loop")
BUDGET_PERIODS = ("run", "day", "month")
BUDGET_ACTIONS = ("pause", "kill", "alert", "stop_run")
TOOL_RULE_ACTIONS = ("allow", "deny", "approve")
TOOL_PATTERN_CHECK = "tool_pattern ~ '^[A-Za-z0-9_.:/*-]{1,100}$'"
LEASE_RELEASE_REASONS = ("released", "renewed", "expired", "run_ended")
# Run budgets stop the run or alert; day and month budgets act on agents or alert.
PERIOD_ACTION_CHECK = (
    "(period = 'run' AND action_on_exceed IN ('stop_run', 'alert')) OR "
    "(period IN ('day', 'month') AND action_on_exceed IN ('pause', 'kill', 'alert'))"
)


class Agent(Base):
    __tablename__ = "agents"
    __table_args__ = (
        UniqueConstraint("workspace_id", "name"),
        Index("ix_agents_health_last_seen", "health", "last_seen_at"),
        check_in("connection", AGENT_CONNECTIONS),
        check_in("lifecycle", AGENT_LIFECYCLES),
        check_in("failure_mode", FAILURE_MODES),
        check_in("status", AGENT_STATUSES),
        check_in("health", AGENT_HEALTH),
        check_in("status_cause", STATUS_CAUSES),
        CheckConstraint("dead_after_s BETWEEN 30 AND 86400", name="dead_after_s_range"),
        CheckConstraint("stuck_after_min BETWEEN 1 AND 1440", name="stuck_after_min_range"),
        CheckConstraint(
            "loop_threshold = 0 OR loop_threshold BETWEEN 2 AND 100", name="loop_threshold_range"
        ),
        CheckConstraint("schedule_grace_min BETWEEN 1 AND 1440", name="schedule_grace_min_range"),
        Index(
            "ix_agents_always_on_last_seen",
            "last_seen_at",
            postgresql_where=text("lifecycle = 'always_on'"),
        ),
        Index(
            "ix_agents_next_due", "next_due_at", postgresql_where=text("next_due_at IS NOT NULL")
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"))
    name: Mapped[str]
    framework: Mapped[str | None]
    framework_version: Mapped[str | None]  # reported by the SDK adapter
    sdk_version: Mapped[str | None]
    connection: Mapped[str]
    lifecycle: Mapped[str]
    schedule: Mapped[str | None]
    # Health thresholds; null means the workspace default. loop_threshold 0 is off.
    dead_after_s: Mapped[int | None]
    stuck_after_min: Mapped[int | None]
    loop_threshold: Mapped[int | None]
    schedule_grace_min: Mapped[int] = mapped_column(server_default="5")
    failure_mode: Mapped[str] = mapped_column(server_default="fail_open")
    status: Mapped[str] = mapped_column(server_default="active")
    health: Mapped[str] = mapped_column(server_default="unknown")
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
    capture_content: Mapped[bool] = mapped_column(server_default=false())
    last_seen_at: Mapped[datetime | None]
    stopped_at: Mapped[datetime | None]  # set by a clean SDK shutdown, cleared by a check-in
    next_due_at: Mapped[datetime | None]  # the next cron time not yet checked
    # Why the agent is paused or killed, and the incident that did it (budget pauses).
    status_cause: Mapped[str | None]
    # use_alter: agents and incidents reference each other; this side breaks the cycle.
    status_incident_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("incidents.id", ondelete="SET NULL", use_alter=True)
    )
    status_changed_at: Mapped[datetime | None]
    # Bumped with every tool-rule change; the SDK refetches its rules when it moves.
    rules_version: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Budget(Base):
    __tablename__ = "budgets"
    __table_args__ = (
        check_in("period", BUDGET_PERIODS),
        check_in("action_on_exceed", BUDGET_ACTIONS),
        CheckConstraint(PERIOD_ACTION_CHECK, name="period_action"),
        CheckConstraint("limit_amount > 0", name="limit_positive"),
        CheckConstraint("soft_alert_pct BETWEEN 1 AND 100", name="soft_alert_pct_range"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        Index(
            "ux_budgets_workspace_period",
            "workspace_id",
            "period",
            unique=True,
            postgresql_where=text("agent_id IS NULL"),
        ),
        Index(
            "ux_budgets_agent_period",
            "agent_id",
            "period",
            unique=True,
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"), index=True)
    agent_id: Mapped[uuid.UUID | None] = mapped_column(fk("agents.id"))
    period: Mapped[str]
    limit_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2))
    currency: Mapped[str] = mapped_column(CHAR(3))
    soft_alert_pct: Mapped[int] = mapped_column(SmallInteger, server_default="80")
    action_on_exceed: Mapped[str]
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class BudgetUsage(Base):
    __tablename__ = "budget_usage"
    __table_args__ = (
        CheckConstraint("spent >= 0", name="spent_non_negative"),
        CheckConstraint("reserved >= 0", name="reserved_non_negative"),
    )

    budget_id: Mapped[uuid.UUID] = mapped_column(
        fk("budgets.id", ondelete="CASCADE"), primary_key=True
    )
    period_start: Mapped[datetime] = mapped_column(primary_key=True)
    spent: Mapped[Decimal] = mapped_column(Numeric(14, 4), server_default="0")
    reserved: Mapped[Decimal] = mapped_column(Numeric(14, 4), server_default="0")
    updated_at: Mapped[datetime] = updated_at_column()


class RunBudgetUsage(Base):
    """Spend and reservations of a `run` budget, one row per run."""

    __tablename__ = "run_budget_usage"
    __table_args__ = (
        CheckConstraint("spent >= 0", name="spent_non_negative"),
        CheckConstraint("reserved >= 0", name="reserved_non_negative"),
    )

    budget_id: Mapped[uuid.UUID] = mapped_column(
        fk("budgets.id", ondelete="CASCADE"), primary_key=True
    )
    run_id: Mapped[uuid.UUID] = mapped_column(fk("runs.id", ondelete="CASCADE"), primary_key=True)
    spent: Mapped[Decimal] = mapped_column(Numeric(14, 4), server_default="0")
    reserved: Mapped[Decimal] = mapped_column(Numeric(14, 4), server_default="0")
    updated_at: Mapped[datetime] = updated_at_column()


class BudgetLease(Base):
    """Money an SDK process may spend locally; reserved on every applicable budget."""

    __tablename__ = "budget_leases"
    __table_args__ = (
        check_in("release_reason", LEASE_RELEASE_REASONS),
        Index(
            "ix_budget_leases_open_expires",
            "expires_at",
            postgresql_where=text("released_at IS NULL"),
        ),
        Index(
            "ix_budget_leases_released_held",
            "released_at",
            postgresql_where=text("held > 0 AND released_at IS NOT NULL"),
        ),
        CheckConstraint("held >= 0", name="held_non_negative"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"))
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"))
    run_id: Mapped[uuid.UUID] = mapped_column(fk("runs.id", ondelete="CASCADE"), index=True)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 4))  # NULL: unlimited
    amount_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    # The reservation this lease still holds on each of its budgets: its amount while open;
    # after release, what the SDK reported spending that ingest hasn't settled yet.
    held: Mapped[Decimal] = mapped_column(Numeric(14, 4), server_default="0")
    # Spend ingest has settled against this lease (spans carrying haltwatch.lease.id).
    settled: Mapped[Decimal] = mapped_column(Numeric(14, 4), server_default="0")
    granted_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    released_at: Mapped[datetime | None]
    release_reason: Mapped[str | None]
    reported_consumed_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))


class BudgetLeaseItem(Base):
    __tablename__ = "budget_lease_items"
    __table_args__ = (
        CheckConstraint("(period_start IS NULL) <> (run_id IS NULL)", name="one_scope"),
    )

    lease_id: Mapped[uuid.UUID] = mapped_column(
        fk("budget_leases.id", ondelete="CASCADE"), primary_key=True
    )
    budget_id: Mapped[uuid.UUID] = mapped_column(
        fk("budgets.id", ondelete="CASCADE"), primary_key=True
    )
    period_start: Mapped[datetime | None]
    run_id: Mapped[uuid.UUID | None] = mapped_column(fk("runs.id", ondelete="CASCADE"))
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 4))


class ToolRule(Base):
    __tablename__ = "tool_rules"
    __table_args__ = (
        check_in("action", TOOL_RULE_ACTIONS),
        UniqueConstraint("agent_id", "tool_pattern"),
        CheckConstraint("approval_timeout_s BETWEEN 60 AND 3600", name="approval_timeout_s_range"),
        CheckConstraint(TOOL_PATTERN_CHECK, name="tool_pattern_format"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"), index=True)
    tool_pattern: Mapped[str]
    action: Mapped[str]
    approval_timeout_s: Mapped[int] = mapped_column(server_default="600")
    created_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
