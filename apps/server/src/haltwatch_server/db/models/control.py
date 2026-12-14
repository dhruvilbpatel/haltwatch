"""Incidents, pause/resume/kill commands and approval requests."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Index, func, text
from sqlalchemy.orm import Mapped, mapped_column

from haltwatch_server.db.models.base import Base, check_in, fk, uuid_pk

INCIDENT_TYPES = (
    "budget_exceeded",
    "agent_dead",
    "run_stuck",
    "schedule_missed",
    "loop_detected",
    "other",
)
INCIDENT_SEVERITIES = ("info", "warning", "critical")
INCIDENT_STATUSES = ("open", "acknowledged", "resolved")
INCIDENT_RESOLUTIONS = ("manual", "period_reset", "auto")
INCIDENT_EVENT_KINDS = ("opened", "action", "acknowledged", "resolved", "note", "notified")
EVENT_ACTOR_TYPES = ("system", "user", "agent")
COMMAND_TYPES = ("pause", "resume", "kill")
COMMAND_SOURCES = ("dashboard", "system", "telegram")
APPROVAL_STATUSES = ("pending", "approved", "denied", "expired")
DECIDED_VIA = ("dashboard", "telegram", "system")


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        check_in("type", INCIDENT_TYPES),
        check_in("severity", INCIDENT_SEVERITIES),
        check_in("status", INCIDENT_STATUSES),
        check_in("resolution", INCIDENT_RESOLUTIONS),
        Index("ix_incidents_workspace_status_opened", "workspace_id", "status", "opened_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"))
    agent_id: Mapped[uuid.UUID | None] = mapped_column(fk("agents.id"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(fk("runs.id"))
    type: Mapped[str]
    severity: Mapped[str]
    status: Mapped[str] = mapped_column(server_default="open")
    summary: Mapped[str] = mapped_column(server_default="")
    # One incident per thing that went wrong, e.g. budget:<id>:<period_start>.
    dedupe_key: Mapped[str | None] = mapped_column(unique=True)
    opened_at: Mapped[datetime] = mapped_column(server_default=func.now())
    acknowledged_at: Mapped[datetime | None]
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
    resolved_at: Mapped[datetime | None]
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
    resolution: Mapped[str | None]
    action_taken: Mapped[str | None]
    notified_at: Mapped[datetime | None]
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class IncidentEvent(Base):
    """What Haltwatch and people did about an incident. Append-only (a trigger rejects UPDATE)."""

    __tablename__ = "incident_events"
    __table_args__ = (
        check_in("kind", INCIDENT_EVENT_KINDS),
        check_in("actor_type", EVENT_ACTOR_TYPES),
        Index("ix_incident_events_incident_at", "incident_id", "at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    incident_id: Mapped[uuid.UUID] = mapped_column(fk("incidents.id", ondelete="CASCADE"))
    at: Mapped[datetime] = mapped_column(server_default=func.now())
    kind: Mapped[str]
    actor_type: Mapped[str]
    actor_id: Mapped[uuid.UUID | None]
    message: Mapped[str]
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))


class Command(Base):
    __tablename__ = "commands"
    __table_args__ = (
        check_in("type", COMMAND_TYPES),
        check_in("source", COMMAND_SOURCES),
        Index("ix_commands_agent_issued", "agent_id", "issued_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"), index=True)
    type: Mapped[str]
    source: Mapped[str] = mapped_column(server_default="dashboard")
    reason: Mapped[str | None]
    issued_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
    incident_id: Mapped[uuid.UUID | None] = mapped_column(fk("incidents.id", ondelete="SET NULL"))
    issued_at: Mapped[datetime] = mapped_column(server_default=func.now())
    acknowledged_at: Mapped[datetime | None]
    idempotency_key: Mapped[str | None] = mapped_column(unique=True)


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        check_in("status", APPROVAL_STATUSES),
        check_in("decided_via", DECIDED_VIA),
        Index("ix_approval_requests_status_expires", "status", "expires_at"),
        Index("ix_approval_requests_workspace_requested", "workspace_id", "requested_at"),
        Index(
            "uq_approval_requests_pending_call",
            "agent_id",
            "tool_name",
            "input_fp",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"), index=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(fk("runs.id"))
    trace_id: Mapped[str | None]
    tool_name: Mapped[str]
    summary: Mapped[str]  # one redacted line of the preview, '' once wiped
    input_fp: Mapped[str]
    preview: Mapped[dict[str, Any] | None]
    preview_wiped_at: Mapped[datetime | None]
    rule_id: Mapped[uuid.UUID | None] = mapped_column(fk("tool_rules.id", ondelete="SET NULL"))
    rule_pattern: Mapped[str]
    timeout_s: Mapped[int]
    status: Mapped[str] = mapped_column(server_default="pending")
    requested_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime]
    waiting_seen_at: Mapped[datetime | None]
    decided_at: Mapped[datetime | None]
    decided_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
    decided_via: Mapped[str | None]
    reason: Mapped[str | None]  # what the agent is told on a denial or an expiry
    idempotency_key: Mapped[str] = mapped_column(unique=True)
