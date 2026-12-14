import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, AuditLog, User
from haltwatch_server.errors import ConflictError, InvalidInputError, NotFoundError
from haltwatch_server.policy.control import control_state
from haltwatch_server.policy.rules import (
    MAX_RULES,
    create_rule,
    delete_rule,
    list_rules,
    rule_for,
    update_rule,
)
from haltwatch_server.policy.tools import match_rule, valid_pattern
from helpers import make_agent

CASES = json.loads((Path(__file__).parent / "data" / "tool_rule_cases.json").read_text())


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_match_rule_cases(case: dict[str, object]) -> None:
    assert match_rule(case["tool"], case["patterns"]) == case["expect"]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("pattern", "ok"),
    [
        ("send_email", True),
        ("*", True),
        ("a.b:c/d-e_f*", True),
        ("", False),
        ("a b", False),
        ("x" * 100, True),
        ("x" * 101, False),
        ("é", False),
        ("a?", False),
    ],
)
def test_valid_pattern(pattern: str, ok: bool) -> None:
    assert valid_pattern(pattern) is ok


async def _owner(db: AsyncSession, org_owner_id: object) -> User:
    user = await db.get(User, org_owner_id)
    assert user is not None
    return user


async def test_create_bumps_version_audits_and_matches(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    user = await _owner(db, org.owner_id)
    now = utcnow()
    rule = await create_rule(
        db, agent, pattern="send_*", action="approve", timeout_s=120, user=user, now=now
    )
    await create_rule(
        db, agent, pattern="send_email", action="deny", timeout_s=None, user=user, now=now
    )
    await db.refresh(agent)
    assert agent.rules_version == 2
    assert rule.approval_timeout_s == 120 and rule.created_by == user.id
    assert [r.tool_pattern for r in await list_rules(db, agent.id)] == ["send_*", "send_email"]
    found = await rule_for(db, agent.id, "send_sms")
    assert found is not None and found.action == "approve"
    exact = await rule_for(db, agent.id, "send_email")
    assert exact is not None and exact.action == "deny"
    assert await rule_for(db, agent.id, "read_file") is None
    actions = list(await db.scalars(select(AuditLog.action).order_by(AuditLog.id)))
    assert actions.count("tool_rule.created") == 2
    assert (await control_state(db, agent)).rules_version == 2


async def test_validation_and_conflicts(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    user = await _owner(db, org.owner_id)
    now = utcnow()
    with pytest.raises(InvalidInputError, match=r"^body\.pattern:"):
        await create_rule(
            db, agent, pattern="bad pattern", action="deny", timeout_s=None, user=user, now=now
        )
    with pytest.raises(InvalidInputError, match=r"^body\.action:"):
        await create_rule(
            db, agent, pattern="x", action="maybe", timeout_s=None, user=user, now=now
        )
    with pytest.raises(InvalidInputError, match=r"^body\.timeout_s:"):
        await create_rule(
            db, agent, pattern="x", action="approve", timeout_s=30, user=user, now=now
        )
    await create_rule(db, agent, pattern="x", action="deny", timeout_s=None, user=user, now=now)
    with pytest.raises(ConflictError, match="already exists"):
        await create_rule(
            db, agent, pattern="x", action="allow", timeout_s=None, user=user, now=now
        )


async def test_rule_cap(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    user = await _owner(db, org.owner_id)
    now = utcnow()
    for n in range(MAX_RULES):
        await create_rule(
            db, agent, pattern=f"t{n}", action="allow", timeout_s=None, user=user, now=now
        )
    with pytest.raises(InvalidInputError, match="100 rules"):
        await create_rule(
            db, agent, pattern="one_more", action="allow", timeout_s=None, user=user, now=now
        )


async def test_update_and_delete(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    other = await make_agent(db, org.workspace_id, connection="sdk")
    user = await _owner(db, org.owner_id)
    now = utcnow()
    rule = await create_rule(
        db, agent, pattern="send_*", action="approve", timeout_s=None, user=user, now=now
    )
    changed = await update_rule(db, agent, rule.id, action="deny", user=user, now=now)
    assert changed.action == "deny" and changed.approval_timeout_s == 600
    with pytest.raises(NotFoundError):
        await update_rule(db, other, rule.id, action="allow", user=user, now=now)
    await delete_rule(db, agent, rule.id, user=user, now=now)
    assert await list_rules(db, agent.id) == []
    refreshed = await db.get(Agent, agent.id, populate_existing=True)
    assert refreshed is not None and refreshed.rules_version == 3
    actions = set(await db.scalars(select(AuditLog.action)))
    assert {"tool_rule.created", "tool_rule.updated", "tool_rule.deleted"} <= actions
