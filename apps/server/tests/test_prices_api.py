import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, ModelPrice, Span
from haltwatch_server.onboarding import CreatedOrg
from helpers import sign_in
from otlp_helpers import NOW_NS, body, export, model_span, new_span_id, new_trace_id

JSON = {"Content-Type": "application/json"}


@pytest.fixture
async def org(make_org: MakeOrg, client: httpx.AsyncClient) -> CreatedOrg:
    created = await make_org()
    await sign_in(client, created.owner_email)
    return created


def url(org: CreatedOrg, path: str = "") -> str:
    return f"/api/workspaces/{org.workspace_id}/model-prices{path}"


def add_price(
    db: AsyncSession,
    model: str,
    inp: str,
    *,
    days_ago: float = 1,
    workspace_id: uuid.UUID | None = None,
    provider: str = "openai",
) -> ModelPrice:
    price = ModelPrice(
        provider=provider,
        model=model,
        input_per_mtok_usd=Decimal(inp),
        output_per_mtok_usd=Decimal("10"),
        source="manual" if workspace_id else "litellm",
        workspace_id=workspace_id,
        valid_from=utcnow() - timedelta(days=days_ago),
    )
    db.add(price)
    return price


async def test_list_shows_effective_prices(
    client: httpx.AsyncClient, org: CreatedOrg, make_org: MakeOrg, db: AsyncSession
) -> None:
    other = await make_org()
    add_price(db, "zz-model", "5", days_ago=10)
    add_price(db, "zz-model", "2.5", days_ago=1)
    add_price(db, "zz-model", "1", days_ago=-1)  # not valid yet
    add_price(db, "zz-model", "0.5", workspace_id=org.workspace_id)
    add_price(db, "zz-model", "0.1", workspace_id=other.workspace_id)
    await db.flush()
    items = (await client.get(url(org), params={"model": "zz-"})).json()["items"]
    seen = {(i["scope"], Decimal(i["input_per_mtok_usd"])) for i in items}
    assert seen == {("global", Decimal("2.5")), ("workspace", Decimal("0.5"))}


async def test_list_filters_by_normalized_model_and_pages(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    for name in ("pp-a", "pp-b", "pp-c", "other-x"):
        add_price(db, name, "1")
    await db.flush()
    first = (await client.get(url(org), params={"model": "OpenAI/PP-", "limit": 2})).json()
    assert [i["model"] for i in first["items"]] == ["pp-a", "pp-b"]
    second = (
        await client.get(
            url(org), params={"model": "pp-", "limit": 2, "cursor": first["next_cursor"]}
        )
    ).json()
    assert [i["model"] for i in second["items"]] == ["pp-c"]
    assert second["next_cursor"] is None


async def test_owner_sets_an_override_that_prices_new_spans(
    client: httpx.AsyncClient, org: CreatedOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    add_price(db, "gpt-4o", "2.5")
    await db.flush()
    response = await client.put(
        url(org, "/overrides"),
        json={
            "provider": " OpenAI ",
            "model": "openai/GPT-4o",
            "input_per_mtok_usd": "1",
            "output_per_mtok_usd": "2",
        },
    )
    assert response.status_code == 200, response.text
    created = response.json()
    assert (created["provider"], created["model"], created["scope"]) == (
        "openai",
        "gpt-4o",
        "workspace",
    )
    audit = (
        await db.scalars(select(AuditLog).where(AuditLog.action == "price.override_set"))
    ).one()
    assert audit.workspace_id == org.workspace_id

    key = await make_api_key(org)
    trace = new_trace_id()
    payload = export(model_span(trace, parent=new_span_id(), start_ns=NOW_NS() + 2 * 10**9))
    sent = await client.post(
        "/v1/traces",
        content=body(payload),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    assert sent.status_code == 200
    stored = (await db.scalars(select(Span).where(Span.trace_id == trace))).one()
    # 1000 input * 1 + 100 output * 2, per million
    assert stored.cost_usd == Decimal("0.00120000")


async def test_a_cache_write_override_is_saved_and_listed(
    client: httpx.AsyncClient, org: CreatedOrg
) -> None:
    response = await client.put(
        url(org, "/overrides"),
        json={
            "provider": "anthropic",
            "model": "cw-model",
            "input_per_mtok_usd": "1",
            "output_per_mtok_usd": "5",
            "cache_write_input_per_mtok_usd": "1.25",
        },
    )
    assert response.status_code == 200, response.text
    assert Decimal(response.json()["cache_write_input_per_mtok_usd"]) == Decimal("1.25")
    items = (await client.get(url(org), params={"model": "cw-model"})).json()["items"]
    assert [Decimal(i["cache_write_input_per_mtok_usd"]) for i in items] == [Decimal("1.25")]


async def test_viewers_cannot_change_prices(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    created = await make_org()
    override = add_price(db, "gpt-4o", "1", workspace_id=created.workspace_id)
    viewer = await make_user(created, workspace_role="viewer")
    await db.flush()
    await sign_in(client, viewer.email)
    body_ = {
        "provider": "openai",
        "model": "gpt-4o",
        "input_per_mtok_usd": "1",
        "output_per_mtok_usd": "1",
    }
    assert (await client.put(url(created, "/overrides"), json=body_)).status_code == 403
    deleted = await client.delete(url(created, f"/overrides/{override.id}"), headers=JSON)
    assert deleted.status_code == 403


@pytest.mark.parametrize(
    "bad",
    [
        {"input_per_mtok_usd": "-1"},
        {"input_per_mtok_usd": "1.123456789"},
        {"output_per_mtok_usd": "2000000"},
        {"output_per_mtok_usd": "1e20"},
        {"input_per_mtok_usd": "NaN"},
        {"input_per_mtok_usd": "Infinity"},
        {"cached_input_per_mtok_usd": "-0.5"},
        {"cache_write_input_per_mtok_usd": "-0.5"},
        {"provider": ""},
        {"unexpected": 1},
    ],
)
async def test_override_validation(
    client: httpx.AsyncClient, org: CreatedOrg, bad: dict[str, object]
) -> None:
    valid = {
        "provider": "openai",
        "model": "m",
        "input_per_mtok_usd": "1",
        "output_per_mtok_usd": "1",
    }
    response = await client.put(url(org, "/overrides"), json=valid | bad)
    assert response.status_code == 422


async def test_delete_removes_the_override_history(
    client: httpx.AsyncClient, org: CreatedOrg, make_org: MakeOrg, db: AsyncSession
) -> None:
    add_price(db, "dd-model", "2.5")
    add_price(db, "dd-model", "1", days_ago=5, workspace_id=org.workspace_id)
    newer = add_price(db, "dd-model", "0.5", days_ago=1, workspace_id=org.workspace_id)
    await db.flush()
    response = await client.delete(url(org, f"/overrides/{newer.id}"), headers=JSON)
    assert response.status_code == 204
    remaining = await db.scalars(
        select(ModelPrice.id).where(
            ModelPrice.model == "dd-model", ModelPrice.workspace_id == org.workspace_id
        )
    )
    assert list(remaining) == []
    items = (await client.get(url(org), params={"model": "dd-model"})).json()["items"]
    assert [(i["scope"], Decimal(i["input_per_mtok_usd"])) for i in items] == [
        ("global", Decimal("2.5"))
    ]
    audit = (
        await db.scalars(select(AuditLog).where(AuditLog.action == "price.override_deleted"))
    ).one()
    assert audit.details["model"] == "dd-model"

    other = await make_org()
    theirs = add_price(db, "dd-model", "0.1", workspace_id=other.workspace_id)
    await db.flush()
    assert (
        await client.delete(url(org, f"/overrides/{theirs.id}"), headers=JSON)
    ).status_code == 404
    global_row = add_price(db, "gg-model", "1")
    await db.flush()
    assert (
        await client.delete(url(org, f"/overrides/{global_row.id}"), headers=JSON)
    ).status_code == 404


def fetch_of(models: dict[str, tuple[float, float]]) -> Callable[[], Awaitable[bytes]]:
    data = json.dumps(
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

    async def fetch() -> bytes:
        return data

    return fetch


async def test_status_has_no_time_before_the_first_refresh(
    client: httpx.AsyncClient, org: CreatedOrg
) -> None:
    response = await client.get(url(org, "/status"))
    assert response.status_code == 200
    assert response.json() == {"last_refreshed_at": None, "refresh_every_hours": 6}


async def test_an_owner_can_refresh_prices_now(
    client: httpx.AsyncClient, org: CreatedOrg, app: FastAPI, db: AsyncSession
) -> None:
    app.state.prices_fetch = fetch_of({"zz-live": (1e-6, 2e-6)})
    first = await client.post(url(org, "/refresh"), headers=JSON)
    assert first.status_code == 200
    assert first.json()["changed"] == 1
    rows = list(await db.scalars(select(ModelPrice).where(ModelPrice.model == "zz-live")))
    assert [(r.source, r.workspace_id) for r in rows] == [("litellm", None)]

    again = await client.post(url(org, "/refresh"), headers=JSON)
    assert again.json()["changed"] == 0
    audit = list(await db.scalars(select(AuditLog).where(AuditLog.action == "price.refreshed")))
    assert len(audit) == 2


async def test_a_failed_fetch_is_an_error_and_changes_nothing(
    client: httpx.AsyncClient, org: CreatedOrg, app: FastAPI, db: AsyncSession
) -> None:
    async def broken() -> bytes:
        raise httpx.ConnectError("offline")

    app.state.prices_fetch = broken
    response = await client.post(url(org, "/refresh"), headers=JSON)
    assert response.status_code == 503
    assert "Could not fetch" in response.json()["error"]["message"]
    assert (await client.get(url(org, "/status"))).json()["last_refreshed_at"] is None


async def test_viewers_cannot_refresh_prices(
    client: httpx.AsyncClient, make_user: MakeUser, org: CreatedOrg, app: FastAPI
) -> None:
    app.state.prices_fetch = fetch_of({"zz-live": (1e-6, 2e-6)})
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    response = await client.post(url(org, "/refresh"), headers=JSON)
    assert response.status_code == 403


async def test_search_matches_anywhere_in_the_model_name_or_provider(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    add_price(db, "accounts/fireworks/models/zq-luna-7b", "1", provider="fireworks_ai")
    add_price(db, "zq-other", "1", provider="openai")
    await db.flush()

    async def found(text: str) -> list[str]:
        items = (await client.get(url(org), params={"model": text})).json()["items"]
        return [i["model"] for i in items]

    assert await found("luna") == ["accounts/fireworks/models/zq-luna-7b"]
    assert await found("LUNA-7") == ["accounts/fireworks/models/zq-luna-7b"]
    assert await found("fireworks_ai") == ["accounts/fireworks/models/zq-luna-7b"]
    assert await found("zq-") == ["accounts/fireworks/models/zq-luna-7b", "zq-other"]
    assert await found("fireworks 7b luna") == ["accounts/fireworks/models/zq-luna-7b"]
    assert await found("luna openai") == []  # every word must match
    assert await found("100%") == []  # % is searched for literally, not as a wildcard
