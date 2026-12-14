"""Notification channels, the alert outbox, action tokens, link codes and the job queue."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, Index, LargeBinary, func, text, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Text

from haltwatch_server.db.models.base import (
    Base,
    check_in,
    created_at_column,
    fk,
    updated_at_column,
    uuid_pk,
)

CHANNEL_TYPES = ("telegram",)
NOTIFICATION_STATUSES = ("pending", "sent", "failed", "skipped", "digested")
NOTIFICATION_KINDS = ("alert", "reply", "digest", "test", "system", "approval")
PENDING_CONFIRMS = ("kill", "resume")
ACTION_KINDS = (
    "resume",
    "resume_confirm",
    "pause",
    "kill",
    "kill_confirm",
    "cancel",
    "acknowledge",
    "approve",
    "deny",
)
CHANNEL_STATES = ("off", "starting", "polling", "conflict", "unauthorized", "error")
PREFERENCE_KEYS = (
    "budget_exceeded",
    "budget_soft",
    "agent_dead",
    "run_stuck",
    "schedule_missed",
    "loop_detected",
    "other",
)
DEFAULT_MUTED = ("budget_soft",)


class NotificationChannel(Base):
    """Where one user gets alerts. Unlinking is soft, so delivery history keeps its channel."""

    __tablename__ = "notification_channels"
    __table_args__ = (
        check_in("type", CHANNEL_TYPES),
        Index(
            "uq_notification_channels_user_type_active",
            "user_id",
            "type",
            unique=True,
            postgresql_where=text("unlinked_at IS NULL"),
        ),
        Index(
            "uq_notification_channels_type_address_active",
            "type",
            "address",
            unique=True,
            postgresql_where=text("unlinked_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(fk("users.id"))
    type: Mapped[str]
    address: Mapped[str]  # Telegram: the chat ID
    external_user_id: Mapped[str | None]  # Telegram: the user ID that linked the chat
    label: Mapped[str | None]  # "@username" or the first name
    verified_at: Mapped[datetime | None]
    enabled: Mapped[bool] = mapped_column(server_default=true())  # "pause all alerts"
    unlinked_at: Mapped[datetime | None]
    delivery_error: Mapped[str | None]
    delivery_error_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at_column()


class Notification(Base):
    """The outbox: one row per message to send, and the record of what was sent."""

    __tablename__ = "notifications"
    __table_args__ = (
        check_in("status", NOTIFICATION_STATUSES),
        check_in("kind", NOTIFICATION_KINDS),
        check_in("pending_confirm", PENDING_CONFIRMS),
        Index(
            "uq_notifications_alert_incident_channel",
            "incident_id",
            "channel_id",
            unique=True,
            postgresql_where=text("kind = 'alert'"),
        ),
        Index(
            "uq_notifications_approval_channel",
            "approval_request_id",
            "channel_id",
            unique=True,
            postgresql_where=text("kind = 'approval'"),
        ),
        Index(
            "ix_notifications_due",
            "run_after",
            postgresql_where=text("status = 'pending' OR sync_pending"),
        ),
        Index("ix_notifications_workspace_created", "workspace_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    channel_id: Mapped[uuid.UUID] = mapped_column(fk("notification_channels.id"), index=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(fk("workspaces.id"))
    incident_id: Mapped[uuid.UUID | None] = mapped_column(fk("incidents.id", ondelete="CASCADE"))
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(
        fk("approval_requests.id", ondelete="CASCADE")
    )
    kind: Mapped[str]
    parent_id: Mapped[uuid.UUID | None] = mapped_column(fk("notifications.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(server_default="pending")
    attempts: Mapped[int] = mapped_column(server_default="0")
    run_after: Mapped[datetime] = mapped_column(server_default=func.now())
    sync_pending: Mapped[bool] = mapped_column(server_default=text("false"))
    content_hash: Mapped[str | None]
    sent_at: Mapped[datetime | None]
    edited_at: Mapped[datetime | None]
    external_message_id: Mapped[str | None]
    last_error: Mapped[str | None]
    pending_confirm: Mapped[str | None]
    pending_confirm_until: Mapped[datetime | None]
    body: Mapped[dict[str, Any] | None]  # replies, digests, test and system messages
    created_at: Mapped[datetime] = created_at_column()


class ChannelLinkCode(Base):
    __tablename__ = "channel_link_codes"
    __table_args__ = (check_in("type", CHANNEL_TYPES),)

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(fk("users.id", ondelete="CASCADE"), index=True)
    type: Mapped[str]
    code_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = created_at_column()
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


class AlertPreference(Base):
    """A user's alert settings for one workspace. No row means the defaults."""

    __tablename__ = "alert_preferences"
    __table_args__ = (
        CheckConstraint(
            "muted_types <@ ARRAY["
            + ", ".join(f"'{key}'" for key in PREFERENCE_KEYS)
            + "]::text[]",
            name="muted_types_known",
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(fk("users.id", ondelete="CASCADE"), primary_key=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        fk("workspaces.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(server_default=true())
    muted_types: Mapped[list[str]] = mapped_column(
        ARRAY(Text()), server_default=text("'{budget_soft}'::text[]")
    )
    updated_at: Mapped[datetime] = updated_at_column()


class ActionToken(Base):
    """One button on one rendering of one message. Only the token's hash is stored."""

    __tablename__ = "action_tokens"
    __table_args__ = (
        check_in("action", ACTION_KINDS),
        Index(
            "ix_action_tokens_open",
            "notification_id",
            postgresql_where=text("voided_at IS NULL AND used_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    notification_id: Mapped[uuid.UUID] = mapped_column(fk("notifications.id", ondelete="CASCADE"))
    action: Mapped[str]
    incident_id: Mapped[uuid.UUID | None] = mapped_column(fk("incidents.id", ondelete="CASCADE"))
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(
        fk("approval_requests.id", ondelete="CASCADE")
    )
    agent_id: Mapped[uuid.UUID | None] = mapped_column(fk("agents.id"))
    created_at: Mapped[datetime] = created_at_column()
    expires_at: Mapped[datetime]
    voided_at: Mapped[datetime | None]
    used_at: Mapped[datetime | None]
    used_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))


class ChannelStatus(Base):
    """What the channel's runner is doing. Written only by the runner in the worker."""

    __tablename__ = "channel_status"
    __table_args__ = (check_in("state", CHANNEL_STATES), check_in("type", CHANNEL_TYPES))

    type: Mapped[str] = mapped_column(primary_key=True)
    state: Mapped[str]
    bot_username: Mapped[str | None]
    detail: Mapped[str | None]
    holder: Mapped[str | None]
    last_poll_at: Mapped[datetime | None]
    updated_at: Mapped[datetime] = updated_at_column()


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        Index("ix_jobs_run_at_pending", "run_at", postgresql_where=text("failed_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    kind: Mapped[str]
    payload: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    # Recurring jobs use their kind as the dedupe key, so only one row per kind exists.
    dedupe_key: Mapped[str | None] = mapped_column(unique=True)
    run_at: Mapped[datetime] = mapped_column(server_default=func.now())
    attempts: Mapped[int] = mapped_column(server_default="0")
    locked_by: Mapped[str | None]
    locked_until: Mapped[datetime | None]
    last_error: Mapped[str | None]
    failed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at_column()
