"""Pause, resume and kill from the dashboard; command history; agent settings."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import and_, or_, select

from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.api.pagination import (
    DEFAULT_LIMIT,
    Limit,
    decode_cursor,
    encode_cursor,
    parse_aware_datetime,
    parse_uuid,
)
from haltwatch_server.api.telemetry import AgentOut, agents_out
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Command, User
from haltwatch_server.db.scoped import get_agent, get_workspace_for_user
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.control import issue_command

router = APIRouter(prefix="/api/workspaces/{workspace_id}/agents", tags=["commands"])
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
IdempotencyKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]


class CommandCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["pause", "resume", "kill"]
    reason: Reason | None = None
    idempotency_key: IdempotencyKey


class CommandOut(BaseModel):
    id: uuid.UUID
    type: str
    source: str
    reason: str | None
    issued_by_email: str | None
    issued_at: datetime
    acknowledged_at: datetime | None
    incident_id: uuid.UUID | None


class CommandPage(BaseModel):
    items: list[CommandOut]
    next_cursor: str | None


class CommandAccepted(BaseModel):
    command: CommandOut | None
    changed: bool
    agent: AgentOut


class AgentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    failure_mode: Literal["fail_open", "fail_closed"]


def _command_out(command: Command, email: str | None) -> CommandOut:
    return CommandOut(
        id=command.id,
        type=command.type,
        source=command.source,
        reason=command.reason,
        issued_by_email=email,
        issued_at=command.issued_at,
        acknowledged_at=command.acknowledged_at,
        incident_id=command.incident_id,
    )


@router.post("/{agent_id}/commands")
async def send_command(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    body: CommandCreate,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> CommandAccepted:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    agent = await get_agent(db, access, agent_id)
    result = await issue_command(
        db,
        agent,
        body.type,
        source="dashboard",
        issued_by=current.user,
        reason=body.reason or None,
        idempotency_key=body.idempotency_key,
        now=utcnow(),
        ip=client_ip(request),
    )
    await db.commit()
    command = None
    if result.command is not None:
        email = await db.scalar(select(User.email).where(User.id == result.command.issued_by))
        command = _command_out(result.command, email)
    [out] = await agents_out(db, access, [agent])
    return CommandAccepted(command=command, changed=result.changed, agent=out)


@router.get("/{agent_id}/commands")
async def list_commands(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    current: AuthUser,
    db: DbSession,
    cursor: str | None = None,
    limit: Limit = DEFAULT_LIMIT,
) -> CommandPage:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    agent = await get_agent(db, access, agent_id)
    stmt = (
        select(Command, User.email)
        .outerjoin(User, User.id == Command.issued_by)
        .where(Command.agent_id == agent.id)
        .order_by(Command.issued_at.desc(), Command.id.desc())
        .limit(limit + 1)
    )
    if cursor:
        issued_text, id_text = decode_cursor(cursor, 2)
        issued, last_id = parse_aware_datetime(issued_text), parse_uuid(id_text)
        stmt = stmt.where(
            or_(
                Command.issued_at < issued,
                and_(Command.issued_at == issued, Command.id < last_id),
            )
        )
    rows = list(await db.execute(stmt))
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1][0]
        next_cursor = encode_cursor(last.issued_at.isoformat(), str(last.id))
    return CommandPage(
        items=[_command_out(c, email) for c, email in rows[:limit]], next_cursor=next_cursor
    )


@router.patch("/{agent_id}")
async def update_agent(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    body: AgentUpdate,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> AgentOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    agent = await get_agent(db, access, agent_id)
    if agent.failure_mode != body.failure_mode:
        old = agent.failure_mode
        agent.failure_mode = body.failure_mode
        await record(
            db,
            action="agent.updated",
            actor_type="user",
            actor_id=current.user.id,
            organization_id=access.workspace.organization_id,
            workspace_id=access.workspace.id,
            target_type="agent",
            target_id=str(agent.id),
            ip=client_ip(request),
            details={"failure_mode": {"old": old, "new": body.failure_mode}},
        )
        await notify_changes(db, access.workspace.id, [agent.id], [])
        await db.commit()
    [out] = await agents_out(db, access, [agent])
    return out
