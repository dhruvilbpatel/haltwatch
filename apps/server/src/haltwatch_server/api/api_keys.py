"""Managing a workspace's API keys from the dashboard."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict

from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.api.schemas import Name
from haltwatch_server.audit import record
from haltwatch_server.auth.api_keys import generate_api_key
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ApiKey
from haltwatch_server.db.scoped import get_api_key, get_workspace_for_user, select_api_keys

router = APIRouter(prefix="/api/workspaces/{workspace_id}/api-keys", tags=["api-keys"])


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name


class ApiKeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyOut):
    key: str


@router.get("")
async def list_api_keys(
    workspace_id: uuid.UUID, current: AuthUser, db: DbSession
) -> list[ApiKeyOut]:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    keys = await db.scalars(select_api_keys(access).order_by(ApiKey.created_at.desc()))
    return [ApiKeyOut.model_validate(key) for key in keys]


@router.post("", status_code=201)
async def create_api_key(
    workspace_id: uuid.UUID, body: ApiKeyCreate, current: AuthUser, request: Request, db: DbSession
) -> ApiKeyCreated:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    new = generate_api_key()
    api_key = ApiKey(
        workspace_id=access.workspace.id,
        name=body.name,
        prefix=new.prefix,
        key_hash=new.key_hash,
        created_by=current.user.id,
    )
    db.add(api_key)
    await db.flush()
    await record(
        db,
        action="api_key.created",
        actor_type="user",
        actor_id=current.user.id,
        organization_id=access.workspace.organization_id,
        workspace_id=access.workspace.id,
        target_type="api_key",
        target_id=str(api_key.id),
        ip=client_ip(request),
        details={"prefix": new.prefix, "name": body.name},
    )
    await db.commit()
    return ApiKeyCreated(**ApiKeyOut.model_validate(api_key).model_dump(), key=new.full_key)


@router.post("/{key_id}/revoke")
async def revoke_api_key(
    workspace_id: uuid.UUID, key_id: uuid.UUID, current: AuthUser, request: Request, db: DbSession
) -> ApiKeyOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    api_key = await get_api_key(db, access, key_id)
    if api_key.revoked_at is None:
        api_key.revoked_at = utcnow()
        api_key.revoked_by = current.user.id
        await record(
            db,
            action="api_key.revoked",
            actor_type="user",
            actor_id=current.user.id,
            organization_id=access.workspace.organization_id,
            workspace_id=access.workspace.id,
            target_type="api_key",
            target_id=str(api_key.id),
            ip=client_ip(request),
            details={"prefix": api_key.prefix, "name": api_key.name},
        )
        await db.commit()
    return ApiKeyOut.model_validate(api_key)
