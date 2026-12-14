"""FastAPI dependencies shared by every router."""

import ipaddress
from collections.abc import AsyncIterator, Sequence
from ipaddress import IPv4Network, IPv6Network
from typing import Annotated, cast

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from haltwatch_server.config import Settings
from haltwatch_server.db.models.base import IPAddress

IPNetwork = IPv4Network | IPv6Network


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    sessionmaker = cast(async_sessionmaker[AsyncSession], request.app.state.sessionmaker)
    async with sessionmaker() as session:
        yield session


def get_app_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def parse_trusted_proxies(text: str) -> tuple[IPNetwork, ...]:
    """Comma-separated addresses or CIDRs. Raises ValueError naming the bad entry."""
    networks: list[IPNetwork] = []
    for entry in (part.strip() for part in text.split(",")):
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError as exc:
            raise ValueError(f"Invalid trusted proxy {entry!r}: {exc}") from exc
    return tuple(networks)


def _parse_ip(value: str | None) -> IPAddress | None:
    if not value:
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _is_trusted(address: IPAddress, trusted: Sequence[IPNetwork]) -> bool:
    return any(address.version == net.version and address in net for net in trusted)


def resolve_client_ip(
    peer: str | None, forwarded_for: list[str], trusted: Sequence[IPNetwork]
) -> IPAddress | None:
    """The peer, or, when the peer is a trusted proxy, the rightmost X-Forwarded-For
    address that isn't itself a trusted proxy. Malformed entries are skipped."""
    peer_ip = _parse_ip(peer)
    if peer_ip is None or not trusted or not _is_trusted(peer_ip, trusted):
        return peer_ip
    entries = [part for header in forwarded_for for part in header.split(",")]
    for entry in reversed(entries):
        address = _parse_ip(entry)
        if address is not None and not _is_trusted(address, trusted):
            return address
    return peer_ip


def client_ip(request: Request) -> IPAddress | None:
    trusted = cast(tuple[IPNetwork, ...], getattr(request.app.state, "trusted_proxies", ()))
    peer = request.client.host if request.client is not None else None
    return resolve_client_ip(peer, request.headers.getlist("x-forwarded-for"), trusted)


DbSession = Annotated[AsyncSession, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
