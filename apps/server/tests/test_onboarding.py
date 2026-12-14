import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.auth.passwords import verify_password
from haltwatch_server.cli import prompt_new_password
from haltwatch_server.db.models import AuditLog, Organization, User, Workspace, WorkspaceMember
from haltwatch_server.onboarding import OnboardingError, create_org

PASSWORD = "a long enough password"


async def test_creates_org_owner_workspace_membership_and_audit(db: AsyncSession) -> None:
    created = await create_org(
        db,
        name="Acme",
        owner_email="You@Example.com",
        workspace_name="Personal",
        password=PASSWORD,
    )
    org = await db.get_one(Organization, created.organization_id)
    user = await db.get_one(User, created.owner_id)
    workspace = await db.get_one(Workspace, created.workspace_id)
    member = await db.get_one(WorkspaceMember, (created.workspace_id, created.owner_id))

    assert org.name == "Acme"
    assert user.email == "you@example.com" == created.owner_email
    assert user.role == "owner"
    assert user.organization_id == org.id
    assert workspace.organization_id == org.id
    assert workspace.kind == "internal"
    assert workspace.currency == "INR"
    assert member.role == "owner"
    assert user.password_hash != PASSWORD
    assert verify_password(user.password_hash, PASSWORD)

    audit = (
        await db.execute(select(AuditLog).where(AuditLog.action == "organization.created"))
    ).scalar_one()
    assert audit.organization_id == org.id
    assert audit.actor_type == "system"


async def test_a_second_organization_can_be_created(db: AsyncSession) -> None:
    await create_org(
        db, name="A", owner_email="a@example.com", workspace_name="Main", password=PASSWORD
    )
    await create_org(
        db, name="B", owner_email="b@example.com", workspace_name="Main", password=PASSWORD
    )
    assert await db.scalar(select(func.count()).select_from(Organization)) == 2


async def test_refuses_duplicate_email_in_any_case(db: AsyncSession) -> None:
    await create_org(
        db, name="A", owner_email="a@example.com", workspace_name="Main", password=PASSWORD
    )
    with pytest.raises(OnboardingError, match="already exists"):
        await create_org(
            db, name="B", owner_email="A@EXAMPLE.COM", workspace_name="Main", password=PASSWORD
        )


async def test_refuses_duplicate_organization_name(db: AsyncSession) -> None:
    await create_org(
        db, name="A", owner_email="a@example.com", workspace_name="Main", password=PASSWORD
    )
    with pytest.raises(OnboardingError, match="already exists"):
        await create_org(
            db, name="A", owner_email="b@example.com", workspace_name="Main", password=PASSWORD
        )


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"password": "short"}, "at least 12"),
        ({"password": "x" * 1025}, "at most 1024"),
        ({"owner_email": "not-an-email"}, "Invalid email"),
        ({"name": "   "}, "can't be empty"),
        ({"workspace_name": ""}, "can't be empty"),
    ],
)
async def test_rejects_bad_input(db: AsyncSession, kwargs: dict[str, str], message: str) -> None:
    args = {
        "name": "A",
        "owner_email": "a@example.com",
        "workspace_name": "Main",
        "password": PASSWORD,
    }
    with pytest.raises(OnboardingError, match=message):
        await create_org(db, **(args | kwargs))


def test_prompt_new_password_requires_matching_entries() -> None:
    answers = iter(["first password!!", "second password!"])
    with pytest.raises(OnboardingError, match="don't match"):
        prompt_new_password(lambda _prompt: next(answers))


def test_prompt_new_password_returns_the_password() -> None:
    answers = iter(["same password ok", "same password ok"])
    assert prompt_new_password(lambda _prompt: next(answers)) == "same password ok"
