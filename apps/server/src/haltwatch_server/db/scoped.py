"""Workspace-scoped data access. This is the only place the workspace filter is applied.

Every lookup also checks the caller's organization, as a second line of defense.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import (
    Agent,
    ApiKey,
    ApprovalRequest,
    Budget,
    Incident,
    ModelPrice,
    Run,
    Span,
    User,
    Workspace,
    WorkspaceMember,
)
from haltwatch_server.errors import ForbiddenError, NotFoundError


@dataclass(frozen=True)
class WorkspaceAccess:
    workspace: Workspace
    role: str

    @property
    def can_write(self) -> bool:
        return self.role == "owner"

    def require_write(self) -> None:
        if not self.can_write:
            raise ForbiddenError("Viewers can't change this workspace")


def _memberships(user: User) -> Select[Workspace, str]:
    return (
        select(Workspace, WorkspaceMember.role)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(
            WorkspaceMember.user_id == user.id,
            Workspace.organization_id == user.organization_id,
        )
    )


async def list_workspaces_for_user(
    db: AsyncSession, user: User, *, include_archived: bool = False
) -> list[WorkspaceAccess]:
    stmt = _memberships(user).order_by(Workspace.name)
    if not include_archived:
        stmt = stmt.where(Workspace.archived_at.is_(None))
    rows = (await db.execute(stmt)).all()
    return [WorkspaceAccess(workspace=workspace, role=role) for workspace, role in rows]


async def get_workspace_for_user(
    db: AsyncSession, user: User, workspace_id: uuid.UUID, *, include_archived: bool = False
) -> WorkspaceAccess:
    """The workspace if the user is a member of it; otherwise NotFoundError (never 403)."""
    stmt = _memberships(user).where(Workspace.id == workspace_id)
    if not include_archived:
        stmt = stmt.where(Workspace.archived_at.is_(None))
    row = (await db.execute(stmt)).first()
    if row is None:
        raise NotFoundError("Workspace not found")
    workspace, role = row
    return WorkspaceAccess(workspace=workspace, role=role)


def select_api_keys(access: WorkspaceAccess) -> Select[ApiKey]:
    return select(ApiKey).where(ApiKey.workspace_id == access.workspace.id)


async def get_api_key(db: AsyncSession, access: WorkspaceAccess, key_id: uuid.UUID) -> ApiKey:
    api_key = await db.scalar(select_api_keys(access).where(ApiKey.id == key_id))
    if api_key is None:
        raise NotFoundError("API key not found")
    return api_key


def select_agents(access: WorkspaceAccess) -> Select[Agent]:
    return select(Agent).where(Agent.workspace_id == access.workspace.id)


def select_runs(access: WorkspaceAccess) -> Select[Run]:
    return select(Run).where(Run.workspace_id == access.workspace.id)


def select_spans(access: WorkspaceAccess) -> Select[Span]:
    return select(Span).where(Span.workspace_id == access.workspace.id)


def select_model_prices(access: WorkspaceAccess) -> Select[ModelPrice]:
    """Global prices plus this workspace's overrides."""
    return select(ModelPrice).where(
        or_(ModelPrice.workspace_id.is_(None), ModelPrice.workspace_id == access.workspace.id)
    )


async def get_agent(db: AsyncSession, access: WorkspaceAccess, agent_id: uuid.UUID) -> Agent:
    agent = await db.scalar(select_agents(access).where(Agent.id == agent_id))
    if agent is None:
        raise NotFoundError("Agent not found")
    return agent


async def get_run(db: AsyncSession, access: WorkspaceAccess, run_id: uuid.UUID) -> Run:
    run = await db.scalar(select_runs(access).where(Run.id == run_id))
    if run is None:
        raise NotFoundError("Run not found")
    return run


def select_workspace_members(access: WorkspaceAccess) -> Select[User, str]:
    """The workspace's members and their roles, people from its organization only."""
    return (
        select(User, WorkspaceMember.role)
        .join(WorkspaceMember, WorkspaceMember.user_id == User.id)
        .where(
            WorkspaceMember.workspace_id == access.workspace.id,
            User.organization_id == access.workspace.organization_id,
        )
        .order_by(User.email)
    )


def select_budgets(access: WorkspaceAccess) -> Select[Budget]:
    return select(Budget).where(Budget.workspace_id == access.workspace.id)


async def get_budget(db: AsyncSession, access: WorkspaceAccess, budget_id: uuid.UUID) -> Budget:
    budget = await db.scalar(select_budgets(access).where(Budget.id == budget_id))
    if budget is None:
        raise NotFoundError("Budget not found")
    return budget


def select_incidents(access: WorkspaceAccess) -> Select[Incident]:
    return select(Incident).where(Incident.workspace_id == access.workspace.id)


async def get_incident(
    db: AsyncSession, access: WorkspaceAccess, incident_id: uuid.UUID
) -> Incident:
    incident = await db.scalar(select_incidents(access).where(Incident.id == incident_id))
    if incident is None:
        raise NotFoundError("Incident not found")
    return incident


def select_approvals(access: WorkspaceAccess) -> Select[ApprovalRequest]:
    return select(ApprovalRequest).where(ApprovalRequest.workspace_id == access.workspace.id)


async def get_approval(
    db: AsyncSession, access: WorkspaceAccess, approval_id: uuid.UUID
) -> ApprovalRequest:
    request = await db.scalar(select_approvals(access).where(ApprovalRequest.id == approval_id))
    if request is None:
        raise NotFoundError("Approval request not found")
    return request
