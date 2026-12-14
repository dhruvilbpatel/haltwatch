"""Declarative base, naming convention and column helpers shared by every model."""

from collections.abc import Sequence
from datetime import datetime
from ipaddress import IPv4Address, IPv6Address
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, MetaData, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, MappedColumn, mapped_column

IPAddress = IPv4Address | IPv6Address

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)
    type_annotation_map = {
        str: Text(),
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB(),
    }
    # Fetch server-generated values (ids, defaults, updated_at) with RETURNING,
    # so async code never triggers a lazy load to read them.
    __mapper_args__ = {"eager_defaults": True}


def uuid_pk() -> MappedColumn[Any]:
    return mapped_column(primary_key=True, server_default=text("uuidv7()"))


def created_at_column() -> MappedColumn[Any]:
    return mapped_column(server_default=func.now())


def updated_at_column() -> MappedColumn[Any]:
    return mapped_column(server_default=func.now(), onupdate=func.now())


def fk(target: str, *, ondelete: str = "RESTRICT") -> ForeignKey:
    return ForeignKey(target, ondelete=ondelete)


def check_in(column: str, values: Sequence[str]) -> CheckConstraint:
    """CHECK constraint limiting a text column to fixed values (we don't use enum types)."""
    allowed = ", ".join(f"'{value}'" for value in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=column)
