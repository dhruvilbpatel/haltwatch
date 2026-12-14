"""Small builders shared by the worker-job and read-API tests."""

import itertools
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import DEFAULT_PASSWORD
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    ActionToken,
    Agent,
    AlertPreference,
    ApiKey,
    ApprovalRequest,
    AuditLog,
    Budget,
    BudgetLease,
    ChannelLinkCode,
    Command,
    Heartbeat,
    Incident,
    IncidentEvent,
    ModelPrice,
    Notification,
    NotificationChannel,
    Organization,
    Run,
    Span,
    ToolRule,
    User,
    UserSession,
    Workspace,
    WorkspaceMember,
)
from haltwatch_server.fx.rates import Rate, effective_rate
from haltwatch_server.onboarding import CreatedOrg

_names = itertools.count(1)


async def sign_in(client: httpx.AsyncClient, email: str) -> None:
    response = await client.post(
        "/api/auth/login", json={"email": email, "password": DEFAULT_PASSWORD}
    )
    assert response.status_code == 200, response.text


async def make_agent(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    name: str | None = None,
    *,
    connection: str = "otel",
    lifecycle: str = "short_lived",
    **fields: Any,
) -> Agent:
    agent = Agent(
        workspace_id=workspace_id,
        name=name or f"agent-{next(_names)}",
        connection=connection,
        lifecycle=lifecycle,
        **fields,
    )
    db.add(agent)
    await db.flush()
    return agent


async def make_run(
    db: AsyncSession,
    agent: Agent,
    *,
    started_at: datetime | None = None,
    status: str = "succeeded",
    cost: str = "0",
    tokens_in: int = 0,
    tokens_out: int = 0,
    model_calls: int = 0,
    last_activity_at: datetime | None = None,
) -> Run:
    started = started_at or utcnow() - timedelta(hours=1)
    run = Run(
        agent_id=agent.id,
        workspace_id=agent.workspace_id,
        trace_id=secrets.token_hex(16),
        status=status,
        started_at=started,
        cost_usd=Decimal(cost),
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        model_calls=model_calls,
        last_activity_at=last_activity_at or started,
    )
    db.add(run)
    await db.flush()
    return run


async def make_span(
    db: AsyncSession,
    run: Run,
    *,
    kind: str = "model",
    start_time: datetime | None = None,
    parent_span_id: str | None = None,
    priced: bool = True,
    name: str = "span",
    span_id: str | None = None,
    duration_ms: int | None = None,
) -> Span:
    span = Span(
        start_time=start_time or run.started_at,
        trace_id=run.trace_id,
        span_id=span_id or secrets.token_hex(8),
        duration_ms=duration_ms,
        run_id=run.id,
        agent_id=run.agent_id,
        workspace_id=run.workspace_id,
        parent_span_id=parent_span_id,
        kind=kind,
        name=name,
        priced=priced,
        cost_usd=Decimal("0.001") if priced else None,
    )
    db.add(span)
    await db.flush()
    return span


@dataclass
class World:
    """One organization with an SDK agent, a running run and the workspace's INR rate."""

    org: CreatedOrg
    workspace: Workspace
    agent: Agent
    run: Run
    rate: Rate


async def make_world(db: AsyncSession, org: CreatedOrg, *, connection: str = "sdk") -> World:
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    agent = await make_agent(db, org.workspace_id, connection=connection)
    run = await make_run(db, agent, status="running", started_at=utcnow())
    rate = await effective_rate(db, workspace)
    assert rate is not None, "the FX snapshot must be loaded (conftest engine fixture)"
    return World(org=org, workspace=workspace, agent=agent, run=run, rate=rate)


async def make_budget(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    period: str = "day",
    limit: str = "200",
    action: str = "pause",
    agent_id: uuid.UUID | None = None,
    soft_alert_pct: int = 80,
) -> Budget:
    budget = Budget(
        workspace_id=workspace_id,
        agent_id=agent_id,
        period=period,
        limit_amount=Decimal(limit),
        currency="INR",
        soft_alert_pct=soft_alert_pct,
        action_on_exceed=action,
    )
    db.add(budget)
    await db.flush()
    return budget


async def purge_org(db: AsyncSession, org: CreatedOrg) -> None:
    """Delete everything one test organization created. The caller commits."""
    ws, org_id = org.workspace_id, org.organization_id
    agent_ids = select(Agent.id).where(Agent.workspace_id == ws)
    user_ids = select(User.id).where(User.organization_id == org_id)
    channel_ids = select(NotificationChannel.id).where(NotificationChannel.user_id.in_(user_ids))
    incident_ids = select(Incident.id).where(Incident.workspace_id == ws)
    approval_ids = select(ApprovalRequest.id).where(ApprovalRequest.agent_id.in_(agent_ids))
    note_ids = select(Notification.id).where(
        Notification.channel_id.in_(channel_ids)
        | Notification.incident_id.in_(incident_ids)
        | Notification.approval_request_id.in_(approval_ids)
    )
    for statement in (
        delete(ActionToken).where(
            ActionToken.notification_id.in_(note_ids) | ActionToken.agent_id.in_(agent_ids)
        ),
        delete(Notification).where(Notification.id.in_(note_ids)),
        delete(ChannelLinkCode).where(ChannelLinkCode.user_id.in_(user_ids)),
        delete(AlertPreference).where(AlertPreference.user_id.in_(user_ids)),
        delete(NotificationChannel).where(NotificationChannel.user_id.in_(user_ids)),
        delete(ApprovalRequest).where(ApprovalRequest.agent_id.in_(agent_ids)),
        delete(ToolRule).where(ToolRule.agent_id.in_(agent_ids)),
        delete(Heartbeat).where(Heartbeat.agent_id.in_(agent_ids)),
        delete(Command).where(Command.agent_id.in_(agent_ids)),
        update(Agent).where(Agent.workspace_id == ws).values(status_incident_id=None),
        delete(IncidentEvent).where(IncidentEvent.incident_id.in_(incident_ids)),
        delete(Incident).where(Incident.workspace_id == ws),
        delete(BudgetLease).where(BudgetLease.workspace_id == ws),
        delete(Budget).where(Budget.workspace_id == ws),
        delete(Span).where(Span.workspace_id == ws),
        delete(Run).where(Run.workspace_id == ws),
        delete(Agent).where(Agent.workspace_id == ws),
        delete(ModelPrice).where(ModelPrice.workspace_id == ws),
        delete(ApiKey).where(ApiKey.workspace_id == ws),
        delete(WorkspaceMember).where(WorkspaceMember.workspace_id == ws),
        delete(AuditLog).where(AuditLog.organization_id == org_id),
        delete(UserSession).where(UserSession.user_id.in_(user_ids)),
        delete(Workspace).where(Workspace.id == ws),
        delete(User).where(User.organization_id == org_id),
        delete(Organization).where(Organization.id == org_id),
    ):
        await db.execute(statement)


_chats = itertools.count(5000)


async def make_channel(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    chat_id: int | None = None,
    enabled: bool = True,
    label: str = "@tester",
) -> NotificationChannel:
    chat = chat_id if chat_id is not None else next(_chats)
    channel = NotificationChannel(
        user_id=user_id,
        type="telegram",
        address=str(chat),
        external_user_id=str(chat),
        label=label,
        verified_at=utcnow(),
        enabled=enabled,
    )
    db.add(channel)
    await db.flush()
    return channel


async def make_rule(
    db: AsyncSession,
    agent: Agent,
    pattern: str = "send_email",
    action: str = "approve",
    timeout_s: int = 600,
) -> ToolRule:
    rule = ToolRule(
        agent_id=agent.id, tool_pattern=pattern, action=action, approval_timeout_s=timeout_s
    )
    db.add(rule)
    agent.rules_version += 1
    await db.flush()
    return rule
