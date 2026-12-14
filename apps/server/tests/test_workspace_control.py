import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.db.models import AuditLog
from helpers import make_budget, sign_in


def ws_url(ws: object, suffix: str = "") -> str:
    return f"/api/workspaces/{ws}{suffix}"


async def test_fx_shows_the_bundled_rate_then_an_override(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    fx = (await client.get(ws_url(org.workspace_id, "/fx"))).json()
    assert (fx["currency"], fx["source"], fx["rate_per_usd"]) == ("INR", "bundled", "88.71200000")
    assert fx["stale"] is True  # the snapshot is older than 7 days
    assert (fx["lease_cap"], fx["default_lease_cap"], fx["has_budgets"]) == (None, "10", False)
    patched = await client.patch(ws_url(org.workspace_id), json={"fx_override_per_usd": "84.5"})
    assert patched.status_code == 200 and patched.json()["fx_override_per_usd"] == "84.50000000"
    fx = (await client.get(ws_url(org.workspace_id, "/fx"))).json()
    assert (fx["source"], fx["rate_per_usd"], fx["stale"]) == ("override", "84.50000000", False)
    cleared = await client.patch(ws_url(org.workspace_id), json={"fx_override_per_usd": None})
    assert cleared.json()["fx_override_per_usd"] is None


async def test_fx_override_must_be_positive(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    for bad in ("0", "-1"):
        response = await client.patch(ws_url(org.workspace_id), json={"fx_override_per_usd": bad})
        assert response.status_code == 422
        assert "fx_override_per_usd" in response.text


async def test_lease_cap_set_validate_and_clear(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    for bad in ("0", "-5"):
        response = await client.patch(ws_url(org.workspace_id), json={"lease_cap": bad})
        assert response.status_code == 422
        assert "lease_cap" in response.text
    set_cap = await client.patch(ws_url(org.workspace_id), json={"lease_cap": "25"})
    assert set_cap.json()["lease_cap"] == "25.00"
    assert (await client.patch(ws_url(org.workspace_id), json={"lease_cap": None})).json()[
        "lease_cap"
    ] is None
    changes = [
        a.details["changed"]
        for a in await db.scalars(
            select(AuditLog).where(AuditLog.action == "workspace.updated").order_by(AuditLog.id)
        )
    ]
    assert changes == [{"lease_cap": "25.00"}, {"lease_cap": None}]


async def test_currency_is_locked_while_budgets_exist(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    eur = await client.patch(ws_url(org.workspace_id), json={"currency": "EUR"})
    assert eur.status_code == 200
    inr = await client.patch(ws_url(org.workspace_id), json={"currency": "INR"})
    assert inr.status_code == 200
    await make_budget(db, org.workspace_id)
    response = await client.patch(ws_url(org.workspace_id), json={"currency": "EUR"})
    assert response.status_code == 409 and "budgets" in response.json()["error"]["message"]
    assert (await client.get(ws_url(org.workspace_id, "/fx"))).json()["has_budgets"] is True


async def test_changing_currency_clears_the_override_and_the_lease_cap(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    setup = await client.patch(
        ws_url(org.workspace_id), json={"fx_override_per_usd": "83", "lease_cap": "10"}
    )
    assert setup.status_code == 200
    eur = await client.patch(ws_url(org.workspace_id), json={"currency": "EUR"})
    assert eur.status_code == 200
    assert (eur.json()["fx_override_per_usd"], eur.json()["lease_cap"]) == (None, None)
    fx = (await client.get(ws_url(org.workspace_id, "/fx"))).json()
    assert (fx["currency"], fx["lease_cap"]) == ("EUR", None)
    assert fx["source"] != "override"
    [audit] = list(
        await db.scalars(
            select(AuditLog)
            .where(AuditLog.action == "workspace.updated")
            .order_by(AuditLog.id.desc())
            .limit(1)
        )
    )
    assert audit.details["changed"] == {
        "currency": "EUR",
        "fx_override_per_usd": None,
        "lease_cap": None,
    }
    # Values sent with the new currency are kept.
    both = await client.patch(ws_url(org.workspace_id), json={"currency": "USD", "lease_cap": "5"})
    assert (both.json()["currency"], both.json()["lease_cap"]) == ("USD", "5.00")


async def test_clearing_the_override_needs_a_market_rate_when_budgets_exist(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    setup = await client.patch(
        ws_url(org.workspace_id), json={"currency": "ZZZ", "fx_override_per_usd": "2"}
    )
    assert setup.status_code == 200
    fx = (await client.get(ws_url(org.workspace_id, "/fx"))).json()
    assert (fx["source"], fx["default_lease_cap"] is not None) == ("override", True)
    await make_budget(db, org.workspace_id)
    response = await client.patch(ws_url(org.workspace_id), json={"fx_override_per_usd": None})
    assert response.status_code == 409 and "ZZZ" in response.json()["error"]["message"]


async def test_fx_without_any_rate_is_null(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    await client.patch(ws_url(org.workspace_id), json={"currency": "ZZZ"})
    fx = (await client.get(ws_url(org.workspace_id, "/fx"))).json()
    assert (fx["rate_per_usd"], fx["source"], fx["default_lease_cap"], fx["stale"]) == (
        None,
        None,
        None,
        False,
    )


async def test_viewers_cannot_change_control_settings(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    assert (await client.get(ws_url(org.workspace_id, "/fx"))).status_code == 200
    assert (
        await client.patch(ws_url(org.workspace_id), json={"lease_cap": "5"})
    ).status_code == 403
