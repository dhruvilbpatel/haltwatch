import uuid
from datetime import timedelta

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, ApprovalRequest, User
from haltwatch_server.policy.approvals import CallIn, request_approval
from haltwatch_server.policy.control import issue_command
from helpers import make_agent, make_channel, make_rule, make_run, sign_in


async def _pending(db: AsyncSession, agent: Agent, fp: str = "fp", **call: object) -> uuid.UUID:
    answer = await request_approval(
        db,
        agent,
        CallIn("send_email", fp, {"to": "a@b.c"}, uuid.uuid4(), **call),
        utcnow(),  # type: ignore[arg-type]
    )
    assert answer.id is not None
    return answer.id


async def test_list_summary_detail(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, "mailer", connection="sdk")
    await make_rule(db, agent)
    await make_channel(db, org.owner_id)
    run = await make_run(db, agent, status="running")
    request_id = await _pending(db, agent, trace_id=run.trace_id)
    await sign_in(client, org.owner_email)
    base = f"/api/workspaces/{org.workspace_id}/approvals"
    assert (await client.get(f"{base}/summary")).json() == {"pending": 1}
    page = (await client.get(base, params={"status": "pending"})).json()
    [row] = page["items"]
    assert row["id"] == str(request_id) and row["agent"] == {"id": str(agent.id), "name": "mailer"}
    assert row["summary"] == 'to: "a@b.c"' and row["run_id"] == str(run.id)
    assert (await client.get(base, params={"status": "approved,denied"})).json()["items"] == []
    assert len((await client.get(base, params={"run_id": str(run.id)})).json()["items"]) == 1
    detail = (await client.get(f"{base}/{request_id}")).json()
    assert detail["preview"] == {"to": "a@b.c"} and detail["rule_pattern"] == "send_email"
    assert [d["kind"] for d in detail["deliveries"]] == ["approval"]
    agent_out = (await client.get(f"/api/workspaces/{org.workspace_id}/agents/{agent.id}")).json()
    assert agent_out["pending_approvals"] == 1


async def test_approve_deny_and_conflicts(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent, timeout_s=60)
    one = await _pending(db, agent, "a")
    two = await _pending(db, agent, "b")
    await sign_in(client, org.owner_email)
    base = f"/api/workspaces/{org.workspace_id}/approvals"
    approved = await client.post(f"{base}/{one}/approve", json={})
    assert approved.status_code == 200 and approved.json()["approval"]["status"] == "approved"
    again = await client.post(f"{base}/{one}/deny", json={})
    assert again.status_code == 409 and again.json()["error"]["code"] == "already_decided"
    assert again.json()["error"]["message"].startswith(f"Already approved by {org.owner_email}")
    denied = await client.post(f"{base}/{two}/deny", json={"reason": "wrong recipient"})
    assert denied.json()["approval"]["reason"] == (
        f"Denied by {org.owner_email} in the dashboard: wrong recipient"
    )
    long = await client.post(f"{base}/{two}/deny", json={"reason": "x" * 201})
    assert long.status_code == 422


async def test_an_expired_request_answers_409(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent, timeout_s=60)
    answer = await request_approval(
        db, agent, CallIn("send_email", "fp", {}, uuid.uuid4()), utcnow() - timedelta(minutes=2)
    )
    await sign_in(client, org.owner_email)
    response = await client.post(
        f"/api/workspaces/{org.workspace_id}/approvals/{answer.id}/approve", json={}
    )
    assert response.status_code == 409 and response.json()["error"]["code"] == "approval_expired"
    after = await client.get(f"/api/workspaces/{org.workspace_id}/approvals/{answer.id}")
    assert after.json()["approval"]["status"] == "expired"


async def test_viewer_and_isolation(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org, other = await make_org(), await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent)
    request_id = await _pending(db, agent)
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    base = f"/api/workspaces/{org.workspace_id}/approvals"
    assert (await client.get(f"{base}/{request_id}")).status_code == 200
    assert (await client.post(f"{base}/{request_id}/approve", json={})).status_code == 403
    await sign_in(client, other.owner_email)
    assert (
        await client.get(f"/api/workspaces/{other.workspace_id}/approvals/{request_id}")
    ).status_code == 404


async def test_foreign_request_through_own_workspace_path_is_404(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org, other = await make_org(), await make_org()
    theirs = await make_agent(db, other.workspace_id, connection="sdk")
    await make_rule(db, theirs)
    request_id = await _pending(db, theirs)
    await sign_in(client, org.owner_email)
    base = f"/api/workspaces/{org.workspace_id}/approvals/{request_id}"
    assert (await client.post(f"{base}/approve", json={})).status_code == 404
    assert (await client.post(f"{base}/deny", json={})).status_code == 404
    assert (await client.get(base)).status_code == 404


async def _stamp(
    db: AsyncSession, request_id: uuid.UUID, at: object, status: str | None = None
) -> None:
    request = await db.get(ApprovalRequest, request_id)
    assert request is not None
    request.requested_at = at  # type: ignore[assignment]
    if status:
        request.status = status
    await db.flush()


async def test_pagination_and_filters(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    other = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent)
    await make_rule(db, other)
    now = utcnow().replace(microsecond=0)
    ids = [await _pending(db, agent, f"f{i}") for i in range(3)]
    ids.append(await _pending(db, other, "o"))
    tie = now - timedelta(hours=1)
    await _stamp(db, ids[0], tie)
    await _stamp(db, ids[1], tie)
    await _stamp(db, ids[2], now - timedelta(hours=3), "approved")
    await _stamp(db, ids[3], now - timedelta(hours=5), "denied")
    await sign_in(client, org.owner_email)
    base = f"/api/workspaces/{org.workspace_id}/approvals"

    for limit in (1, 2):
        seen: list[str] = []
        cursor = None
        for _ in range(10):
            params: dict[str, object] = {"limit": limit}
            if cursor:
                params["cursor"] = cursor
            page = (await client.get(base, params=params)).json()
            seen += [i["id"] for i in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert len(seen) == 4 and set(seen) == {str(i) for i in ids}

    def statuses(items: list[dict[str, object]]) -> set[object]:
        return {i["status"] for i in items}

    got = (await client.get(base, params={"status": "pending"})).json()["items"]
    assert statuses(got) == {"pending"} and len(got) == 2
    got = (await client.get(base, params={"status": "approved,denied,expired"})).json()["items"]
    assert statuses(got) == {"approved", "denied"}
    got = (await client.get(base, params={"agent_id": str(other.id)})).json()["items"]
    assert [i["id"] for i in got] == [str(ids[3])]
    window = {
        "from": (now - timedelta(hours=4)).isoformat(),
        "to": (now - timedelta(hours=2)).isoformat(),
    }
    got = (await client.get(base, params=window)).json()["items"]
    assert [i["id"] for i in got] == [str(ids[2])]
    assert (await client.get(base, params={"from": "2026-01-01T00:00:00"})).status_code == 422
    assert (await client.get(base, params={"to": "2026-01-01T00:00:00"})).status_code == 422
    assert (await client.get(base, params={"status": "bogus"})).status_code == 422
    assert (await client.get(base, params={"status": "pending,bogus"})).status_code == 422
    assert (await client.get(base, params={"cursor": "garbage!!"})).status_code == 400


async def test_foreign_run_filter_is_404(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org, other = await make_org(), await make_org()
    theirs = await make_agent(db, other.workspace_id, connection="sdk")
    run = await make_run(db, theirs)
    await sign_in(client, org.owner_email)
    response = await client.get(
        f"/api/workspaces/{org.workspace_id}/approvals", params={"run_id": str(run.id)}
    )
    assert response.status_code == 404


async def test_viewer_cannot_deny(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent)
    request_id = await _pending(db, agent)
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    url = f"/api/workspaces/{org.workspace_id}/approvals/{request_id}/deny"
    assert (await client.post(url, json={})).status_code == 403


async def test_deny_after_kill_is_409(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent)
    request_id = await _pending(db, agent)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db, agent, "kill", source="dashboard", issued_by=owner, reason=None,
        idempotency_key=None, now=utcnow(),
    )  # fmt: skip
    await sign_in(client, org.owner_email)
    url = f"/api/workspaces/{org.workspace_id}/approvals/{request_id}/deny"
    response = await client.post(url, json={})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_decided"
    assert "killed" in response.json()["error"]["message"].lower()
