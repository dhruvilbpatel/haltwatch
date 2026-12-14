from ipaddress import ip_address

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.app import create_app
from haltwatch_server.api.deps import get_db, parse_trusted_proxies, resolve_client_ip
from haltwatch_server.config import Settings
from haltwatch_server.db.models import AuditLog

PROXIES = parse_trusted_proxies("10.0.0.0/8, 127.0.0.1/32")


def test_parse_trusted_proxies() -> None:
    assert parse_trusted_proxies("") == ()
    assert [str(n) for n in PROXIES] == ["10.0.0.0/8", "127.0.0.1/32"]
    assert [str(n) for n in parse_trusted_proxies("::1, 192.168.1.7")] == [
        "::1/128",
        "192.168.1.7/32",
    ]


def test_parse_trusted_proxies_rejects_garbage() -> None:
    with pytest.raises(ValueError, match="not-a-cidr"):
        parse_trusted_proxies("10.0.0.0/8, not-a-cidr")


def test_untrusted_peer_ignores_the_header() -> None:
    assert resolve_client_ip("203.0.113.5", ["198.51.100.1"], PROXIES) == ip_address("203.0.113.5")


def test_no_trusted_proxies_means_the_peer() -> None:
    assert resolve_client_ip("10.1.1.1", ["198.51.100.1"], ()) == ip_address("10.1.1.1")


def test_trusted_peer_uses_the_rightmost_untrusted_address() -> None:
    # The client may forge the left part; our proxies append on the right.
    header = ["6.6.6.6, 198.51.100.7, 10.0.0.2"]
    assert resolve_client_ip("10.0.0.1", header, PROXIES) == ip_address("198.51.100.7")


def test_multiple_headers_are_read_in_order() -> None:
    headers = ["6.6.6.6", "198.51.100.7, 10.0.0.2"]
    assert resolve_client_ip("10.0.0.1", headers, PROXIES) == ip_address("198.51.100.7")


def test_malformed_entries_are_skipped() -> None:
    header = ["198.51.100.7, garbage, , 10.0.0.2"]
    assert resolve_client_ip("10.0.0.1", header, PROXIES) == ip_address("198.51.100.7")


def test_all_trusted_or_empty_falls_back_to_the_peer() -> None:
    assert resolve_client_ip("10.0.0.1", ["10.0.0.9"], PROXIES) == ip_address("10.0.0.1")
    assert resolve_client_ip("10.0.0.1", [], PROXIES) == ip_address("10.0.0.1")


def test_unparseable_peer_is_none() -> None:
    assert resolve_client_ip("not-an-ip", ["198.51.100.7"], PROXIES) is None
    assert resolve_client_ip(None, ["198.51.100.7"], PROXIES) is None


async def _failed_login_ip(settings: Settings, db: AsyncSession, header: str) -> str:
    app = create_app(settings)

    async def override_db():  # type: ignore[no-untyped-def]
        yield db

    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app)  # the peer is 127.0.0.1
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post(
            "/api/auth/login",
            json={"email": f"ghost-{header}@example.com", "password": "wrong password!!"},
            headers={"X-Forwarded-For": header},
        )
    ip = await db.scalar(
        select(AuditLog.ip)
        .where(AuditLog.action == "auth.login_failed")
        .order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
        .limit(1)
    )
    return str(ip)


async def test_login_audit_uses_the_forwarded_address_only_behind_a_trusted_proxy(
    settings: Settings, db: AsyncSession
) -> None:
    trusted = settings.model_copy(update={"trusted_proxies": "127.0.0.1/32"})
    assert await _failed_login_ip(trusted, db, "198.51.100.7") == "198.51.100.7"
    assert await _failed_login_ip(settings, db, "198.51.100.8") == "127.0.0.1"


def test_create_app_rejects_a_bad_proxy_setting(settings: Settings) -> None:
    with pytest.raises(ValueError, match="bogus"):
        create_app(settings.model_copy(update={"trusted_proxies": "bogus"}))
