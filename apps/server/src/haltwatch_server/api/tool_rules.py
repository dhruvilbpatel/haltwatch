"""Tool rules on the agent page: list, create, change, delete; known tools."""

import uuid
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel
from sqlalchemy import func, select

from haltwatch_server.api.deps import DbSession
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Span, ToolRule, User
from haltwatch_server.db.scoped import get_agent, get_workspace_for_user
from haltwatch_server.notify.eligibility import owners_linked
from haltwatch_server.policy.rules import create_rule, delete_rule, list_rules, update_rule

router = APIRouter(prefix="/api/workspaces/{workspace_id}/agents", tags=["tool-rules"])
Action = Literal["allow", "deny", "approve"]
TOOL_NAME_DAYS = 30
TOOL_NAME_LIMIT = 200


class RuleOut(BaseModel):
    id: uuid.UUID
    pattern: str
    action: str
    timeout_s: int
    created_at: datetime
    updated_at: datetime
    created_by_email: str | None


class RulesOut(BaseModel):
    rules: list[RuleOut]
    sdk: bool
    failure_mode: str
    owners_linked: int


class RuleCreate(BaseModel):
    pattern: str
    action: Action
    timeout_s: int | None = None


class RuleUpdate(BaseModel):
    pattern: str | None = None
    action: Action | None = None
    timeout_s: int | None = None


class ToolNames(BaseModel):
    names: list[str]


async def _out(db: DbSession, rule: ToolRule) -> RuleOut:
    email = (
        await db.scalar(select(User.email).where(User.id == rule.created_by))
        if rule.created_by
        else None
    )
    return RuleOut(
        id=rule.id,
        pattern=rule.tool_pattern,
        action=rule.action,
        timeout_s=rule.approval_timeout_s,
        created_at=rule.created_at,
        updated_at=rule.updated_at,
        created_by_email=email,
    )


@router.get("/{agent_id}/tool-rules")
async def get_rules(
    workspace_id: uuid.UUID, agent_id: uuid.UUID, current: AuthUser, db: DbSession
) -> RulesOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    agent = await get_agent(db, access, agent_id)
    return RulesOut(
        rules=[await _out(db, r) for r in await list_rules(db, agent.id)],
        sdk=agent.connection == "sdk",
        failure_mode=agent.failure_mode,
        owners_linked=await owners_linked(db, access.workspace.id),
    )


@router.post("/{agent_id}/tool-rules", status_code=201)
async def add_rule(
    workspace_id: uuid.UUID, agent_id: uuid.UUID, body: RuleCreate, current: AuthUser, db: DbSession
) -> RuleOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    agent = await get_agent(db, access, agent_id)
    rule = await create_rule(
        db,
        agent,
        pattern=body.pattern,
        action=body.action,
        timeout_s=body.timeout_s,
        user=current.user,
        now=utcnow(),
    )
    await db.commit()
    return await _out(db, rule)


@router.patch("/{agent_id}/tool-rules/{rule_id}")
async def change_rule(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    rule_id: uuid.UUID,
    body: RuleUpdate,
    current: AuthUser,
    db: DbSession,
) -> RuleOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    agent = await get_agent(db, access, agent_id)
    rule = await update_rule(
        db,
        agent,
        rule_id,
        pattern=body.pattern,
        action=body.action,
        timeout_s=body.timeout_s,
        user=current.user,
        now=utcnow(),
    )
    await db.commit()
    return await _out(db, rule)


@router.delete("/{agent_id}/tool-rules/{rule_id}", status_code=204)
async def remove_rule(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    rule_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
) -> Response:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    agent = await get_agent(db, access, agent_id)
    await delete_rule(db, agent, rule_id, user=current.user, now=utcnow())
    await db.commit()
    return Response(status_code=204)


@router.get("/{agent_id}/tool-names")
async def tool_names(
    workspace_id: uuid.UUID, agent_id: uuid.UUID, current: AuthUser, db: DbSession
) -> ToolNames:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    agent = await get_agent(db, access, agent_id)
    since = utcnow() - timedelta(days=TOOL_NAME_DAYS)
    rows = await db.execute(
        select(Span.tool_name, func.count())
        .where(
            Span.workspace_id == access.workspace.id,
            Span.agent_id == agent.id,
            Span.kind == "tool",
            Span.tool_name.is_not(None),
            Span.start_time >= since,
        )
        .group_by(Span.tool_name)
        .order_by(func.count().desc(), Span.tool_name)
        .limit(TOOL_NAME_LIMIT)
    )
    return ToolNames(names=[name for name, _ in rows if name])
