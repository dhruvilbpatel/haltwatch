"""Team members: organization owners add people, set workspace roles, reset passwords and
disable accounts. Every change is audited. Nothing here deletes a user or commits: the
caller commits, so a change and its audit entry land together.
"""

import secrets
import string
import uuid
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.auth.emails import normalize_email
from haltwatch_server.auth.passwords import hash_password
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import User, UserSession, Workspace, WorkspaceMember
from haltwatch_server.db.models.base import IPAddress
from haltwatch_server.errors import ConflictError, InvalidInputError, NotFoundError

ALPHABET = string.ascii_letters + string.digits
TEMPORARY_PASSWORD_LENGTH = 20
EMAIL_IN_USE = "This email is already in use"


@dataclass(frozen=True)
class MemberWorkspace:
    workspace_id: uuid.UUID
    name: str
    role: str


@dataclass(frozen=True)
class OrgUserView:
    user: User
    workspaces: list[MemberWorkspace]


def generate_temporary_password() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(TEMPORARY_PASSWORD_LENGTH))


async def list_org_users(db: AsyncSession, organization_id: uuid.UUID) -> list[OrgUserView]:
    users = list(
        await db.scalars(
            select(User).where(User.organization_id == organization_id).order_by(User.email)
        )
    )
    rows = await db.execute(
        select(WorkspaceMember.user_id, Workspace.id, Workspace.name, WorkspaceMember.role)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(Workspace.organization_id == organization_id, Workspace.archived_at.is_(None))
        .order_by(Workspace.name)
    )
    by_user: dict[uuid.UUID, list[MemberWorkspace]] = defaultdict(list)
    for user_id, workspace_id, name, role in rows:
        by_user[user_id].append(MemberWorkspace(workspace_id=workspace_id, name=name, role=role))
    return [OrgUserView(user=user, workspaces=by_user.get(user.id, [])) for user in users]


async def list_org_workspaces(db: AsyncSession, organization_id: uuid.UUID) -> list[Workspace]:
    return list(
        await db.scalars(
            select(Workspace)
            .where(Workspace.organization_id == organization_id, Workspace.archived_at.is_(None))
            .order_by(Workspace.name)
        )
    )


async def get_org_user(db: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID) -> User:
    user = await db.scalar(
        select(User).where(User.id == user_id, User.organization_id == organization_id)
    )
    if user is None:
        raise NotFoundError("User not found")
    return user


async def get_org_workspace(
    db: AsyncSession, organization_id: uuid.UUID, workspace_id: uuid.UUID
) -> Workspace:
    workspace = await db.scalar(
        select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.organization_id == organization_id,
            Workspace.archived_at.is_(None),
        )
    )
    if workspace is None:
        raise NotFoundError("Workspace not found")
    return workspace


async def add_user(
    db: AsyncSession, *, actor: User, email: str, role: str, ip: IPAddress | None
) -> tuple[User, str]:
    """Create a person in the actor's organization with a one-time temporary password."""
    try:
        normalized = normalize_email(email)
    except ValueError as exc:
        raise InvalidInputError(f"Invalid email: {exc}") from exc
    if await db.scalar(select(User.id).where(User.email == normalized)) is not None:
        raise ConflictError(EMAIL_IN_USE)
    temporary = generate_temporary_password()
    user = User(
        organization_id=actor.organization_id,
        email=normalized,
        password_hash=hash_password(temporary),
        role=role,
        must_change_password=True,
    )
    db.add(user)
    await db.flush()
    await record(
        db,
        action="user.created",
        actor_type="user",
        actor_id=actor.id,
        organization_id=actor.organization_id,
        target_type="user",
        target_id=str(user.id),
        ip=ip,
        details={"email": normalized, "role": role},
    )
    return user, temporary


SELF_ACTION = "You can't change your own account here"
LAST_ORG_OWNER = "The organization needs at least one enabled owner"


def _refuse_self(actor: User, user_id: uuid.UUID) -> None:
    if actor.id == user_id:
        raise ConflictError(SELF_ACTION)


async def _lock_org_users(db: AsyncSession, organization_id: uuid.UUID) -> None:
    """Serialize changes to one organization's people, so two owners acting at once can't
    both pass the last-owner checks."""
    await db.execute(
        select(User.id)
        .where(User.organization_id == organization_id)
        .order_by(User.id)
        .with_for_update()
    )


async def _other_enabled_org_owners(
    db: AsyncSession, organization_id: uuid.UUID, user_id: uuid.UUID
) -> int:
    count = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.organization_id == organization_id,
            User.role == "owner",
            User.disabled_at.is_(None),
            User.id != user_id,
        )
    )
    return int(count or 0)


async def _ensure_workspace_keeps_an_owner(
    db: AsyncSession, workspace: Workspace, user_id: uuid.UUID
) -> None:
    others = await db.scalar(
        select(func.count())
        .select_from(WorkspaceMember)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == workspace.id,
            WorkspaceMember.role == "owner",
            WorkspaceMember.user_id != user_id,
            User.disabled_at.is_(None),
        )
    )
    if not others:
        raise ConflictError(f"{workspace.name!r} needs at least one owner")


async def _sign_out_everywhere(db: AsyncSession, user_id: uuid.UUID) -> None:
    await db.execute(delete(UserSession).where(UserSession.user_id == user_id))


async def set_workspace_role(
    db: AsyncSession,
    *,
    actor: User,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    role: str,
    ip: IPAddress | None,
) -> None:
    await _lock_org_users(db, actor.organization_id)
    user = await get_org_user(db, actor.organization_id, user_id)
    workspace = await get_org_workspace(db, actor.organization_id, workspace_id)
    membership = await db.get(WorkspaceMember, (workspace.id, user.id))
    previous = membership.role if membership is not None else None
    if previous == role:
        return
    if previous == "owner":
        # Adding or promoting yourself is fine; demoting yourself is not.
        _refuse_self(actor, user_id)
        await _ensure_workspace_keeps_an_owner(db, workspace, user.id)
    if membership is None:
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=role))
    else:
        membership.role = role
    await record(
        db,
        action="member.role_set",
        actor_type="user",
        actor_id=actor.id,
        organization_id=actor.organization_id,
        workspace_id=workspace.id,
        target_type="user",
        target_id=str(user.id),
        ip=ip,
        details={"email": user.email, "role": role, "previous": previous},
    )


async def remove_from_workspace(
    db: AsyncSession,
    *,
    actor: User,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    ip: IPAddress | None,
) -> None:
    _refuse_self(actor, user_id)
    await _lock_org_users(db, actor.organization_id)
    user = await get_org_user(db, actor.organization_id, user_id)
    workspace = await get_org_workspace(db, actor.organization_id, workspace_id)
    membership = await db.get(WorkspaceMember, (workspace.id, user.id))
    if membership is None:
        raise NotFoundError("Membership not found")
    if membership.role == "owner":
        await _ensure_workspace_keeps_an_owner(db, workspace, user.id)
    await db.delete(membership)
    await record(
        db,
        action="member.removed",
        actor_type="user",
        actor_id=actor.id,
        organization_id=actor.organization_id,
        workspace_id=workspace.id,
        target_type="user",
        target_id=str(user.id),
        ip=ip,
        details={"email": user.email, "role": membership.role},
    )


async def reset_password(
    db: AsyncSession, *, actor: User, user_id: uuid.UUID, ip: IPAddress | None
) -> str:
    _refuse_self(actor, user_id)
    user = await get_org_user(db, actor.organization_id, user_id)
    temporary = generate_temporary_password()
    user.password_hash = hash_password(temporary)
    user.password_changed_at = utcnow()
    user.must_change_password = True
    await _sign_out_everywhere(db, user.id)
    await record(
        db,
        action="user.password_reset",
        actor_type="user",
        actor_id=actor.id,
        organization_id=actor.organization_id,
        target_type="user",
        target_id=str(user.id),
        ip=ip,
        details={"email": user.email},
    )
    return temporary


async def set_disabled(
    db: AsyncSession, *, actor: User, user_id: uuid.UUID, disabled: bool, ip: IPAddress | None
) -> User:
    _refuse_self(actor, user_id)
    await _lock_org_users(db, actor.organization_id)
    user = await get_org_user(db, actor.organization_id, user_id)
    await db.refresh(user)  # the lock may have waited for another change to this user
    if (user.disabled_at is not None) == disabled:
        return user
    if disabled:
        if user.role == "owner" and not await _other_enabled_org_owners(
            db, actor.organization_id, user.id
        ):
            raise ConflictError(LAST_ORG_OWNER)
        owned = await db.scalars(
            select(Workspace)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(
                WorkspaceMember.user_id == user.id,
                WorkspaceMember.role == "owner",
                Workspace.archived_at.is_(None),
            )
            .order_by(Workspace.name)
        )
        for workspace in owned:
            await _ensure_workspace_keeps_an_owner(db, workspace, user.id)
        user.disabled_at = utcnow()
        await _sign_out_everywhere(db, user.id)
    else:
        user.disabled_at = None
    await record(
        db,
        action="user.disabled" if disabled else "user.enabled",
        actor_type="user",
        actor_id=actor.id,
        organization_id=actor.organization_id,
        target_type="user",
        target_id=str(user.id),
        ip=ip,
        details={"email": user.email},
    )
    return user
