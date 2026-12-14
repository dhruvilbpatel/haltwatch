"""Sign-in endpoints for people using the dashboard."""

import uuid
from datetime import timedelta
from typing import cast

import structlog
from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from haltwatch_server.api.deps import AppSettings, DbSession, client_ip
from haltwatch_server.audit import record
from haltwatch_server.auth.deps import AuthUser
from haltwatch_server.auth.emails import normalize_email
from haltwatch_server.auth.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    hash_password,
    verify_password,
)
from haltwatch_server.auth.ratelimit import LoginRateLimiter, OncePerWindow
from haltwatch_server.auth.sessions import (
    COOKIE_NAME,
    create_session,
    delete_other_sessions,
    delete_session,
)
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import User
from haltwatch_server.db.scoped import list_workspaces_for_user
from haltwatch_server.errors import (
    ForbiddenError,
    InvalidInputError,
    RateLimitedError,
    UnauthorizedError,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = structlog.get_logger(__name__)


class LoginRequest(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    role: str
    must_change_password: bool


class MembershipOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    role: str


class MeOut(BaseModel):
    user: UserOut
    workspaces: list[MembershipOut]


def _too_many(limiter: LoginRateLimiter, key: str) -> RateLimitedError:
    wait = limiter.retry_after(key)
    return RateLimitedError(f"Too many attempts; try again in {wait} s", retry_after=wait)


@router.post("/login")
async def login(
    body: LoginRequest, request: Request, response: Response, db: DbSession, settings: AppSettings
) -> UserOut:
    limiter = cast(LoginRateLimiter, request.app.state.login_limiter)
    ip_limiter = cast(LoginRateLimiter, request.app.state.login_ip_limiter)
    audit_gate = cast(OncePerWindow, request.app.state.login_audit_gate)
    ip = client_ip(request)
    try:
        email = normalize_email(body.email)
    except ValueError:
        email = body.email.strip().lower()
    key = f"{email}|{ip}"
    ip_key = str(ip) if ip is not None else "unknown"
    if limiter.is_blocked(key):
        raise _too_many(limiter, key)
    if ip_limiter.is_blocked(ip_key):
        raise _too_many(ip_limiter, ip_key)

    user = await db.scalar(select(User).where(User.email == email))
    password_ok = verify_password(user.password_hash if user else None, body.password)
    if user is None or not password_ok or user.disabled_at is not None:
        limiter.record_failure(key)
        ip_limiter.record_failure(ip_key)
        if audit_gate.allow(key):
            await record(
                db,
                action="auth.login_failed",
                actor_type="system",
                organization_id=user.organization_id if user else None,
                target_type="user" if user else None,
                target_id=str(user.id) if user else None,
                ip=ip,
                details={"email": email},
            )
            await db.commit()
        else:
            log.info("login_failed_not_audited", ip=ip_key)  # never what was typed as the email
        raise UnauthorizedError("Wrong email or password")

    limiter.reset(key)
    now = utcnow()
    user.last_login_at = now
    _, token = await create_session(
        db,
        user_id=user.id,
        ttl=timedelta(hours=settings.session_ttl_hours),
        ip=ip,
        user_agent=request.headers.get("user-agent"),
        now=now,
    )
    await record(
        db,
        action="auth.login_succeeded",
        actor_type="user",
        actor_id=user.id,
        organization_id=user.organization_id,
        ip=ip,
    )
    await db.commit()
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=settings.session_ttl_hours * 3600,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    return UserOut.model_validate(user)


@router.post("/logout", status_code=204)
async def logout(current: AuthUser, request: Request, response: Response, db: DbSession) -> None:
    await delete_session(db, current.session.id)
    await record(
        db,
        action="auth.logout",
        actor_type="user",
        actor_id=current.user.id,
        organization_id=current.user.organization_id,
        ip=client_ip(request),
    )
    await db.commit()
    response.delete_cookie(COOKIE_NAME, path="/")


@router.get("/me")
async def me(current: AuthUser, db: DbSession) -> MeOut:
    accesses = await list_workspaces_for_user(db, current.user)
    return MeOut(
        user=UserOut.model_validate(current.user),
        workspaces=[
            MembershipOut(
                id=access.workspace.id,
                name=access.workspace.name,
                kind=access.workspace.kind,
                role=access.role,
            )
            for access in accesses
        ],
    )


@router.post("/password", status_code=204)
async def change_password(
    body: PasswordChangeRequest, current: AuthUser, request: Request, db: DbSession
) -> None:
    limiter = cast(LoginRateLimiter, request.app.state.password_limiter)
    key = str(current.user.id)
    if limiter.is_blocked(key):
        raise _too_many(limiter, key)
    if not verify_password(current.user.password_hash, body.current_password):
        limiter.record_failure(key)
        raise ForbiddenError("Current password is wrong")
    if body.new_password == body.current_password:
        raise InvalidInputError("The new password must be different from the current one")
    limiter.reset(key)
    current.user.password_hash = hash_password(body.new_password)
    current.user.password_changed_at = utcnow()
    current.user.must_change_password = False
    await delete_other_sessions(db, user_id=current.user.id, keep_session_id=current.session.id)
    await record(
        db,
        action="auth.password_changed",
        actor_type="user",
        actor_id=current.user.id,
        organization_id=current.user.organization_id,
        ip=client_ip(request),
    )
    await db.commit()
