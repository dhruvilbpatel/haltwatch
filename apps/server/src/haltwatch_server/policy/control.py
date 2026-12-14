"""Pause, resume and kill: commands, agent status and the state the SDK polls."""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.db.models import Agent, Command, Incident, Run, User, Workspace
from haltwatch_server.db.models.base import IPAddress
from haltwatch_server.errors import ConflictError
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.notify.alerts import agent_changed
from haltwatch_server.policy.incidents import add_event
from haltwatch_server.policy.leases import release_run_leases

POLL_SECONDS = 5
CommandType = Literal["pause", "resume", "kill"]
Source = Literal["dashboard", "system", "telegram"]
Cause = Literal["manual", "budget", "loop"]

TARGET_STATUS: dict[str, str] = {"pause": "paused", "resume": "active", "kill": "killed"}
AUDIT_ACTION: dict[str, str] = {
    "pause": "agent.paused",
    "resume": "agent.resumed",
    "kill": "agent.killed",
}
VIA: dict[str, str] = {
    "dashboard": " from the dashboard",
    "telegram": " from Telegram",
    "system": "",
}
VERB: dict[str, str] = {"pause": "Paused", "resume": "Resumed", "kill": "Killed"}


@dataclass(frozen=True)
class ControlState:
    status: str
    cause: str | None
    reason: str | None
    failure_mode: str
    latest_command_id: uuid.UUID | None
    rules_version: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cause": self.cause,
            "reason": self.reason,
            "failure_mode": self.failure_mode,
            "rules_version": self.rules_version,
            "latest_command_id": str(self.latest_command_id) if self.latest_command_id else None,
            "poll_s": POLL_SECONDS,
        }


@dataclass(frozen=True)
class CommandResult:
    command: Command | None
    changed: bool
    stopped_runs: list[uuid.UUID]
    incident_ids: list[uuid.UUID] = field(default_factory=list)


async def control_state(db: AsyncSession, agent: Agent) -> ControlState:
    latest = await db.scalar(
        select(Command).where(Command.agent_id == agent.id).order_by(Command.id.desc()).limit(1)
    )
    reason: str | None = None
    if agent.status != "active":
        if agent.status_incident_id is not None:
            reason = await db.scalar(
                select(Incident.summary).where(Incident.id == agent.status_incident_id)
            )
        elif latest is not None:
            reason = latest.reason
    return ControlState(
        status=agent.status,
        cause=agent.status_cause,
        reason=reason,
        failure_mode=agent.failure_mode,
        latest_command_id=latest.id if latest is not None else None,
        rules_version=agent.rules_version,
    )


async def lock_agents(db: AsyncSession, agent_ids: Iterable[uuid.UUID]) -> list[Agent]:
    ids = sorted(set(agent_ids))
    if not ids:
        return []
    return list(
        await db.scalars(
            select(Agent)
            .where(Agent.id.in_(ids))
            .order_by(Agent.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


def _is_no_op(status: str, kind: CommandType) -> bool:
    if kind == "pause":
        return status in ("paused", "killed")  # a pause never downgrades a kill
    if kind == "resume":
        return status == "active"
    return status == "killed"


async def issue_command(
    db: AsyncSession,
    agent: Agent,
    kind: CommandType,
    *,
    source: Source,
    issued_by: User | None,
    reason: str | None,
    idempotency_key: str | None,
    now: datetime,
    incident_id: uuid.UUID | None = None,
    cause: Cause = "manual",
    incident_message: str | None = None,
    ip: IPAddress | None = None,
    release_leases: bool = True,
) -> CommandResult:
    """Apply one command. Locks the agent first (lock order: agents, runs, leases, usage).

    With `release_leases=False` a kill leaves the stopped runs' leases open: a caller acting
    on several agents releases them all at once after its loop."""
    [locked] = await lock_agents(db, [agent.id])
    if idempotency_key is not None:
        existing = await db.scalar(
            select(Command).where(Command.idempotency_key == idempotency_key)
        )
        if existing is not None:
            if existing.agent_id != locked.id:
                raise ConflictError("This idempotency key was already used for another agent")
            return CommandResult(existing, False, [])
    if locked.connection != "sdk":
        raise ConflictError(
            "This agent connects through OpenTelemetry only; Haltwatch can't pause, resume "
            "or kill it"
        )
    if locked.status == "archived":
        raise ConflictError("Archived agents can't be paused, resumed or killed")
    if _is_no_op(locked.status, kind):
        return CommandResult(None, False, [])

    command_id = (
        await db.execute(
            insert(Command)
            .values(
                agent_id=locked.id,
                type=kind,
                source=source,
                reason=reason,
                issued_by=issued_by.id if issued_by is not None else None,
                incident_id=incident_id,
                issued_at=now,
                idempotency_key=idempotency_key,
            )
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(Command.id)
        )
    ).scalar_one_or_none()
    if command_id is None:  # a concurrent request with the same key won the race
        existing = await db.scalar(
            select(Command).where(Command.idempotency_key == idempotency_key)
        )
        if existing is not None and existing.agent_id != locked.id:
            raise ConflictError("This idempotency key was already used for another agent")
        return CommandResult(existing, False, [])
    command = await db.get(Command, command_id)
    assert command is not None

    previous_cause, previous_incident = locked.status_cause, locked.status_incident_id
    locked.status = TARGET_STATUS[kind]
    locked.status_changed_at = now
    if kind == "resume":
        locked.status_cause = None
        locked.status_incident_id = None
    else:
        locked.status_cause = cause
        locked.status_incident_id = incident_id
    if kind == "kill":
        # Agents, then approval requests. Imported here: approvals imports this module.
        from haltwatch_server.policy.approvals import deny_pending_for_agent

        await deny_pending_for_agent(db, locked, now)
    if kind == "resume":
        # Loop counting restarts now, so the calls that caused a loop pause don't pause the
        # agent again the moment it resumes. Agents, then runs: the lock order.
        await db.execute(
            update(Run)
            .where(Run.agent_id == locked.id, Run.status == "running")
            .values(loop_checked_from=now)
        )

    stopped: list[uuid.UUID] = []
    if kind == "kill":
        summary = "Killed by owner" if cause == "manual" else "Killed: budget exceeded"
        stopped = list(
            await db.scalars(
                update(Run)
                .where(Run.agent_id == locked.id, Run.status == "running")
                .values(status="stopped", ended_at=now, error_summary=summary)
                .returning(Run.id)
            )
        )
        if release_leases:
            await release_run_leases(db, stopped, reason="released", now=now)

    organization_id = await db.scalar(
        select(Workspace.organization_id).where(Workspace.id == locked.workspace_id)
    )
    await record(
        db,
        action=AUDIT_ACTION[kind],
        actor_type="user" if issued_by is not None else "system",
        actor_id=issued_by.id if issued_by is not None else None,
        organization_id=organization_id,
        workspace_id=locked.workspace_id,
        target_type="agent",
        target_id=str(locked.id),
        ip=ip,
        details={"reason": reason, "source": source, "command_id": str(command.id)},
    )

    via = VIA[source]
    who = issued_by.email if issued_by is not None else None
    incidents: list[uuid.UUID] = []
    if kind == "resume" and previous_incident is not None and previous_cause in ("budget", "loop"):
        message = f"Resumed by {who}{via}" if who else "Resumed at period reset"
        await add_event(
            db,
            previous_incident,
            kind="action",
            message=message,
            actor_type="user" if issued_by is not None else "system",
            actor_id=issued_by.id if issued_by is not None else None,
            now=now,
        )
        incidents.append(previous_incident)
    target = incident_id if incident_id is not None else previous_incident
    if kind != "resume" and target is not None and target not in incidents:
        default = f"{VERB[kind]} by {who}{via}" if who else f"{VERB[kind]} {locked.name}"
        await add_event(
            db,
            target,
            kind="action",
            message=incident_message or default,
            actor_type="user" if issued_by is not None else "system",
            actor_id=issued_by.id if issued_by is not None else None,
            details={"agent_id": str(locked.id), "command_id": str(command.id)},
            now=now,
        )
        incidents.append(target)
    await agent_changed(db, locked.id, now)
    await notify_changes(db, locked.workspace_id, [locked.id], stopped, incident_ids=incidents)
    agent.status = locked.status  # the caller's object, if it isn't the same instance
    return CommandResult(command, True, stopped, incidents)


async def acknowledge_commands(
    db: AsyncSession, agent: Agent, command_id: uuid.UUID, now: datetime
) -> int:
    """The agent has seen everything up to `command_id`. Returns commands newly acknowledged."""
    known = await db.scalar(
        select(Command.id).where(Command.id == command_id, Command.agent_id == agent.id)
    )
    if known is None:
        return 0
    rows = list(
        await db.execute(
            update(Command)
            .where(
                Command.agent_id == agent.id,
                Command.acknowledged_at.is_(None),
                Command.id <= command_id,
            )
            .values(acknowledged_at=now)
            .returning(Command.id, Command.incident_id)
        )
    )
    incidents = sorted({incident for _, incident in rows if incident is not None})
    for incident_id in incidents:
        await add_event(
            db, incident_id, kind="action", message="Agent confirmed", actor_type="agent", now=now
        )
    if rows:
        await notify_changes(db, agent.workspace_id, [agent.id], [], incident_ids=incidents)
    return len(rows)
