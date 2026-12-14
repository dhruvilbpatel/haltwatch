"""Creating an organization with its owner and first workspace."""

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.auth.emails import normalize_email
from haltwatch_server.auth.passwords import MAX_PASSWORD_LENGTH, MIN_PASSWORD_LENGTH, hash_password
from haltwatch_server.db.models import Organization, User, Workspace, WorkspaceMember


class OnboardingError(Exception):
    """The organization couldn't be created; the message says why."""


@dataclass(frozen=True)
class CreatedOrg:
    organization_id: uuid.UUID
    owner_id: uuid.UUID
    workspace_id: uuid.UUID
    owner_email: str


async def create_org(
    db: AsyncSession,
    *,
    name: str,
    owner_email: str,
    workspace_name: str,
    password: str,
    audit_details: dict[str, Any] | None = None,
) -> CreatedOrg:
    name = name.strip()
    workspace_name = workspace_name.strip()
    if not name or not workspace_name:
        raise OnboardingError("Organization and workspace names can't be empty")
    try:
        email = normalize_email(owner_email)
    except ValueError as exc:
        raise OnboardingError(f"Invalid email: {exc}") from exc
    if len(password) < MIN_PASSWORD_LENGTH:
        raise OnboardingError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise OnboardingError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters")
    if await db.scalar(select(User.id).where(User.email == email)):
        raise OnboardingError(f"A user with email {email} already exists")
    if await db.scalar(select(Organization.id).where(Organization.name == name)):
        raise OnboardingError(f"An organization named {name!r} already exists")

    org = Organization(name=name)
    db.add(org)
    await db.flush()
    owner = User(
        organization_id=org.id, email=email, password_hash=hash_password(password), role="owner"
    )
    workspace = Workspace(organization_id=org.id, name=workspace_name, kind="internal")
    db.add_all([owner, workspace])
    await db.flush()
    db.add(WorkspaceMember(workspace_id=workspace.id, user_id=owner.id, role="owner"))
    await record(
        db,
        action="organization.created",
        actor_type="system",
        organization_id=org.id,
        workspace_id=workspace.id,
        target_type="organization",
        target_id=str(org.id),
        details={
            "name": name,
            "owner_email": email,
            "workspace": workspace_name,
            **(audit_details or {}),
        },
    )
    await db.commit()
    return CreatedOrg(
        organization_id=org.id, owner_id=owner.id, workspace_id=workspace.id, owner_email=email
    )
