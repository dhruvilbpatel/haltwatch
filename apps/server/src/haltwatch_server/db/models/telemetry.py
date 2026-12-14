"""Runs and telemetry. spans, span_contents and heartbeats are partitioned by day."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import CHAR, BigInteger, Index, Numeric, UniqueConstraint, false, func, text
from sqlalchemy.orm import Mapped, mapped_column

from haltwatch_server.db.models.base import Base, check_in, fk, uuid_pk

RUN_STATUSES = ("running", "succeeded", "failed", "stopped", "abandoned")
SPAN_KINDS = ("agent", "model", "tool", "handoff", "other")
SPAN_STATUSES = ("ok", "error", "unset")


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        check_in("status", RUN_STATUSES),
        UniqueConstraint("agent_id", "trace_id"),
        Index("ix_runs_agent_started", "agent_id", "started_at"),
        Index("ix_runs_status_last_activity", "status", "last_activity_at"),
        Index("ix_runs_workspace_started", "workspace_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"))
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"))
    trace_id: Mapped[str] = mapped_column(CHAR(32))
    status: Mapped[str] = mapped_column(server_default="running")
    trigger: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    ended_at: Mapped[datetime | None]
    model_calls: Mapped[int] = mapped_column(server_default="0")
    tool_calls: Mapped[int] = mapped_column(server_default="0")
    tokens_in: Mapped[int] = mapped_column(BigInteger, server_default="0")
    tokens_out: Mapped[int] = mapped_column(BigInteger, server_default="0")
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8), server_default="0")
    error_summary: Mapped[str | None]
    last_activity_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # Loop counting for this run only considers spans from here on (reset on resume).
    loop_checked_from: Mapped[datetime | None]


class Span(Base):
    __tablename__ = "spans"
    __table_args__ = (
        check_in("kind", SPAN_KINDS),
        check_in("status", SPAN_STATUSES),
        Index("ix_spans_run_start", "run_id", "start_time"),
        Index("ix_spans_run_tool_fp", "run_id", "tool_input_fp"),
        Index("ix_spans_workspace_start", "workspace_id", "start_time"),
        {"postgresql_partition_by": "RANGE (start_time)"},
    )

    start_time: Mapped[datetime] = mapped_column(primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"), primary_key=True)
    trace_id: Mapped[str] = mapped_column(CHAR(32), primary_key=True)
    span_id: Mapped[str] = mapped_column(CHAR(16), primary_key=True)
    run_id: Mapped[uuid.UUID | None] = mapped_column(fk("runs.id"))
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"))
    parent_span_id: Mapped[str | None] = mapped_column(CHAR(16))
    kind: Mapped[str]
    name: Mapped[str]
    provider: Mapped[str | None]
    model: Mapped[str | None]
    tool_name: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="unset")
    duration_ms: Mapped[int | None]
    tokens_in: Mapped[int | None]
    tokens_out: Mapped[int | None]
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    priced: Mapped[bool] = mapped_column(server_default=false())
    tool_input_fp: Mapped[str | None] = mapped_column(CHAR(16))
    attributes: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    truncated: Mapped[bool] = mapped_column(server_default=false())
    received_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SpanContent(Base):
    """Full prompts and outputs; only stored when capture is on.

    No foreign key to spans: Postgres blocks dropping a referenced partition, and the
    shorter content retention already keeps the two tables consistent.
    """

    __tablename__ = "span_contents"
    __table_args__ = ({"postgresql_partition_by": "RANGE (span_start_time)"},)

    span_start_time: Mapped[datetime] = mapped_column(primary_key=True)
    trace_id: Mapped[str] = mapped_column(CHAR(32), primary_key=True)
    span_id: Mapped[str] = mapped_column(CHAR(16), primary_key=True)
    input_text: Mapped[str | None]
    output_text: Mapped[str | None]
    expires_at: Mapped[datetime]


class Heartbeat(Base):
    __tablename__ = "heartbeats"
    __table_args__ = ({"postgresql_partition_by": "RANGE (received_at)"},)

    received_at: Mapped[datetime] = mapped_column(primary_key=True, server_default=func.now())
    id: Mapped[uuid.UUID] = uuid_pk()
    agent_id: Mapped[uuid.UUID] = mapped_column(fk("agents.id"))
    run_id: Mapped[uuid.UUID | None] = mapped_column(fk("runs.id"))
