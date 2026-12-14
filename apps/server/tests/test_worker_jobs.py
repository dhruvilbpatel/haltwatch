import json
import os
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ActionToken, ModelPrice, Notification, UserSession
from haltwatch_server.worker.jobs.channels import cleanup_channels
from haltwatch_server.worker.jobs.prices import Fetch, http_fetcher, refresh_prices
from haltwatch_server.worker.jobs.runs import close_abandoned_runs
from haltwatch_server.worker.jobs.sessions import purge_expired_sessions
from haltwatch_server.worker.main import build_registry
from haltwatch_server.worker.queue import LOCK_SECONDS
from helpers import make_agent, make_channel, make_run


def litellm(models: dict[str, tuple[float, float]]) -> bytes:
    return json.dumps(
        {
            name: {
                "litellm_provider": "openai",
                "mode": "chat",
                "input_cost_per_token": inp,
                "output_cost_per_token": out,
            }
            for name, (inp, out) in models.items()
        }
    ).encode()


def returning(data: bytes) -> Fetch:
    async def fetch() -> bytes:
        return data

    return fetch


async def global_rows(db: AsyncSession, model: str) -> list[ModelPrice]:
    stmt = select(ModelPrice).where(ModelPrice.model == model, ModelPrice.workspace_id.is_(None))
    return list(await db.scalars(stmt.order_by(ModelPrice.valid_from)))


async def test_refresh_adds_new_and_changed_prices_only(db: AsyncSession) -> None:
    first = litellm({"m-a": (1e-06, 2e-06), "m-b": (3e-06, 4e-06)})
    assert await refresh_prices(db, returning(first), now=utcnow() - timedelta(days=1)) == 2
    assert await refresh_prices(db, returning(first), now=utcnow()) == 0
    changed = litellm({"m-a": (5e-06, 2e-06), "m-b": (3e-06, 4e-06)})
    assert await refresh_prices(db, returning(changed), now=utcnow()) == 1
    rows = await global_rows(db, "m-a")
    assert [r.input_per_mtok_usd for r in rows] == [Decimal("1"), Decimal("5")]
    assert all(r.source == "litellm" for r in rows)


async def test_refresh_skips_a_list_that_lost_too_many_models(db: AsyncSession) -> None:
    ten = litellm({f"m-{n}": (1e-06, 1e-06) for n in range(10)})
    await refresh_prices(db, returning(ten), now=utcnow() - timedelta(days=1))
    seven = litellm({f"m-{n}": (9e-06, 9e-06) for n in range(7)})
    assert await refresh_prices(db, returning(seven), now=utcnow()) == 0
    assert len(await global_rows(db, "m-0")) == 1


async def test_retired_models_do_not_freeze_refreshes(db: AsyncSession) -> None:
    # Models retire gradually: each list is within 20% of the previous one, but the stored
    # rows (which keep every retired model) would soon look far larger than any fetch.
    state: dict[str, Any] = {}
    for step, size in enumerate((100, 85, 70, 57)):
        data = litellm({f"m-{n}": (1e-06 * (step + 1), 1e-06) for n in range(size)})
        now = utcnow() - timedelta(days=10 - step)
        assert await refresh_prices(db, returning(data), now=now, state=state) == size
        assert state["fetched_models"] == size
    # The same list again is applied (nothing changed) rather than skipped.
    again = litellm({f"m-{n}": (4e-06, 1e-06) for n in range(57)})
    assert await refresh_prices(db, returning(again), now=utcnow(), state=state) == 0
    assert state["fetched_models"] == 57


@pytest.mark.parametrize("problem", ["network", "garbage"])
async def test_refresh_failures_only_log(db: AsyncSession, problem: str) -> None:
    async def fetch() -> bytes:
        if problem == "network":
            raise httpx.ConnectError("no route to host")
        return b"<html>not json</html>"

    assert await refresh_prices(db, fetch, now=utcnow()) == 0


async def test_http_fetcher() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ok.json":
            return httpx.Response(200, content=b'{"x": 1}')
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    assert await http_fetcher("https://prices.test/ok.json", transport)() == b'{"x": 1}'
    with pytest.raises(httpx.HTTPStatusError):
        await http_fetcher("https://prices.test/broken.json", transport)()


async def test_close_abandoned_runs(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id)
    two_hours_ago = utcnow() - timedelta(hours=2)
    stale = await make_run(db, agent, status="running", started_at=two_hours_ago)
    fresh = await make_run(
        db, agent, status="running", last_activity_at=utcnow() - timedelta(minutes=30)
    )
    done = await make_run(db, agent, status="succeeded", started_at=two_hours_ago)
    await close_abandoned_runs(db, None)  # type: ignore[arg-type]
    for run in (stale, fresh, done):
        await db.refresh(run)
    assert stale.status == "abandoned" and stale.ended_at == two_hours_ago
    assert fresh.status == "running"
    assert done.status == "succeeded"


async def test_purge_expired_sessions(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()

    def session(expires_in: timedelta) -> UserSession:
        return UserSession(
            user_id=org.owner_id, token_hash=os.urandom(32), expires_at=utcnow() + expires_in
        )

    long_gone, just_expired, active = (
        session(timedelta(days=-2)),
        session(timedelta(hours=-1)),
        session(timedelta(days=1)),
    )
    db.add_all([long_gone, just_expired, active])
    await db.flush()
    await purge_expired_sessions(db, None)  # type: ignore[arg-type]
    remaining = set(
        await db.scalars(select(UserSession.id).where(UserSession.user_id == org.owner_id))
    )
    assert remaining == {just_expired.id, active.id}


async def test_cleanup_channels_drops_long_expired_tokens(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    note = Notification(channel_id=channel.id, kind="test", body={"title": "t", "lines": []})
    db.add(note)
    await db.flush()

    def token(expired_ago: timedelta) -> ActionToken:
        return ActionToken(
            token_hash=os.urandom(32),
            notification_id=note.id,
            action="acknowledge",
            expires_at=utcnow() - expired_ago,
        )

    old, recent = token(timedelta(days=31)), token(timedelta(days=1))
    db.add_all([old, recent])
    await db.flush()
    await cleanup_channels(db, None)  # type: ignore[arg-type]
    remaining = set(
        await db.scalars(select(ActionToken.id).where(ActionToken.notification_id == note.id))
    )
    assert remaining == {recent.id}


def test_registry_has_every_job_with_a_safe_timeout() -> None:
    registry = build_registry()
    kinds = {spec.kind for spec in registry.recurring()}
    assert kinds == {
        "partitions.maintain",
        "prices.refresh",
        "runs.close_abandoned",
        "sessions.purge",
        "fx.refresh",
        "leases.expire",
        "budgets.period_reset",
        "health.sweep",
        "channels.cleanup",
        "approvals.expire",
        "approvals.wipe_previews",
    }
    assert all(spec.timeout < LOCK_SECONDS for spec in registry.recurring())
