"""Agent health settings and the cron preview."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from pydantic_core import PydanticCustomError

from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.api.telemetry import AgentOut, agents_out
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.scoped import get_agent, get_workspace_for_user
from haltwatch_server.detection.recompute import recompute_health
from haltwatch_server.detection.settings import (
    SCHEDULE_HINT,
    InvalidSchedule,
    check_schedule,
    effective,
    next_due,
    next_runs,
)
from haltwatch_server.errors import InvalidInputError
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.policy.control import lock_agents
from haltwatch_server.policy.incidents import resolve_open_incidents

router = APIRouter(prefix="/api/workspaces/{workspace_id}/agents", tags=["health"])
preview_router = APIRouter(prefix="/api/workspaces/{workspace_id}", tags=["health"])

LOOP_HINT = "Enter 0 to turn loop detection off, or 2 to 100"
# null means "use the workspace default" (thresholds) or "no schedule".
NULLABLE = frozenset({"dead_after_s", "stuck_after_min", "loop_threshold", "schedule"})


def _schedule(value: str) -> str:
    try:
        return check_schedule(value)
    except InvalidSchedule:
        raise PydanticCustomError("schedule", SCHEDULE_HINT) from None


def _loop_threshold(value: int) -> int:
    if value != 0 and not 2 <= value <= 100:
        raise PydanticCustomError("loop_threshold", LOOP_HINT)
    return value


Schedule = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=100), AfterValidator(_schedule)
]
LoopThreshold = Annotated[int, AfterValidator(_loop_threshold)]


class HealthUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lifecycle: Literal["short_lived", "always_on", "scheduled"] | None = None
    dead_after_s: Annotated[int, Field(ge=30, le=86400)] | None = None
    stuck_after_min: Annotated[int, Field(ge=1, le=1440)] | None = None
    loop_threshold: LoopThreshold | None = None
    schedule: Schedule | None = None
    schedule_grace_min: Annotated[int, Field(ge=1, le=1440)] | None = None


class CronPreviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schedule: Schedule


class CronPreviewOut(BaseModel):
    next_runs: list[datetime]


@router.patch("/{agent_id}/health")
async def update_health(
    workspace_id: uuid.UUID,
    agent_id: uuid.UUID,
    body: HealthUpdate,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> AgentOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    found = await get_agent(db, access, agent_id)
    requested: dict[str, Any] = body.model_dump(exclude_unset=True)
    for field, value in requested.items():
        if value is None and field not in NULLABLE:
            raise InvalidInputError(f"body.{field}: This setting can't be empty")
    [agent] = await lock_agents(db, [found.id])
    lifecycle = requested.get("lifecycle", agent.lifecycle)
    schedule = requested.get("schedule", agent.schedule)
    if lifecycle == "scheduled" and not schedule:
        raise InvalidInputError("body.schedule: Add a schedule for a scheduled agent")
    if (
        lifecycle == "scheduled"
        and schedule
        and "lifecycle" in requested
        and "schedule" not in requested
    ):
        # Switching to scheduled uses the saved schedule as-is: make sure it can be read.
        try:
            check_schedule(schedule)
        except InvalidSchedule:
            raise InvalidInputError(f"body.schedule: {SCHEDULE_HINT}") from None
    changed = {k: v for k, v in requested.items() if getattr(agent, k) != v}
    if changed:
        now = utcnow()
        for field, value in changed.items():
            setattr(agent, field, value)
        if "lifecycle" in changed or "schedule" in changed:
            agent.next_due_at = (
                next_due(schedule, now) if lifecycle == "scheduled" and schedule else None
            )
        incidents: list[uuid.UUID] = []
        if agent.lifecycle != "always_on":
            incidents += await resolve_open_incidents(
                db,
                type="agent_dead",
                agent_id=agent.id,
                message="Agent is no longer always-on",
                now=now,
            )
        if agent.next_due_at is None:
            incidents += await resolve_open_incidents(
                db,
                type="schedule_missed",
                agent_id=agent.id,
                message="Agent no longer has a schedule",
                now=now,
            )
        await recompute_health(db, agent, effective(agent, access.workspace), now)
        await record(
            db,
            action="agent.health_settings_updated",
            actor_type="user",
            actor_id=current.user.id,
            organization_id=access.workspace.organization_id,
            workspace_id=access.workspace.id,
            target_type="agent",
            target_id=str(agent.id),
            ip=client_ip(request),
            details={"changed": changed},
        )
        await notify_changes(db, access.workspace.id, [agent.id], [], incident_ids=incidents)
        await db.commit()
    [out] = await agents_out(db, access, [agent])
    return out


@preview_router.post("/cron-preview")
async def cron_preview(
    workspace_id: uuid.UUID, body: CronPreviewIn, current: AuthUser, db: DbSession
) -> CronPreviewOut:
    await get_workspace_for_user(db, current.user, workspace_id)
    return CronPreviewOut(next_runs=next_runs(body.schedule, utcnow()))
