import base64
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.api import telemetry
from haltwatch_server.api.pagination import encode_cursor
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Workspace
from haltwatch_server.onboarding import CreatedOrg
from helpers import make_agent, make_run, make_span, sign_in


@pytest.fixture
async def org(make_org: MakeOrg, client: httpx.AsyncClient) -> CreatedOrg:
    created = await make_org()
    await sign_in(client, created.owner_email)
    return created


def url(org: CreatedOrg, path: str) -> str:
    return f"/api/workspaces/{org.workspace_id}{path}"


async def test_agents_newest_first_with_a_cursor(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    a1 = await make_agent(db, org.workspace_id, "one")
    a2 = await make_agent(db, org.workspace_id, "two")
    a3 = await make_agent(db, org.workspace_id, "three")
    first = (await client.get(url(org, "/agents"), params={"limit": 2})).json()
    assert [a["id"] for a in first["items"]] == [str(a3.id), str(a2.id)]
    assert first["next_cursor"]
    second = (
        await client.get(url(org, "/agents"), params={"limit": 2, "cursor": first["next_cursor"]})
    ).json()
    assert [a["id"] for a in second["items"]] == [str(a1.id)]
    assert second["next_cursor"] is None


async def test_agent_cost_today_uses_the_workspace_day(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    agent = await make_agent(db, org.workspace_id, "bot")
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    # Five minutes ago, unless that was yesterday in the workspace's day (just after midnight).
    day_start = telemetry._day_start(workspace.time_zone, utcnow()) + timedelta(seconds=1)
    started = max(utcnow() - timedelta(minutes=5), day_start)
    await make_run(db, agent, started_at=started, cost="1.5")
    await make_run(db, agent, started_at=utcnow() - timedelta(days=3), cost="9")
    [item] = (await client.get(url(org, "/agents"))).json()["items"]
    assert Decimal(item["today_cost_usd"]) == Decimal("1.5")
    assert item["today_runs"] == 1
    assert item["connection"] == "otel"
    detail = (await client.get(url(org, f"/agents/{agent.id}"))).json()
    assert detail["name"] == "bot" and detail["today_runs"] == 1


async def test_other_workspaces_are_404(
    client: httpx.AsyncClient, org: CreatedOrg, make_org: MakeOrg, db: AsyncSession
) -> None:
    other = await make_org()
    their_agent = await make_agent(db, other.workspace_id)
    their_run = await make_run(db, their_agent)
    assert (await client.get(url(org, f"/agents/{their_agent.id}"))).status_code == 404
    assert (await client.get(url(org, f"/runs/{their_run.id}"))).status_code == 404
    assert (await client.get(url(other, "/agents"))).status_code == 404


async def test_viewers_can_read(
    client: httpx.AsyncClient, make_org: MakeOrg, make_user: MakeUser, db: AsyncSession
) -> None:
    created = await make_org()
    viewer = await make_user(created, workspace_role="viewer")
    await make_agent(db, created.workspace_id)
    await sign_in(client, viewer.email)
    assert (await client.get(url(created, "/agents"))).status_code == 200


async def test_reads_need_a_session(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    created = await make_org()
    assert (await client.get(url(created, "/agents"))).status_code == 401


async def test_runs_filters_and_pagination(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    a = await make_agent(db, org.workspace_id)
    b = await make_agent(db, org.workspace_id)
    now = utcnow()
    r1 = await make_run(db, a, started_at=now - timedelta(hours=3))
    r2 = await make_run(db, a, started_at=now - timedelta(hours=2), status="failed")
    r3 = await make_run(db, a, started_at=now - timedelta(hours=1))
    tie = await make_run(db, b, started_at=now - timedelta(hours=1))
    by_agent = (await client.get(url(org, "/runs"), params={"agent_id": str(a.id)})).json()
    assert [r["id"] for r in by_agent["items"]] == [str(r3.id), str(r2.id), str(r1.id)]
    failed = (await client.get(url(org, "/runs"), params={"status": "failed"})).json()
    assert [r["id"] for r in failed["items"]] == [str(r2.id)]

    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, str | int] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        page = (await client.get(url(org, "/runs"), params=params)).json()
        seen += [r["id"] for r in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(str(r.id) for r in (r1, r2, r3, tie))
    assert len(seen) == 4
    assert (await client.get(url(org, "/runs"), params={"status": "lost"})).status_code == 422


async def test_unpriced_spans_and_the_run_timeline(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    agent = await make_agent(db, org.workspace_id)
    run = await make_run(db, agent, started_at=utcnow() - timedelta(minutes=10))
    root = await make_span(db, run, kind="agent", priced=False, name="root")
    t = run.started_at
    await make_span(
        db,
        run,
        kind="model",
        start_time=t + timedelta(seconds=1),
        parent_span_id=root.span_id,
        name="m1",
    )
    await make_span(
        db,
        run,
        kind="model",
        start_time=t + timedelta(seconds=2),
        priced=False,
        parent_span_id=root.span_id,
        name="m2",
    )
    await make_span(
        db,
        run,
        kind="model",
        start_time=t + timedelta(seconds=3),
        priced=False,
        parent_span_id=root.span_id,
        name="m3",
    )
    [listed] = (await client.get(url(org, "/runs"))).json()["items"]
    assert listed["unpriced_spans"] == 2
    detail = (await client.get(url(org, f"/runs/{run.id}"))).json()
    assert detail["run"]["unpriced_spans"] == 2
    assert [s["name"] for s in detail["spans"]] == ["root", "m1", "m2", "m3"]
    assert detail["spans"][1]["parent_span_id"] == root.span_id
    assert detail["spans_truncated"] is False


async def test_a_parent_comes_before_a_child_that_starts_at_the_same_time(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    # Windows clocks can give a span and its first child the same start time. The parent is
    # listed first, whatever the span IDs.
    agent = await make_agent(db, org.workspace_id)
    run = await make_run(db, agent, started_at=utcnow() - timedelta(minutes=10))
    t = run.started_at
    root = await make_span(
        db, run, kind="agent", name="root", start_time=t, span_id="f" * 16, duration_ms=3000
    )
    await make_span(
        db,
        run,
        name="child",
        start_time=t,
        span_id="0" * 16,
        duration_ms=1000,
        parent_span_id=root.span_id,
    )
    # Two siblings in the same tick: the one that ended first ran first.
    later = t + timedelta(seconds=1)
    await make_span(
        db,
        run,
        name="model",
        start_time=later,
        span_id="1" * 16,
        duration_ms=500,
        parent_span_id=root.span_id,
    )
    await make_span(
        db,
        run,
        name="tool",
        start_time=later,
        span_id="e" * 16,
        duration_ms=0,
        parent_span_id=root.span_id,
    )
    detail = (await client.get(url(org, f"/runs/{run.id}"))).json()
    assert [s["name"] for s in detail["spans"]] == ["root", "child", "tool", "model"]


async def test_the_timeline_is_capped(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telemetry, "MAX_RUN_SPANS", 3)
    agent = await make_agent(db, org.workspace_id)
    run = await make_run(db, agent, started_at=utcnow() - timedelta(minutes=10))
    for n in range(4):
        await make_span(db, run, start_time=run.started_at + timedelta(seconds=n))
    detail = (await client.get(url(org, f"/runs/{run.id}"))).json()
    assert len(detail["spans"]) == 3 and detail["spans_truncated"] is True


async def test_costs_by_day_in_the_workspace_time_zone(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    a = await make_agent(db, org.workspace_id)
    b = await make_agent(db, org.workspace_id)
    # The workspace is in Asia/Kolkata (UTC+5:30): 20:00 UTC on 8 Oct is 9 Oct there.
    await make_run(
        db, a, started_at=datetime(2026, 10, 8, 20, 0, tzinfo=UTC), cost="1", tokens_in=10
    )
    await make_run(
        db, a, started_at=datetime(2026, 10, 8, 10, 0, tzinfo=UTC), cost="2", tokens_in=20
    )
    await make_run(
        db, b, started_at=datetime(2026, 10, 8, 11, 0, tzinfo=UTC), cost="4", tokens_out=5
    )
    await make_run(db, a, started_at=datetime(2026, 9, 1, tzinfo=UTC), cost="100")
    params = {"from": "2026-10-08", "to": "2026-10-09"}
    report = (await client.get(url(org, "/costs"), params=params)).json()
    assert report["currency"] == "USD" and report["time_zone"] == "Asia/Kolkata"
    rows = [(r["day"], Decimal(r["cost_usd"]), r["runs"], r["tokens_in"]) for r in report["rows"]]
    assert rows == [("2026-10-08", Decimal("6"), 2, 20), ("2026-10-09", Decimal("1"), 1, 10)]
    by_agent = (await client.get(url(org, "/costs"), params=params | {"group_by": "agent"})).json()
    pairs = {(r["day"], r["agent_id"]): Decimal(r["cost_usd"]) for r in by_agent["rows"]}
    assert pairs == {
        ("2026-10-08", str(a.id)): Decimal("2"),
        ("2026-10-08", str(b.id)): Decimal("4"),
        ("2026-10-09", str(a.id)): Decimal("1"),
    }


async def test_cost_range_limits(client: httpx.AsyncClient, org: CreatedOrg) -> None:
    def params(start: date, end: date) -> dict[str, str]:
        return {"from": start.isoformat(), "to": end.isoformat()}

    start = date(2026, 1, 1)
    assert (
        await client.get(url(org, "/costs"), params=params(start, start + timedelta(days=91)))
    ).status_code == 200
    assert (
        await client.get(url(org, "/costs"), params=params(start, start + timedelta(days=92)))
    ).status_code == 400
    assert (
        await client.get(url(org, "/costs"), params=params(start, start - timedelta(days=1)))
    ).status_code == 400


@pytest.mark.parametrize("cursor", ["!!!", "bm90IGpzb24", "WyJhIiwgImIiXQ", "WyJub3QtYS11dWlkIl0"])
async def test_bad_cursors_are_400(client: httpx.AsyncClient, org: CreatedOrg, cursor: str) -> None:
    response = await client.get(url(org, "/agents"), params={"cursor": cursor})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid cursor"


def _cursor(*values: str) -> str:
    return encode_cursor(*values)


_UUID = "00000000-0000-0000-0000-000000000000"


@pytest.mark.parametrize(
    "cursor",
    [
        _cursor("2026-10-09T10:00:00", _UUID),  # naive
        _cursor("not-a-date", _UUID),
        _cursor("0001-01-01T00:00:00+05:00", _UUID),  # overflows in UTC
        _cursor("9999-12-31T23:59:59-05:00", _UUID),
        _cursor("2026-10-09T10:00:00+00:00"),  # wrong arity
        _cursor(_UUID),  # agents-shaped
        encode_cursor("x" * 600),  # too long
        base64.urlsafe_b64encode(b"[" * 1500).decode().rstrip("="),  # deeply nested
    ],
)
async def test_bad_run_cursors_are_400(
    client: httpx.AsyncClient, org: CreatedOrg, cursor: str
) -> None:
    response = await client.get(url(org, "/runs"), params={"cursor": cursor})
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Invalid cursor"


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-10-01", "to": "9999-12-31"},
        {"from": "0001-01-01", "to": "2026-10-01"},
        {"from": "0001-01-01", "to": "0001-01-02"},
    ],
)
async def test_extreme_cost_dates_are_400(
    client: httpx.AsyncClient, org: CreatedOrg, params: dict[str, str]
) -> None:
    assert (await client.get(url(org, "/costs"), params=params)).status_code == 400


async def test_agents_report_running_runs(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    busy = await make_agent(db, org.workspace_id, "busy")
    idle = await make_agent(db, org.workspace_id, "idle")
    await make_run(db, busy, status="running", started_at=utcnow() - timedelta(days=5))
    await make_run(db, busy, status="running")
    await make_run(db, busy, status="succeeded")
    await make_run(db, idle, status="abandoned")
    items = {a["name"]: a for a in (await client.get(url(org, "/agents"))).json()["items"]}
    assert items["busy"]["running_runs"] == 2  # counted regardless of start date
    assert items["idle"]["running_runs"] == 0
    detail = (await client.get(url(org, f"/agents/{busy.id}"))).json()
    assert detail["running_runs"] == 2


async def test_agents_report_their_framework_and_sdk_versions(
    client: httpx.AsyncClient, org: CreatedOrg, db: AsyncSession
) -> None:
    agent = await make_agent(
        db,
        org.workspace_id,
        "lg",
        connection="sdk",
        framework="langgraph",
        framework_version="1.2.14",
        sdk_version="0.2.0",
    )
    detail = (await client.get(url(org, f"/agents/{agent.id}"))).json()
    assert (detail["framework"], detail["framework_version"], detail["sdk_version"]) == (
        "langgraph",
        "1.2.14",
        "0.2.0",
    )
    [listed] = (await client.get(url(org, "/agents"))).json()["items"]
    assert listed["framework_version"] == "1.2.14"
