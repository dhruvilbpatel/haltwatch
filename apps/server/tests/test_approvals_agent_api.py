import json
import uuid

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from helpers import make_agent, make_rule

PREVIEW = {"to": "client@acme.com"}


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def create_body(agent_id: uuid.UUID, **changes: object) -> dict[str, object]:
    body: dict[str, object] = {
        "agent_id": str(agent_id),
        "tool_name": "send_email",
        "input_fp": "fp1",
        "preview": PREVIEW,
        "call_key": str(uuid.uuid4()),
    }
    body.update(changes)
    return body


async def test_control_poll_carries_the_rules_version(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent)
    response = await client.post("/v1/control", json={"agent_id": str(agent.id)}, headers=auth(key))
    assert response.status_code == 200 and response.json()["rules_version"] == 1
    rules = await client.post(
        "/v1/control/rules", json={"agent_id": str(agent.id)}, headers=auth(key)
    )
    assert rules.json() == {
        "version": 1,
        "rules": [{"pattern": "send_email", "action": "approve", "timeout_s": 600}],
    }


async def test_create_then_status(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent)
    created = await client.post(
        "/v1/control/approvals", json=create_body(agent.id), headers=auth(key)
    )
    assert created.status_code == 200, created.text
    data = created.json()
    assert (
        data["status"] == "pending" and data["expires_in_s"] == 600 and data["rules_version"] == 1
    )
    status = await client.post(
        f"/v1/control/approvals/{data['id']}", json={"agent_id": str(agent.id)}, headers=auth(key)
    )
    assert status.status_code == 200 and status.json()["status"] == "pending"


async def test_no_rule_answers_approved_without_an_id(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    response = await client.post(
        "/v1/control/approvals", json=create_body(agent.id), headers=auth(key)
    )
    assert response.json()["id"] is None and response.json()["status"] == "approved"


async def test_validation(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    for changes in (
        {"tool_name": ""},
        {"tool_name": "x" * 201},
        {"input_fp": ""},
        {"call_key": "nope"},
        {"trace_id": "short"},
        {"preview": {"big": "x" * 3000}},
    ):
        response = await client.post(
            "/v1/control/approvals", json=create_body(agent.id, **changes), headers=auth(key)
        )
        assert response.status_code == 422, (changes, response.text)
    assert len(json.dumps({"big": "x" * 3000})) > 2048


async def test_another_workspaces_agent_is_not_found(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    mine, theirs = await make_org(), await make_org()
    key = await make_api_key(mine)
    agent = await make_agent(db, theirs.workspace_id, connection="sdk")
    response = await client.post(
        "/v1/control/approvals", json=create_body(agent.id), headers=auth(key)
    )
    assert response.status_code == 404
    rules = await client.post(
        "/v1/control/rules", json={"agent_id": str(agent.id)}, headers=auth(key)
    )
    assert rules.status_code == 404


async def test_approval_calls_have_their_own_limiter(
    app: object,
    client: httpx.AsyncClient,
    db: AsyncSession,
    make_org: MakeOrg,
    make_api_key: MakeApiKey,
) -> None:
    from haltwatch_server.ratelimit.bucket import TokenBucketLimiter

    org = await make_org()
    key = await make_api_key(org)
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    app.state.approval_limiter = TokenBucketLimiter(rate=0.001, capacity=1)  # type: ignore[attr-defined]
    first = await client.post(
        "/v1/control/approvals", json=create_body(agent.id), headers=auth(key)
    )
    second = await client.post(
        "/v1/control/approvals", json=create_body(agent.id), headers=auth(key)
    )
    assert first.status_code == 200 and second.status_code == 429
    poll = await client.post("/v1/control", json={"agent_id": str(agent.id)}, headers=auth(key))
    assert poll.status_code == 200  # the control poll is unaffected
