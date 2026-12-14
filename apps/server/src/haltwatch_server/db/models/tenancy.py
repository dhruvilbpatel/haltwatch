"""Organizations, people, sign-in sessions, workspaces and API keys."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    ARRAY,
    CHAR,
    CheckConstraint,
    LargeBinary,
    Numeric,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column

from haltwatch_server.db.models.base import (
    Base,
    IPAddress,
    check_in,
    created_at_column,
    fk,
    updated_at_column,
    uuid_pk,
)

USER_ROLES = ("owner", "member")
WORKSPACE_KINDS = ("internal", "client")
MEMBER_ROLES = ("owner", "viewer")


class Organization(Base):
    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        check_in("role", USER_ROLES),
        CheckConstraint("email = lower(email)", name="email_lowercase"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    organization_id: Mapped[uuid.UUID] = mapped_column(fk("organizations.id"), index=True)
    email: Mapped[str] = mapped_column(unique=True)
    password_hash: Mapped[str]
    role: Mapped[str]
    password_changed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    disabled_at: Mapped[datetime | None]
    must_change_password: Mapped[bool] = mapped_column(server_default=false())
    last_login_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class UserSession(Base):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(fk("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = created_at_column()
    expires_at: Mapped[datetime]
    last_seen_at: Mapped[datetime] = mapped_column(server_default=func.now())
    ip: Mapped[IPAddress | None] = mapped_column(INET)
    user_agent: Mapped[str | None]


class Workspace(Base):
    __tablename__ = "workspaces"
    __table_args__ = (
        UniqueConstraint("organization_id", "name"),
        check_in("kind", WORKSPACE_KINDS),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        CheckConstraint("fx_override_per_usd > 0", name="fx_override_positive"),
        CheckConstraint("lease_cap > 0", name="lease_cap_positive"),
        CheckConstraint("dead_after_s BETWEEN 30 AND 86400", name="dead_after_s_range"),
        CheckConstraint("stuck_after_min BETWEEN 1 AND 1440", name="stuck_after_min_range"),
        CheckConstraint("loop_threshold BETWEEN 2 AND 100", name="loop_threshold_range"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    organization_id: Mapped[uuid.UUID] = mapped_column(fk("organizations.id"))
    name: Mapped[str]
    kind: Mapped[str] = mapped_column(server_default="internal")
    currency: Mapped[str] = mapped_column(CHAR(3), server_default="INR")
    time_zone: Mapped[str] = mapped_column(server_default="Asia/Kolkata")
    settings: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    # Units of the workspace currency per 1 USD, set by an owner; overrides fetched rates.
    fx_override_per_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    # Largest lease, in the workspace currency; NULL means the default (₹10 equivalent).
    lease_cap: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # Health defaults for the workspace's agents.
    dead_after_s: Mapped[int] = mapped_column(server_default="120")
    stuck_after_min: Mapped[int] = mapped_column(server_default="10")
    loop_threshold: Mapped[int] = mapped_column(server_default="5")
    archived_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class WorkspaceMember(Base):
    __tablename__ = "workspace_members"
    __table_args__ = (check_in("role", MEMBER_ROLES),)

    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(fk("users.id"), primary_key=True, index=True)
    role: Mapped[str]
    created_at: Mapped[datetime] = created_at_column()


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = uuid_pk()
    workspace_id: Mapped[uuid.UUID] = mapped_column(fk("workspaces.id"), index=True)
    name: Mapped[str]
    prefix: Mapped[str] = mapped_column(CHAR(8), unique=True)
    key_hash: Mapped[bytes] = mapped_column(LargeBinary)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{agent}'::text[]"))
    created_by: Mapped[uuid.UUID] = mapped_column(fk("users.id"))
    created_at: Mapped[datetime] = created_at_column()
    last_used_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(fk("users.id"))
