import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ActionToken, ApprovalRequest, Notification, ToolRule
from helpers import make_agent, make_channel


async def _request(
    db: AsyncSession, agent_id: uuid.UUID, workspace_id: uuid.UUID, **fields: object
) -> ApprovalRequest:
    now = utcnow()
    values: dict[str, object] = {
        "agent_id": agent_id,
        "workspace_id": workspace_id,
        "tool_name": "send_email",
        "summary": "to: a@b.c",
        "input_fp": "abcd",
        "expires_at": now + timedelta(minutes=10),
        "idempotency_key": str(uuid.uuid4()),
        "rule_pattern": "send_email",
        "timeout_s": 600,
        **fields,
    }
    request = ApprovalRequest(**values)
    db.add(request)
    await db.flush()
    return request


async def test_agent_rules_version_starts_at_zero(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await db.refresh(agent)
    assert agent.rules_version == 0


async def test_tool_rule_checks(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    db.add(ToolRule(agent_id=agent.id, tool_pattern="send_*", action="approve"))
    await db.flush()
    for bad in (
        {"tool_pattern": "send_*", "action": "deny"},  # duplicate pattern for the agent
        {"tool_pattern": "rm -rf", "action": "deny"},  # a space is not allowed
        {"tool_pattern": "x" * 101, "action": "deny"},
        {"tool_pattern": "ok", "action": "approve", "approval_timeout_s": 59},
        {"tool_pattern": "ok", "action": "approve", "approval_timeout_s": 3601},
    ):
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                db.add(ToolRule(agent_id=agent.id, **bad))
                await db.flush()


async def test_one_pending_request_per_identical_call(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    first = await _request(db, agent.id, org.workspace_id)
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await _request(db, agent.id, org.workspace_id)
    first.status = "approved"
    await db.flush()
    await _request(db, agent.id, org.workspace_id)  # allowed once the first is decided


async def test_one_approval_message_per_channel(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    request = await _request(db, agent.id, org.workspace_id)
    channel = await make_channel(db, org.owner_id)
    db.add(
        Notification(
            channel_id=channel.id,
            approval_request_id=request.id,
            workspace_id=org.workspace_id,
            kind="approval",
        )
    )
    await db.flush()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(
                Notification(
                    channel_id=channel.id,
                    approval_request_id=request.id,
                    workspace_id=org.workspace_id,
                    kind="approval",
                )
            )
            await db.flush()


async def test_approval_tokens_are_allowed(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    request = await _request(db, agent.id, org.workspace_id)
    channel = await make_channel(db, org.owner_id)
    note = Notification(
        channel_id=channel.id,
        approval_request_id=request.id,
        workspace_id=org.workspace_id,
        kind="approval",
    )
    db.add(note)
    await db.flush()
    for action in ("approve", "deny"):
        db.add(
            ActionToken(
                token_hash=uuid.uuid4().bytes * 2,
                notification_id=note.id,
                action=action,
                approval_request_id=request.id,
                agent_id=agent.id,
                expires_at=request.expires_at,
            )
        )
    await db.flush()
