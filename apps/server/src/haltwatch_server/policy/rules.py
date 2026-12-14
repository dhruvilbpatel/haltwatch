"""Per-agent tool rules. Every change bumps agents.rules_version in the same
transaction; the SDK refetches its rules when the version it sees moves."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.db.models import Agent, ToolRule, User, Workspace
from haltwatch_server.errors import ConflictError, InvalidInputError, NotFoundError
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.control import lock_agents
from haltwatch_server.policy.tools import RULE_ACTIONS, match_rule, valid_pattern

MAX_RULES = 100
DEFAULT_TIMEOUT_S = 600
MIN_TIMEOUT_S, MAX_TIMEOUT_S = 60, 3600
PATTERN_HELP = "body.pattern: Use letters, digits, _ . : / - and * (up to 100 characters)"


async def list_rules(db: AsyncSession, agent_id: uuid.UUID) -> list[ToolRule]:
    return list(
        await db.scalars(
            select(ToolRule)
            .where(ToolRule.agent_id == agent_id)
            .order_by(ToolRule.created_at, ToolRule.id)
        )
    )


async def rule_for(db: AsyncSession, agent_id: uuid.UUID, tool_name: str) -> ToolRule | None:
    rules = await list_rules(db, agent_id)
    index = match_rule(tool_name, [r.tool_pattern for r in rules])
    return rules[index] if index is not None else None


def _check(pattern: str | None, action: str | None, timeout_s: int | None) -> None:
    if pattern is not None and not valid_pattern(pattern):
        raise InvalidInputError(PATTERN_HELP)
    if action is not None and action not in RULE_ACTIONS:
        raise InvalidInputError("body.action: Must be allow, deny or approve")
    if timeout_s is not None and not MIN_TIMEOUT_S <= timeout_s <= MAX_TIMEOUT_S:
        raise InvalidInputError("body.timeout_s: Must be between 60 and 3600 seconds")


async def _taken(
    db: AsyncSession, agent_id: uuid.UUID, pattern: str, except_id: uuid.UUID | None = None
) -> bool:
    stmt = select(ToolRule.id).where(
        ToolRule.agent_id == agent_id, ToolRule.tool_pattern == pattern
    )
    if except_id is not None:
        stmt = stmt.where(ToolRule.id != except_id)
    return await db.scalar(stmt) is not None


async def _changed(
    db: AsyncSession,
    agent: Agent,
    rule_id: uuid.UUID,
    action: str,
    user: User,
    details: dict[str, Any],
) -> None:
    agent.rules_version += 1
    organization_id = await db.scalar(
        select(Workspace.organization_id).where(Workspace.id == agent.workspace_id)
    )
    await record(
        db,
        action=action,
        actor_type="user",
        actor_id=user.id,
        organization_id=organization_id,
        workspace_id=agent.workspace_id,
        target_type="tool_rule",
        target_id=str(rule_id),
        details={"agent_id": str(agent.id), **details},
    )
    await db.flush()
    await notify_changes(db, agent.workspace_id, [agent.id], [])


def _values(rule: ToolRule) -> dict[str, Any]:
    return {
        "pattern": rule.tool_pattern,
        "action": rule.action,
        "timeout_s": rule.approval_timeout_s,
    }


async def create_rule(
    db: AsyncSession,
    agent: Agent,
    *,
    pattern: str,
    action: str,
    timeout_s: int | None,
    user: User,
    now: datetime,
) -> ToolRule:
    _check(pattern, action, timeout_s)
    [locked] = await lock_agents(db, [agent.id])
    count = await db.scalar(
        select(func.count()).select_from(ToolRule).where(ToolRule.agent_id == locked.id)
    )
    if (count or 0) >= MAX_RULES:
        raise InvalidInputError(f"This agent already has {MAX_RULES} rules")
    if await _taken(db, locked.id, pattern):
        raise ConflictError("A rule for this pattern already exists")
    rule = ToolRule(
        agent_id=locked.id,
        tool_pattern=pattern,
        action=action,
        approval_timeout_s=timeout_s if timeout_s is not None else DEFAULT_TIMEOUT_S,
        created_by=user.id,
        created_at=now,
        updated_at=now,
    )
    db.add(rule)
    await db.flush()
    await _changed(db, locked, rule.id, "tool_rule.created", user, _values(rule))
    return rule


async def _rule(db: AsyncSession, agent: Agent, rule_id: uuid.UUID) -> ToolRule:
    rule = await db.scalar(
        select(ToolRule)
        .where(ToolRule.id == rule_id, ToolRule.agent_id == agent.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if rule is None:
        raise NotFoundError("Rule not found")
    return rule


async def update_rule(
    db: AsyncSession,
    agent: Agent,
    rule_id: uuid.UUID,
    *,
    pattern: str | None = None,
    action: str | None = None,
    timeout_s: int | None = None,
    user: User,
    now: datetime,
) -> ToolRule:
    _check(pattern, action, timeout_s)
    [locked] = await lock_agents(db, [agent.id])
    rule = await _rule(db, locked, rule_id)
    before = _values(rule)
    if pattern is not None and pattern != rule.tool_pattern:
        if await _taken(db, locked.id, pattern, except_id=rule.id):
            raise ConflictError("A rule for this pattern already exists")
        rule.tool_pattern = pattern
    if action is not None:
        rule.action = action
    if timeout_s is not None:
        rule.approval_timeout_s = timeout_s
    rule.updated_at = now
    await db.flush()
    await _changed(
        db, locked, rule.id, "tool_rule.updated", user, {"before": before, "after": _values(rule)}
    )
    return rule


async def delete_rule(
    db: AsyncSession, agent: Agent, rule_id: uuid.UUID, *, user: User, now: datetime
) -> None:
    [locked] = await lock_agents(db, [agent.id])
    rule = await _rule(db, locked, rule_id)
    values = _values(rule)
    await db.delete(rule)
    await db.flush()
    await _changed(db, locked, rule_id, "tool_rule.deleted", user, values)
