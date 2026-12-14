from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD, MakeOrg
from haltwatch_server.api import auth as auth_api
from haltwatch_server.auth.ratelimit import LoginRateLimiter
from haltwatch_server.db.models import AuditLog
from helpers import sign_in

LOGIN = "/api/auth/login"


async def failed_login_rows(db: AsyncSession) -> int:
    count = await db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == "auth.login_failed")
    )
    return int(count or 0)


async def test_email_limit_sends_retry_after(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    for _ in range(5):
        await client.post(LOGIN, json={"email": org.owner_email, "password": "wrong password!!"})
    blocked = await client.post(
        LOGIN, json={"email": org.owner_email, "password": DEFAULT_PASSWORD}
    )
    assert blocked.status_code == 429
    assert 1 <= int(blocked.headers["retry-after"]) <= 60
    assert "try again in" in blocked.json()["error"]["message"]


async def test_one_ip_is_limited_across_many_emails(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    app.state.login_ip_limiter = LoginRateLimiter(max_failures=3, window_seconds=900)
    for i in range(3):
        response = await client.post(
            LOGIN, json={"email": f"nobody{i}@example.com", "password": "wrong password!!"}
        )
        assert response.status_code == 401
    blocked = await client.post(
        LOGIN, json={"email": "nobody99@example.com", "password": "wrong password!!"}
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 60


async def test_a_successful_login_does_not_clear_the_ip_limit(
    app: FastAPI, client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    app.state.login_ip_limiter = LoginRateLimiter(max_failures=2, window_seconds=900)
    org = await make_org()
    await client.post(LOGIN, json={"email": "x1@example.com", "password": "wrong password!!"})
    await sign_in(client, org.owner_email)
    await client.post(LOGIN, json={"email": "x2@example.com", "password": "wrong password!!"})
    blocked = await client.post(
        LOGIN, json={"email": org.owner_email, "password": DEFAULT_PASSWORD}
    )
    assert blocked.status_code == 429


async def test_login_failed_is_audited_once_per_minute_per_email_and_ip(
    client: httpx.AsyncClient, make_org: MakeOrg, db: AsyncSession
) -> None:
    org = await make_org()
    before = await failed_login_rows(db)
    for _ in range(3):
        response = await client.post(
            LOGIN, json={"email": org.owner_email, "password": "wrong password!!"}
        )
        assert response.status_code == 401
    assert await failed_login_rows(db) == before + 1


async def test_the_unaudited_failure_log_leaves_out_what_was_typed_as_the_email(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged: list[tuple[str, dict[str, Any]]] = []

    class RecordingLog:
        def info(self, event: str, **fields: Any) -> None:
            logged.append((event, fields))

    monkeypatch.setattr(auth_api, "log", RecordingLog())
    typed = "My-Secret-Passw0rd@example.com"  # a password typed into the email field
    for _ in range(2):
        response = await client.post(LOGIN, json={"email": typed, "password": "wrong password!!"})
        assert response.status_code == 401
    entries = [fields for event, fields in logged if event == "login_failed_not_audited"]
    assert len(entries) == 1
    assert "email" not in entries[0] and "ip" in entries[0]
    assert typed.lower() not in str(entries[0]).lower()


async def test_password_change_is_throttled(
    app: FastAPI, client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    app.state.password_limiter = LoginRateLimiter(max_failures=2, window_seconds=900)
    org = await make_org()
    await sign_in(client, org.owner_email)
    wrong = {"current_password": "not my password", "new_password": "a brand new password"}
    assert (await client.post("/api/auth/password", json=wrong)).status_code == 403
    assert (await client.post("/api/auth/password", json=wrong)).status_code == 403
    right = {"current_password": DEFAULT_PASSWORD, "new_password": "a brand new password"}
    blocked = await client.post("/api/auth/password", json=right)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0
