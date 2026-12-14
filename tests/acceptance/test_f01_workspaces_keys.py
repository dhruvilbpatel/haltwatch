"""F1: a user can create a workspace, register an agent and get an API key scoped to that
workspace; keys are stored hashed and can be revoked."""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

import httpx
import pytest

from conftest import CheckStart, Owner, Psql
from report import Secrets
from stack import Stack

pytestmark = pytest.mark.acceptance
ID = "F1"


def agent_api(stack: Stack, key: str) -> httpx.Client:
    return httpx.Client(base_url=stack.url, headers={"Authorization": f"Bearer {key}"}, timeout=15)


def test_f1_workspace_key_agent_hash_scope_and_revoke(
    stack: Stack,
    owner: Owner,
    agent_key: str,
    psql: Psql,
    check: CheckStart,
    known_secrets: Secrets,
) -> None:
    # No assert below has a key (or anything computed from one) in its expression: pytest's
    # assertion rewriting would quote it. Each compares a precomputed boolean or a hash.
    dashboard = owner.client
    suffix = secrets.token_hex(3)

    with check(ID, "Create workspace B through the dashboard API as the demo owner") as c:
        made = dashboard.post("/api/workspaces", json={"name": f"Acceptance B {suffix}"})
        assert made.status_code == 201, f"HTTP {made.status_code}"
        ws_b = made.json()["id"]
        assert ws_b != owner.workspace_id
        c.evidence = f"workspace B {ws_b} (HTTP 201), demo workspace A {owner.workspace_id}"

    with check(ID, "Create an API key in workspace B; /v1/whoami with it names workspace B") as c:
        made = dashboard.post(f"/api/workspaces/{ws_b}/api-keys", json={"name": "accept-f1"})
        assert made.status_code == 201, f"HTTP {made.status_code}"
        key_b, key_id, prefix = made.json()["key"], made.json()["id"], made.json()["prefix"]
        known_secrets.add(key_b)
        with agent_api(stack, key_b) as api:
            who = api.get("/v1/whoami")
        assert who.status_code == 200, f"whoami HTTP {who.status_code}"
        assert who.json()["workspace_id"] == ws_b
        c.evidence = f"key {key_id} (prefix hwk_{prefix}_…); whoami → workspace {ws_b}"

    agent_name = f"accept-f1-{suffix}"
    with check(ID, "Register an agent with workspace B's key; it lists in B only") as c:
        with agent_api(stack, key_b) as api:
            registered = api.post("/v1/agents", json={"name": agent_name})
        assert registered.status_code == 200, f"HTTP {registered.status_code}"
        agent_b = registered.json()["agent_id"]
        assert registered.json()["workspace_id"] == ws_b
        in_b = dashboard.get(f"/api/workspaces/{ws_b}/agents").json()["items"]
        assert [a["id"] for a in in_b] == [agent_b]
        c.evidence = f"agent {agent_name} = {agent_b}, the only agent in workspace B"

    with check(ID, "In api_keys (psql): key_hash = SHA-256 of the key; no plaintext key") as c:
        stored = psql(f"SELECT encode(key_hash, 'hex') FROM api_keys WHERE id = '{key_id}'")
        hash_matches = stored == hashlib.sha256(key_b.encode()).hexdigest()
        assert hash_matches, "B's key_hash isn't the SHA-256 of B's key"
        demo_hash = hashlib.sha256(agent_key.encode()).hexdigest()
        demo_rows = psql(
            f"SELECT count(*) FROM api_keys WHERE encode(key_hash, 'hex') = '{demo_hash}'"
        )
        assert demo_rows == "1", "the demo key's SHA-256 isn't stored exactly once"
        table = psql("SELECT row_to_json(k)::text FROM api_keys k")
        rows = table.count("\n") + 1 if table else 0
        leaked = any(key in table or key.rsplit("_", 1)[1] in table for key in (key_b, agent_key))
        del table  # the whole table must not reach an assertion message either
        assert not leaked, "a plaintext key (or its 40-char secret) is stored in api_keys"
        c.evidence = (
            f"B's key_hash = sha256(key) = {stored[:12]}…; the demo key's hash also matches; "
            f"all {rows} api_keys rows as JSON hold neither key nor its 40-char secret"
        )

    with check(ID, "Workspace A's key can't see or use workspace B's agent") as c:
        with agent_api(stack, agent_key) as api:
            who = api.get("/v1/whoami").json()["workspace_id"]
            run = api.post(
                "/v1/runs",
                json={
                    "agent_id": agent_b,
                    "trace_id": uuid.uuid4().hex,
                    "started_at": datetime.now(UTC).isoformat(),
                },
            )
        assert who == owner.workspace_id
        assert run.status_code == 404, f"A's key starting a run for B's agent: {run.status_code}"
        in_a = dashboard.get(f"/api/workspaces/{owner.workspace_id}/agents/{agent_b}")
        assert in_a.status_code == 404, f"B's agent read in workspace A: {in_a.status_code}"
        names_a = {a["name"] for a in dashboard.get(
            f"/api/workspaces/{owner.workspace_id}/agents", params={"limit": 200}
        ).json()["items"]}  # fmt: skip
        assert agent_name not in names_a
        c.evidence = (
            f"A's key (workspace {who}): POST /v1/runs for B's agent → 404; "
            "B's agent → 404 under workspace A and absent from A's agent list"
        )

    with check(ID, "Revoke B's key in the dashboard; the next agent call gets 401") as c:
        revoked = dashboard.post(f"/api/workspaces/{ws_b}/api-keys/{key_id}/revoke", json={})
        assert revoked.status_code == 200, f"revoke HTTP {revoked.status_code}"
        assert revoked.json()["revoked_at"] is not None
        with agent_api(stack, key_b) as api:
            after = api.get("/v1/whoami")
            again = api.post("/v1/agents", json={"name": agent_name})
        assert after.status_code == 401, f"whoami after revoke: {after.status_code}"
        assert again.status_code == 401, f"register after revoke: {again.status_code}"
        c.evidence = (
            f"revoked_at {revoked.json()['revoked_at']}; then GET /v1/whoami → 401, "
            "POST /v1/agents → 401"
        )
