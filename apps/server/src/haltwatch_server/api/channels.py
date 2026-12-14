"""The signed-in user's channels and alert preferences."""

import uuid
from datetime import datetime, timedelta
from typing import Literal, cast

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.api.deps import DbSession, client_ip
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    AlertPreference,
    ChannelStatus,
    NotificationChannel,
    User,
)
from haltwatch_server.db.models.notify import DEFAULT_MUTED, PREFERENCE_KEYS
from haltwatch_server.db.scoped import get_workspace_for_user, list_workspaces_for_user
from haltwatch_server.errors import ConflictError, NotFoundError, RateLimitedError
from haltwatch_server.notify import linking
from haltwatch_server.notify.alerts import queue_message, skip_pending
from haltwatch_server.notify.channel import Message
from haltwatch_server.ratelimit.bucket import TokenBucketLimiter

router = APIRouter(prefix="/api/me", tags=["channels"])
RESPONDING_WITHIN = timedelta(minutes=2)
PreferenceKey = Literal[
    "budget_exceeded",
    "budget_soft",
    "agent_dead",
    "run_stuck",
    "schedule_missed",
    "loop_detected",
    "other",
]
TYPE_LABELS = {
    "budget_exceeded": "Budget exceeded",
    "budget_soft": "Budget soft alert",
    "agent_dead": "Agent dead",
    "run_stuck": "Run stuck",
    "schedule_missed": "Schedule missed",
    "loop_detected": "Loop detected",
    "other": "Other",
}


class ChannelOut(BaseModel):
    id: uuid.UUID
    type: str
    label: str | None
    verified_at: datetime | None
    enabled: bool
    delivery_error: str | None
    delivery_error_at: datetime | None


class BotOut(BaseModel):
    state: str
    bot_username: str | None
    detail: str | None
    last_poll_at: datetime | None
    responding: bool


class ChannelsOut(BaseModel):
    channels: list[ChannelOut]
    bot: BotOut


class LinkCodeOut(BaseModel):
    code: str
    expires_at: datetime
    deep_link: str


class ChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class WorkspaceRef(BaseModel):
    id: uuid.UUID
    name: str


class PreferenceOut(BaseModel):
    workspace: WorkspaceRef
    role: str
    receives: bool
    enabled: bool
    muted_types: list[str]


class TypeOut(BaseModel):
    key: str
    label: str


class PreferencesOut(BaseModel):
    types: list[TypeOut]
    workspaces: list[PreferenceOut]


class PreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    muted_types: list[PreferenceKey]


def _channel_out(channel: NotificationChannel) -> ChannelOut:
    return ChannelOut(
        id=channel.id,
        type=channel.type,
        label=channel.label,
        verified_at=channel.verified_at,
        enabled=channel.enabled,
        delivery_error=channel.delivery_error,
        delivery_error_at=channel.delivery_error_at,
    )


async def bot_status(db: AsyncSession, now: datetime) -> BotOut:
    status = await db.get(ChannelStatus, "telegram")
    if status is None:
        return BotOut(
            state="off", bot_username=None, detail=None, last_poll_at=None, responding=False
        )
    responding = (
        status.state == "polling"
        and status.last_poll_at is not None
        and status.last_poll_at >= now - RESPONDING_WITHIN
    )
    return BotOut(
        state=status.state,
        bot_username=status.bot_username,
        detail=status.detail,
        last_poll_at=status.last_poll_at,
        responding=responding,
    )


def _limit(request: Request, name: str, user: User) -> None:
    limiter = cast(TokenBucketLimiter, getattr(request.app.state, name))
    wait = limiter.take(str(user.id))
    if wait > 0:
        raise RateLimitedError("Too many requests; try again later", retry_after=int(wait) + 1)


async def _own_channel(db: AsyncSession, user: User, channel_id: uuid.UUID) -> NotificationChannel:
    channel = await db.scalar(
        select(NotificationChannel).where(
            NotificationChannel.id == channel_id,
            NotificationChannel.user_id == user.id,
            NotificationChannel.unlinked_at.is_(None),
        )
    )
    if channel is None:
        raise NotFoundError("Channel not found")
    return channel


@router.get("/channels")
async def list_channels(current: AuthUser, db: DbSession) -> ChannelsOut:
    channels = await db.scalars(
        select(NotificationChannel)
        .where(
            NotificationChannel.user_id == current.user.id,
            NotificationChannel.unlinked_at.is_(None),
        )
        .order_by(NotificationChannel.id)
    )
    return ChannelsOut(
        channels=[_channel_out(c) for c in channels], bot=await bot_status(db, utcnow())
    )


@router.post("/channels/telegram/link-code", status_code=201)
async def link_code(current: AuthUser, request: Request, db: DbSession) -> LinkCodeOut:
    now = utcnow()
    bot = await bot_status(db, now)
    if not bot.responding or bot.bot_username is None:
        raise ConflictError("The Telegram bot isn't running, so it can't link chats right now")
    _limit(request, "link_code_limiter", current.user)
    code, expires = await linking.create_code(db, current.user, now)
    await db.commit()
    return LinkCodeOut(
        code=code, expires_at=expires, deep_link=f"https://t.me/{bot.bot_username}?start={code}"
    )


@router.patch("/channels/{channel_id}")
async def update_channel(
    channel_id: uuid.UUID, body: ChannelUpdate, current: AuthUser, request: Request, db: DbSession
) -> ChannelOut:
    channel = await _own_channel(db, current.user, channel_id)
    if channel.enabled != body.enabled:
        channel.enabled = body.enabled
        if not body.enabled:
            await skip_pending(db, channel.id)
        await record(
            db,
            action="channel.updated",
            actor_type="user",
            actor_id=current.user.id,
            organization_id=current.user.organization_id,
            target_type="notification_channel",
            target_id=str(channel.id),
            ip=client_ip(request),
            details={"enabled": body.enabled},
        )
        await db.commit()
    return _channel_out(channel)


@router.delete("/channels/{channel_id}", status_code=204)
async def delete_channel(
    channel_id: uuid.UUID, current: AuthUser, request: Request, db: DbSession
) -> Response:
    channel = await _own_channel(db, current.user, channel_id)
    await linking.unlink(db, channel, via="dashboard", now=utcnow(), ip=client_ip(request))
    await db.commit()
    return Response(status_code=204)


@router.post("/channels/{channel_id}/test", status_code=202)
async def test_message(
    channel_id: uuid.UUID, current: AuthUser, request: Request, db: DbSession
) -> dict[str, bool]:
    channel = await _own_channel(db, current.user, channel_id)
    now = utcnow()
    if not (await bot_status(db, now)).responding:
        raise ConflictError("The Telegram bot isn't running, so the test can't be sent")
    _limit(request, "test_message_limiter", current.user)
    msg = Message(
        title=f"Test message from Haltwatch for {current.user.email}",
        lines=("Alerts will arrive here.",),
    )
    await queue_message(db, channel, "test", msg, now)
    await record(
        db,
        action="channel.test_sent",
        actor_type="user",
        actor_id=current.user.id,
        organization_id=current.user.organization_id,
        target_type="notification_channel",
        target_id=str(channel.id),
        ip=client_ip(request),
    )
    await db.commit()
    return {"queued": True}


def _preference_out(
    name: str, ws_id: uuid.UUID, role: str, pref: AlertPreference | None
) -> PreferenceOut:
    return PreferenceOut(
        workspace=WorkspaceRef(id=ws_id, name=name),
        role=role,
        receives=role == "owner",
        enabled=pref.enabled if pref is not None else True,
        muted_types=list(pref.muted_types) if pref is not None else list(DEFAULT_MUTED),
    )


@router.get("/alert-preferences")
async def list_preferences(current: AuthUser, db: DbSession) -> PreferencesOut:
    accesses = await list_workspaces_for_user(db, current.user)
    prefs = {
        p.workspace_id: p
        for p in await db.scalars(
            select(AlertPreference).where(AlertPreference.user_id == current.user.id)
        )
    }
    return PreferencesOut(
        types=[TypeOut(key=k, label=TYPE_LABELS[k]) for k in PREFERENCE_KEYS],
        workspaces=[
            _preference_out(a.workspace.name, a.workspace.id, a.role, prefs.get(a.workspace.id))
            for a in accesses
        ],
    )


@router.put("/alert-preferences/{workspace_id}")
async def put_preference(
    workspace_id: uuid.UUID,
    body: PreferenceUpdate,
    current: AuthUser,
    request: Request,
    db: DbSession,
) -> PreferenceOut:
    access = await get_workspace_for_user(db, current.user, workspace_id)
    access.require_write()
    old = await db.get(AlertPreference, (current.user.id, workspace_id))
    before = (
        {"enabled": old.enabled, "muted_types": list(old.muted_types)} if old is not None else None
    )
    muted = sorted(set(body.muted_types), key=PREFERENCE_KEYS.index)
    values = {"enabled": body.enabled, "muted_types": muted, "updated_at": utcnow()}
    await db.execute(
        insert(AlertPreference)
        .values(user_id=current.user.id, workspace_id=workspace_id, **values)
        .on_conflict_do_update(index_elements=["user_id", "workspace_id"], set_=values)
    )
    await record(
        db,
        action="alert_preferences.updated",
        actor_type="user",
        actor_id=current.user.id,
        organization_id=access.workspace.organization_id,
        workspace_id=workspace_id,
        target_type="alert_preferences",
        target_id=str(workspace_id),
        ip=client_ip(request),
        details={"old": before, "new": {"enabled": body.enabled, "muted_types": muted}},
    )
    await db.commit()
    pref = await db.get(AlertPreference, (current.user.id, workspace_id), populate_existing=True)
    return _preference_out(access.workspace.name, workspace_id, access.role, pref)
