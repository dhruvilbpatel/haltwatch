"""Reference data (model prices, currency rates) and the append-only audit log."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import CHAR, Index, Numeric, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column

from haltwatch_server.db.models.base import (
    Base,
    IPAddress,
    check_in,
    created_at_column,
    fk,
    uuid_pk,
)

PRICE_SOURCES = ("litellm", "manual")
FX_SOURCES = ("ecb", "bundled")
ACTOR_TYPES = ("user", "agent", "system", "api_key")


class ModelPrice(Base):
    __tablename__ = "model_prices"
    __table_args__ = (
        UniqueConstraint(
            "provider", "model", "workspace_id", "valid_from", postgresql_nulls_not_distinct=True
        ),
        Index("ix_model_prices_model_lookup", "model", "workspace_id", "valid_from"),
        check_in("source", PRICE_SOURCES),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    provider: Mapped[str]
    model: Mapped[str]
    input_per_mtok_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    output_per_mtok_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    cached_input_per_mtok_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    cache_write_input_per_mtok_usd: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    source: Mapped[str]
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(fk("workspaces.id"))
    valid_from: Mapped[datetime]
    created_at: Mapped[datetime] = created_at_column()


class FxRate(Base):
    """Exchange rates. `rate_to_usd` holds units of `currency` per 1 USD, as ECB quotes them
    with base USD (INR ≈ 83.2); this is lossless for high-unit currencies."""

    __tablename__ = "fx_rates"
    __table_args__ = (check_in("source", FX_SOURCES),)

    currency: Mapped[str] = mapped_column(CHAR(3), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(primary_key=True)
    rate_to_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    source: Mapped[str] = mapped_column(server_default="ecb")


class AuditLog(Base):
    """Append-only: a database trigger (in the migration) rejects UPDATE."""

    __tablename__ = "audit_log"
    __table_args__ = (
        check_in("actor_type", ACTOR_TYPES),
        Index("ix_audit_log_org_occurred", "organization_id", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    organization_id: Mapped[uuid.UUID | None] = mapped_column(fk("organizations.id"))
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(fk("workspaces.id"))
    actor_type: Mapped[str]
    actor_id: Mapped[uuid.UUID | None]
    action: Mapped[str]
    target_type: Mapped[str | None]
    target_id: Mapped[str | None]
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now())
    ip: Mapped[IPAddress | None] = mapped_column(INET)
    details: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
