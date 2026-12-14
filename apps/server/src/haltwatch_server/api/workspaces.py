"""Workspace endpoints. Every lookup goes through db.scoped."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.channels import bot_status
from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.api.schemas import Name
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Budget, User, Workspace, WorkspaceMember
from haltwatch_server.db.scoped import (
    WorkspaceAccess,
    get_workspace_for_user,
    list_workspaces_for_user,
    select_workspace_members,
)
from haltwatch_server.errors import ConflictError, ForbiddenError
from haltwatch_server.fx.rates import effective_rate, market_rate
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.notify.eligibility import owners_linked
from haltwatch_server.policy.leases import default_lease_cap

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


def _known_time_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown time zone: {value}") from exc
    return value


Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
TimeZone = Annotated[str, AfterValidator(_known_time_zone)]
Kind = Literal["internal", "client"]
PositiveRate = Annotated[Decimal, Field(gt=0, le=Decimal("1000000000"), decimal_places=8)]
LeaseCap = Annotated[Decimal, Field(gt=0, le=Decimal("999999999999.99"), decimal_places=2)]
DeadAfter = Annotated[int, Field(ge=30, le=86400)]
StuckAfter = Annotated[int, Field(ge=1, le=1440)]
LoopDefault = Annotated[int, Field(ge=2, le=100)]
HEALTH_DEFAULTS = frozenset({"dead_after_s", "stuck_after_min", "loop_threshold"})
NULLABLE_FIELDS = frozenset({"fx_override_per_usd", "lease_cap"})


class WorkspaceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    kind: Kind = "internal"
    currency: Currency = "INR"
    time_zone: TimeZone = "Asia/Kolkata"
    settings: dict[str, Any] = Field(default_factory=dict)


class WorkspaceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    kind: Kind | None = None
    currency: Currency | None = None
    time_zone: TimeZone | None = None
    settings: dict[str, Any] | None = None
    fx_override_per_usd: PositiveRate | None = None
    lease_cap: LeaseCap | None = None
    dead_after_s: DeadAfter | None = None
    stuck_after_min: StuckAfter | None = None
    loop_threshold: LoopDefault | None = None


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    kind: str
    currency: str
    time_zone: str
    settings: dict[str, Any]
    archived_at: datetime | None
    created_at: datetime
    role: str
    fx_override_per_usd: Decimal | None
    lease_cap: Decimal | None
    dead_after_s: int
    stuck_after_min: int
    loop_threshold: int

    @classmethod
    def from_access(cls, access: WorkspaceAccess) -> "WorkspaceOut":
        ws = access.workspace
        return cls(
            id=ws.id,
            organization_id=ws.organization_id,
            name=ws.name,
            kind=ws.kind,
            currency=ws.currency,
            time_zone=ws.time_zone,
            settings=ws.settings,
            archived_at=ws.archived_at,
            created_at=ws.created_at,
            role=access.role,
            fx_override_per_usd=ws.fx_override_per_usd,
            lease_cap=ws.lease_cap,
            dead_after_s=ws.dead_after_s,
            stuck_after_min=ws.stuck_after_min,
            loop_threshold=ws.loop_threshold,
        )


class FxOut(BaseModel):
    currency: str
    rate_per_usd: Decimal | None
    source: str | None
    fetched_at: datetime | None
    stale: bool
    lease_cap: Decimal | None
    default_lease_cap: Decimal | None
    has_budgets: bool


class WorkspaceMemberOut(BaseModel):
    user_id: uuid.UUID
    email: str
    role: str
    disabled: bool


async def _ensure_name_free(db: AsyncSession, organization_id: uuid.UUID, name: str) -> None:
    taken = await db.scalar(
        select(Workspace.id).where(
            Workspace.organization_id == organization_id, Workspace.name == name
        )
    )
    if taken is not None:
        raise ConflictError(f"A workspace named {name!r} already exists")


async def _has_budgets(db: AsyncSession, workspace_id: uuid.UUID) -> bool:
    return (
        await db.scalar(select(Budget.id).where(Budget.workspace_id == workspace_id).limit(1))
    ) is not None


@router.get("")
async def list_workspaces(
    current: AuthUser, db: DbSession, include_archived: bool = False
) -> list[WorkspaceOut]:
    accesses = await list_workspaces_for_user(db, current.user, include_archived=include_archived)
    return [WorkspaceOut.from_access(access) for access in accesses]


@router.post("", status_code=201)
async def create_workspace(
    body: WorkspaceCreate, current: AuthUser, request: Request, db: DbSession
) -> WorkspaceOut:
    user = current.user
    if user.role != "owner":
        raise ForbiddenError("Only the organization owner can create workspaces")
    await _ensure_name_free(db, user.organization_id, body.name)
    workspace = Workspace(organization_id=user.organization_id, **body.model_dump())
    db.add(workspace)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role="owner"))
    await record(
        db,
        action="workspace.created",
        actor_type="user",
        actor_id=user.id,
        organization_id=user.organization_id,
        workspace_id=workspace.id,
        target_type="workspace",
        target_id=str(workspace.id),
        ip=client_ip(request),
        details=body.model_dump(),
    )
    await db.commit()
    return WorkspaceOut.from_access(WorkspaceAccess(workspace=workspace, role="owner"))


@router.get("/{workspace_id}")
async def get_workspace(workspace_id: uuid.UUID, current: AuthUser, db: DbSession) -> WorkspaceOut:
    return WorkspaceOut.from_access(await get_workspace_for_user(db, current.user, workspace_id))


@router.get("/{workspace_id}/fx")
async def get_fx(workspace_id: uuid.UUID, current: AuthUser, db: DbSession) -> FxOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    workspace = access.workspace
    rate = await effective_rate(db, workspace)
    return FxOut(
        currency=workspace.currency,
        rate_per_usd=rate.per_usd if rate else None,
        source=rate.source if rate else None,
        fetched_at=rate.fetched_at if rate else None,
        stale=rate.stale(utcnow()) if rate else False,
        lease_cap=workspace.lease_cap,
        default_lease_cap=await default_lease_cap(db, rate) if rate else None,
        has_budgets=await _has_budgets(db, workspace.id),
    )


@router.patch("/{workspace_id}")
async def update_workspace(
    workspace_id: uuid.UUID,
    body: WorkspaceUpdate,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> WorkspaceOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    workspace = access.workspace
    dumped = body.model_dump(exclude_unset=True)
    if dumped.get("lease_cap") is not None:
        dumped["lease_cap"] = dumped["lease_cap"].quantize(Decimal("0.01"))
    if dumped.get("fx_override_per_usd") is not None:
        dumped["fx_override_per_usd"] = dumped["fx_override_per_usd"].quantize(
            Decimal("0.00000001")
        )
    requested = {k: v for k, v in dumped.items() if v is not None or k in NULLABLE_FIELDS}
    changed = {k: v for k, v in requested.items() if getattr(workspace, k) != v}
    if "currency" in changed:
        # The override and the cap are amounts in the old currency: clear them unless this
        # request sets new ones.
        for field in ("fx_override_per_usd", "lease_cap"):
            if field not in requested and getattr(workspace, field) is not None:
                changed[field] = None
    if "name" in changed:
        await _ensure_name_free(db, workspace.organization_id, changed["name"])
    if "currency" in changed and await _has_budgets(db, workspace.id):
        raise ConflictError("Delete this workspace's budgets before changing its currency")
    if (
        "fx_override_per_usd" in changed
        and changed["fx_override_per_usd"] is None
        and await _has_budgets(db, workspace.id)
        and await market_rate(db, workspace.currency) is None
    ):
        raise ConflictError(
            f"Budgets need an exchange rate and Haltwatch has none for {workspace.currency}"
        )
    if changed:
        for field, value in changed.items():
            setattr(workspace, field, value)
        await record(
            db,
            action="workspace.updated",
            actor_type="user",
            actor_id=current.user.id,
            organization_id=workspace.organization_id,
            workspace_id=workspace.id,
            target_type="workspace",
            target_id=str(workspace.id),
            ip=client_ip(request),
            details={
                "changed": {k: str(v) if isinstance(v, Decimal) else v for k, v in changed.items()}
            },
        )
        if HEALTH_DEFAULTS & changed.keys():
            # Effective health settings changed for every agent that uses the defaults.
            agent_ids = list(
                await db.scalars(select(Agent.id).where(Agent.workspace_id == workspace.id))
            )
            await notify_changes(db, workspace.id, agent_ids, [])
        await db.commit()
    return WorkspaceOut.from_access(access)


@router.post("/{workspace_id}/archive")
async def archive_workspace(
    workspace_id: uuid.UUID, current: AuthUser, request: Request, db: DbSession
) -> WorkspaceOut:
    access = await get_workspace_for_user(db, current.user, workspace_id, include_archived=True)
    access.require_write()
    workspace = access.workspace
    if workspace.archived_at is None:
        workspace.archived_at = utcnow()
        await record(
            db,
            action="workspace.archived",
            actor_type="user",
            actor_id=current.user.id,
            organization_id=workspace.organization_id,
            workspace_id=workspace.id,
            target_type="workspace",
            target_id=str(workspace.id),
            ip=client_ip(request),
        )
        await db.commit()
    return WorkspaceOut.from_access(access)


@router.get("/{workspace_id}/members")
async def list_workspace_members(
    workspace_id: uuid.UUID, current: AuthUser, db: DbSession
) -> list[WorkspaceMemberOut]:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    rows = await db.execute(select_workspace_members(access))
    return [
        WorkspaceMemberOut(
            user_id=user.id, email=user.email, role=role, disabled=user.disabled_at is not None
        )
        for user, role in rows
    ]


class AlertingOut(BaseModel):
    owners_total: int
    owners_linked: int
    bot_state: str
    bot_responding: bool


@router.get("/{workspace_id}/alerting")
async def alerting(workspace_id: uuid.UUID, current: AuthUser, db: DbSession) -> AlertingOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    owners_total = await db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == access.workspace.id,
            WorkspaceMember.role == "owner",
            User.disabled_at.is_(None),
        )
    )
    bot = await bot_status(db, utcnow())
    return AlertingOut(
        owners_total=int(owners_total or 0),
        owners_linked=await owners_linked(db, access.workspace.id),
        bot_state=bot.state,
        bot_responding=bot.responding,
    )
