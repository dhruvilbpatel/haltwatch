import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from helpers import make_agent, make_rule, make_run, make_span, sign_in


async def test_owner_crud(client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    base = f"/api/workspaces/{org.workspace_id}/agents/{agent.id}/tool-rules"
    created = await client.post(
        base, json={"pattern": "send_*", "action": "approve", "timeout_s": 300}
    )
    assert created.status_code == 201, created.text
    rule = created.json()
    assert rule["pattern"] == "send_*" and rule["timeout_s"] == 300
    assert rule["created_by_email"] == org.owner_email
    dup = await client.post(base, json={"pattern": "send_*", "action": "deny"})
    assert dup.status_code == 409
    bad = await client.post(base, json={"pattern": "a b", "action": "deny"})
    assert bad.status_code == 422 and bad.json()["error"]["message"].startswith("body.pattern:")
    patched = await client.patch(f"{base}/{rule['id']}", json={"action": "deny"})
    assert patched.json()["action"] == "deny"
    listed = (await client.get(base)).json()
    assert listed["sdk"] is True and listed["failure_mode"] == "fail_open"
    assert listed["owners_linked"] == 0 and [r["pattern"] for r in listed["rules"]] == ["send_*"]
    gone = await client.delete(f"{base}/{rule['id']}", headers={"Content-Type": "application/json"})
    assert gone.status_code == 204
    assert (await client.get(base)).json()["rules"] == []


async def test_viewers_read_only_and_other_workspaces_404(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org, other = await make_org(), await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    theirs = await make_agent(db, other.workspace_id, connection="sdk")
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    base = f"/api/workspaces/{org.workspace_id}/agents/{agent.id}/tool-rules"
    assert (await client.get(base)).status_code == 200
    assert (await client.post(base, json={"pattern": "x", "action": "deny"})).status_code == 403
    foreign = f"/api/workspaces/{org.workspace_id}/agents/{theirs.id}/tool-rules"
    assert (await client.get(foreign)).status_code == 404


async def test_tool_names(client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    run = await make_run(db, agent)
    for name in ("send_email", "send_email", "read_file"):
        span = await make_span(db, run, kind="tool", name=f"execute_tool {name}")
        span.tool_name = name
    await db.flush()
    await sign_in(client, org.owner_email)
    response = await client.get(f"/api/workspaces/{org.workspace_id}/agents/{agent.id}/tool-names")
    assert response.json() == {"names": ["send_email", "read_file"]}


async def test_viewer_cannot_write_rules(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    rule = await make_rule(db, agent)
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    base = f"/api/workspaces/{org.workspace_id}/agents/{agent.id}/tool-rules"
    assert (await client.post(base, json={"pattern": "x", "action": "deny"})).status_code == 403
    assert (await client.patch(f"{base}/{rule.id}", json={"action": "deny"})).status_code == 403
    gone = await client.delete(f"{base}/{rule.id}", headers={"Content-Type": "application/json"})
    assert gone.status_code == 403


async def test_rules_of_other_agents_and_workspaces_are_404(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org, other = await make_org(), await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    sibling = await make_agent(db, org.workspace_id, connection="sdk")
    foreign = await make_agent(db, other.workspace_id, connection="sdk")
    sibling_rule = await make_rule(db, sibling)
    foreign_rule = await make_rule(db, foreign)
    await sign_in(client, org.owner_email)
    base = f"/api/workspaces/{org.workspace_id}/agents/{agent.id}/tool-rules"
    headers = {"Content-Type": "application/json"}
    for rule in (sibling_rule, foreign_rule):
        assert (await client.patch(f"{base}/{rule.id}", json={"action": "deny"})).status_code == 404
        assert (await client.delete(f"{base}/{rule.id}", headers=headers)).status_code == 404
