"""Finding and creating agents, for agent registration and for OTLP ingest."""

import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Agent
from haltwatch_server.errors import AgentLimitError

MAX_AGENTS_PER_WORKSPACE = 100


async def get_agent_in_workspace(
    db: AsyncSession, workspace_id: uuid.UUID, agent_id: uuid.UUID
) -> Agent | None:
    return await db.scalar(
        select(Agent).where(Agent.id == agent_id, Agent.workspace_id == workspace_id)
    )


async def _find(db: AsyncSession, workspace_id: uuid.UUID, name: str) -> uuid.UUID | None:
    return await db.scalar(
        select(Agent.id).where(Agent.workspace_id == workspace_id, Agent.name == name)
    )


async def upsert_agent(
    db: AsyncSession,
    workspace_id: uuid.UUID,
    name: str,
    *,
    connection: str,
    framework: str | None = None,
    framework_version: str | None = None,
    sdk_version: str | None = None,
    now: datetime,
) -> uuid.UUID:
    """The agent's ID, creating it if needed. Raises AgentLimitError at the cap.

    Registering through the SDK marks an existing agent `sdk` and records its framework,
    framework version and SDK version; naming a framework replaces the version, so a switch
    never keeps an old one. OTLP data never changes an existing agent.
    """
    agent_id = await _find(db, workspace_id, name)
    if agent_id is None:
        # Serialize creation per workspace, so concurrent requests can't overshoot the cap.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"agents:{workspace_id}"},
        )
        agent_id = await _find(db, workspace_id, name)
    if agent_id is not None:
        if connection == "sdk":
            values: dict[str, Any] = {"connection": "sdk"}
            if framework:
                values["framework"] = framework
                values["framework_version"] = framework_version
            if sdk_version:
                values["sdk_version"] = sdk_version
            await db.execute(update(Agent).where(Agent.id == agent_id).values(**values))
        return agent_id
    count = await db.scalar(
        select(func.count()).select_from(Agent).where(Agent.workspace_id == workspace_id)
    )
    if (count or 0) >= MAX_AGENTS_PER_WORKSPACE:
        raise AgentLimitError()
    created: uuid.UUID | None = await db.scalar(
        insert(Agent)
        .values(
            workspace_id=workspace_id,
            name=name,
            connection=connection,
            framework=framework,
            framework_version=framework_version,
            sdk_version=sdk_version,
            lifecycle="short_lived",
            last_seen_at=now,
        )
        .returning(Agent.id)
    )
    assert created is not None
    return created


async def touch_agents(db: AsyncSession, agent_ids: Iterable[uuid.UUID], now: datetime) -> None:
    """Set last_seen_at (the server's clock). Sorted, so concurrent writers lock in order."""
    for agent_id in sorted(set(agent_ids)):
        await db.execute(update(Agent).where(Agent.id == agent_id).values(last_seen_at=now))
