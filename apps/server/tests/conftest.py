import asyncio
import itertools
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

import httpx
import pytest
from alembic import command
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from haltwatch_server.api.app import create_app
from haltwatch_server.api.deps import get_db
from haltwatch_server.auth.api_keys import generate_api_key
from haltwatch_server.auth.passwords import hash_password
from haltwatch_server.config import Settings, get_settings
from haltwatch_server.db.migrations import alembic_config
from haltwatch_server.db.models import ApiKey, User, WorkspaceMember
from haltwatch_server.onboarding import CreatedOrg, create_org


@pytest.fixture(scope="session")
def test_database_url() -> str:
    try:
        url = get_settings().test_database_url
    except ValidationError:
        url = None
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set; skipping database tests")
    database = make_url(url).database or ""
    if not database.endswith("_test"):
        pytest.exit(
            f"TEST_DATABASE_URL must name a database ending in _test (got {database!r}); "
            "the tests drop its schema.",
            returncode=2,
        )
    return url


@pytest.fixture(scope="session")
async def engine(test_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(test_database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    # env.py calls asyncio.run(), so run Alembic in a thread with its own event loop.
    await asyncio.to_thread(command.upgrade, alembic_config(test_database_url), "head")
    from haltwatch_server.fx.snapshot import load_fx_snapshot_if_empty

    async with AsyncSession(engine) as session:
        await load_fx_snapshot_if_empty(session)
        await session.commit()
    yield engine
    await engine.dispose()


@pytest.fixture
async def db(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session inside a transaction that is rolled back after the test.

    Code under test may call commit(); with create_savepoint it only releases a savepoint.
    """
    async with engine.connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()


@pytest.fixture
async def committed_sessions(
    engine: AsyncEngine,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions that really commit, for tests that need several connections."""
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE jobs, audit_log"))


@pytest.fixture
def settings(test_database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url=test_database_url,
        test_database_url=test_database_url,
        cookie_secure=False,
        api_docs=True,
    )


@pytest.fixture
def app(settings: Settings, db: AsyncSession) -> FastAPI:
    application = create_app(settings)

    async def override_db() -> AsyncIterator[AsyncSession]:
        yield db

    application.dependency_overrides[get_db] = override_db
    return application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


DEFAULT_PASSWORD = "correct horse battery"

MakeOrg = Callable[..., Awaitable[CreatedOrg]]


@pytest.fixture
def make_org(db: AsyncSession) -> MakeOrg:
    counter = itertools.count(1)

    async def factory(
        name: str | None = None, email: str | None = None, password: str = DEFAULT_PASSWORD
    ) -> CreatedOrg:
        n = next(counter)
        return await create_org(
            db,
            name=name or f"Org {n}",
            owner_email=email or f"owner{n}@example.com",
            workspace_name="Main",
            password=password,
        )

    return factory


MakeUser = Callable[..., Awaitable[User]]


@pytest.fixture
def make_user(db: AsyncSession) -> MakeUser:
    counter = itertools.count(1)

    async def factory(
        org: CreatedOrg,
        *,
        org_role: str = "member",
        workspace_role: str | None = "viewer",
        email: str | None = None,
    ) -> User:
        user = User(
            organization_id=org.organization_id,
            email=email or f"member{next(counter)}.{org.organization_id.hex[:6]}@example.com",
            password_hash=hash_password(DEFAULT_PASSWORD),
            role=org_role,
        )
        db.add(user)
        await db.flush()
        if workspace_role is not None:
            db.add(
                WorkspaceMember(workspace_id=org.workspace_id, user_id=user.id, role=workspace_role)
            )
            await db.flush()
        return user

    return factory


MakeApiKey = Callable[[CreatedOrg], Awaitable[str]]


@pytest.fixture
def make_api_key(db: AsyncSession) -> MakeApiKey:
    async def factory(org: CreatedOrg) -> str:
        new = generate_api_key()
        db.add(
            ApiKey(
                workspace_id=org.workspace_id,
                name="test key",
                prefix=new.prefix,
                key_hash=new.key_hash,
                created_by=org.owner_id,
            )
        )
        await db.flush()
        return new.full_key

    return factory


@pytest.fixture(autouse=True)
def _fresh_market_rates() -> Iterator[None]:
    """Market rates are cached per process for 60 s; each test starts and ends without."""
    from haltwatch_server.fx.rates import clear_market_rate_cache

    clear_market_rate_cache()
    yield
    clear_market_rate_cache()
