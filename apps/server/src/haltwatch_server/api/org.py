"""Organization endpoints for organization owners: people and workspace roles."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError

from haltwatch_server import team
from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.auth.deps import AuthUser, CurrentUser
from haltwatch_server.errors import ConflictError, ForbiddenError

router = APIRouter(prefix="/api/org", tags=["org"])


def require_org_owner(current: AuthUser) -> CurrentUser:
    if current.user.role != "owner":
        raise ForbiddenError("Only organization owners can manage people")
    return current


OrgOwner = Annotated[CurrentUser, Depends(require_org_owner)]


class UserWorkspaceOut(BaseModel):
    workspace_id: uuid.UUID
    name: str
    role: str


class OrgUserOut(BaseModel):
    id: uuid.UUID
    email: str
    role: str
    disabled_at: datetime | None
    last_login_at: datetime | None
    created_at: datetime
    must_change_password: bool
    workspaces: list[UserWorkspaceOut]

    @classmethod
    def from_view(cls, view: team.OrgUserView) -> "OrgUserOut":
        user = view.user
        return cls(
            id=user.id,
            email=user.email,
            role=user.role,
            disabled_at=user.disabled_at,
            last_login_at=user.last_login_at,
            created_at=user.created_at,
            must_change_password=user.must_change_password,
            workspaces=[
                UserWorkspaceOut(workspace_id=w.workspace_id, name=w.name, role=w.role)
                for w in view.workspaces
            ],
        )


class OrgUserCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(max_length=320)
    role: Literal["owner", "member"] = "member"


class OrgUserCreated(BaseModel):
    user: OrgUserOut
    temporary_password: str


class OrgWorkspaceOut(BaseModel):
    id: uuid.UUID
    name: str


@router.get("/users")
async def list_users(current: OrgOwner, db: DbSession) -> list[OrgUserOut]:
    views = await team.list_org_users(db, current.user.organization_id)
    return [OrgUserOut.from_view(view) for view in views]


@router.post("/users", status_code=201)
async def add_user(
    body: OrgUserCreate, current: OrgOwner, request: Request, db: DbSession
) -> OrgUserCreated:
    try:
        user, temporary = await team.add_user(
            db, actor=current.user, email=body.email, role=body.role, ip=client_ip(request)
        )
        await db.commit()
    except IntegrityError as exc:  # another request took the email at the same moment
        await db.rollback()
        raise ConflictError(team.EMAIL_IN_USE) from exc
    view = team.OrgUserView(user=user, workspaces=[])
    return OrgUserCreated(user=OrgUserOut.from_view(view), temporary_password=temporary)


@router.get("/workspaces")
async def list_workspaces(current: OrgOwner, db: DbSession) -> list[OrgWorkspaceOut]:
    workspaces = await team.list_org_workspaces(db, current.user.organization_id)
    return [OrgWorkspaceOut(id=w.id, name=w.name) for w in workspaces]


class WorkspaceRoleSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["owner", "viewer"]


class TemporaryPasswordOut(BaseModel):
    temporary_password: str


async def _user_out(db: DbSession, organization_id: uuid.UUID, user_id: uuid.UUID) -> OrgUserOut:
    views = await team.list_org_users(db, organization_id)
    view = next(v for v in views if v.user.id == user_id)
    return OrgUserOut.from_view(view)


@router.put("/users/{user_id}/workspaces/{workspace_id}", status_code=204)
async def set_workspace_role(
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    body: WorkspaceRoleSet,
    current: OrgOwner,
    request: Request,
    db: DbSession,
) -> Response:
    await team.set_workspace_role(
        db,
        actor=current.user,
        user_id=user_id,
        workspace_id=workspace_id,
        role=body.role,
        ip=client_ip(request),
    )
    await db.commit()
    return Response(status_code=204)


@router.delete("/users/{user_id}/workspaces/{workspace_id}", status_code=204)
async def remove_from_workspace(
    user_id: uuid.UUID, workspace_id: uuid.UUID, current: OrgOwner, request: Request, db: DbSession
) -> Response:
    await team.remove_from_workspace(
        db, actor=current.user, user_id=user_id, workspace_id=workspace_id, ip=client_ip(request)
    )
    await db.commit()
    return Response(status_code=204)


@router.post("/users/{user_id}/reset-password")
async def reset_password(
    user_id: uuid.UUID, current: OrgOwner, request: Request, db: DbSession
) -> TemporaryPasswordOut:
    temporary = await team.reset_password(
        db, actor=current.user, user_id=user_id, ip=client_ip(request)
    )
    await db.commit()
    return TemporaryPasswordOut(temporary_password=temporary)


@router.post("/users/{user_id}/disable")
async def disable_user(
    user_id: uuid.UUID, current: OrgOwner, request: Request, db: DbSession
) -> OrgUserOut:
    await team.set_disabled(
        db, actor=current.user, user_id=user_id, disabled=True, ip=client_ip(request)
    )
    await db.commit()
    return await _user_out(db, current.user.organization_id, user_id)


@router.post("/users/{user_id}/enable")
async def enable_user(
    user_id: uuid.UUID, current: OrgOwner, request: Request, db: DbSession
) -> OrgUserOut:
    await team.set_disabled(
        db, actor=current.user, user_id=user_id, disabled=False, ip=client_ip(request)
    )
    await db.commit()
    return await _user_out(db, current.user.organization_id, user_id)
