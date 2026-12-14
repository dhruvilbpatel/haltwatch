import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server import cli
from haltwatch_server.auth.api_keys import hash_api_key
from haltwatch_server.db.models import (
    Agent,
    ApiKey,
    AuditLog,
    Budget,
    Organization,
    ToolRule,
    User,
    Workspace,
)
from haltwatch_server.demo.agents import DEMO_AGENTS
from haltwatch_server.demo.seed import (
    API_KEY_NAME,
    DEMO_ORG,
    DEMO_OWNER,
    DEMO_WORKSPACE,
    SeedRefused,
    SeedResult,
    seed_demo,
)

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)
URL = "http://127.0.0.1:8180"
LOGIN_LINE = "Created by `./demo.sh up`. `./demo.sh reset` deletes it and makes a new one."


@pytest.fixture(autouse=True)
def demo_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HALTWATCH_DEMO", "1")


def files_in(directory: Path) -> list[Path]:
    return list(directory.iterdir())


async def seed(db: AsyncSession, secrets_dir: Path) -> SeedResult:
    return await seed_demo(db, secrets_dir=secrets_dir, public_url=URL, now=NOW)


async def counts(db: AsyncSession) -> tuple[int, ...]:
    return tuple(
        [
            await db.scalar(select(func.count()).select_from(model)) or 0
            for model in (Organization, User, Agent, Budget, ToolRule, ApiKey)
        ]
    )


def password_from(login: str) -> str:
    for line in login.splitlines():
        if line.lower().startswith("password"):
            return line.split(":", 1)[1].strip()
    raise AssertionError("no password line")


async def test_seed_creates_the_demo_org_login_key_and_agents(
    db: AsyncSession, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    result = await seed(db, tmp_path)
    assert result == SeedResult(created_org=True, created_key=True, agents_created=len(DEMO_AGENTS))

    org = await db.scalar(select(Organization))
    assert org is not None and org.name == DEMO_ORG
    workspace = await db.scalar(select(Workspace))
    assert workspace is not None and workspace.name == DEMO_WORKSPACE
    assert workspace.currency == "INR"
    owner = await db.scalar(select(User))
    assert owner is not None and owner.email == DEMO_OWNER

    key_file = tmp_path / "api_key"
    key = key_file.read_text().strip()
    if os.name == "posix":  # Windows has no owner-only mode bits; the seed runs in Linux
        assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
    api_key = await db.scalar(select(ApiKey).where(ApiKey.name == API_KEY_NAME))
    assert api_key is not None and api_key.revoked_at is None
    assert api_key.key_hash == hash_api_key(key)

    login = (tmp_path / "login.txt").read_text()
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(tmp_path / "login.txt").st_mode) == 0o600
    assert URL in login and DEMO_OWNER in login
    assert LOGIN_LINE in login.splitlines()
    password = password_from(login)
    assert len(password) >= 16
    response = await client.post(
        "/api/auth/login", json={"email": DEMO_OWNER, "password": password}
    )
    assert response.status_code == 200, response.text

    for spec in DEMO_AGENTS:
        agent = await db.scalar(select(Agent).where(Agent.name == spec.name))
        assert agent is not None, spec.name
        assert agent.connection == "sdk"
        assert agent.lifecycle == spec.lifecycle
        assert agent.dead_after_s == spec.dead_after_s
        assert agent.stuck_after_min == spec.stuck_after_min
        assert agent.schedule == spec.schedule
        assert agent.schedule_grace_min == spec.schedule_grace_min
        assert agent.loop_threshold == spec.loop_threshold
        rules = await db.scalars(select(ToolRule).where(ToolRule.agent_id == agent.id))
        assert {(r.tool_pattern, r.action, r.approval_timeout_s) for r in rules} == set(spec.rules)
        budgets = await db.scalars(select(Budget).where(Budget.agent_id == agent.id))
        assert {(b.period, str(b.limit_amount), b.action_on_exceed) for b in budgets} == {
            (p, f"{float(lim):.2f}", a) for p, lim, a in spec.budgets
        }
    nightly = await db.scalar(select(Agent).where(Agent.name == "nightly-report"))
    assert nightly is not None and nightly.next_due_at is not None

    audit = await db.scalar(select(AuditLog).where(AuditLog.action == "organization.created"))
    assert audit is not None and audit.details["demo"] is True


async def test_the_fast_schedule_flag_makes_nightly_report_due_every_minute(
    db: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HALTWATCH_DEMO_FAST_SCHEDULE", "1")
    await seed(db, tmp_path)
    agent = await db.scalar(select(Agent).where(Agent.name == "nightly-report"))
    assert agent is not None
    assert agent.schedule == "* * * * *"
    assert agent.schedule_grace_min == 1
    assert agent.next_due_at == datetime(2026, 10, 18, 12, 1, tzinfo=UTC)
    others = await db.scalars(select(Agent).where(Agent.name != "nightly-report"))
    assert all(other.schedule is None for other in others)


async def test_without_the_flag_nightly_report_keeps_its_demo_schedule(
    db: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HALTWATCH_DEMO_FAST_SCHEDULE", raising=False)
    await seed(db, tmp_path)
    agent = await db.scalar(select(Agent).where(Agent.name == "nightly-report"))
    assert agent is not None
    assert (agent.schedule, agent.schedule_grace_min) == ("*/10 * * * *", 1)


async def test_seed_twice_changes_nothing(db: AsyncSession, tmp_path: Path) -> None:
    await seed(db, tmp_path)
    first = await counts(db)
    key, login = (tmp_path / "api_key").read_bytes(), (tmp_path / "login.txt").read_bytes()
    second = await seed(db, tmp_path)
    assert await counts(db) == first
    assert (tmp_path / "api_key").read_bytes() == key
    assert (tmp_path / "login.txt").read_bytes() == login
    assert second == SeedResult(created_org=False, created_key=False, agents_created=0)


async def test_a_revoked_or_missing_key_is_replaced(db: AsyncSession, tmp_path: Path) -> None:
    await seed(db, tmp_path)
    old = (tmp_path / "api_key").read_text()
    login = (tmp_path / "login.txt").read_bytes()
    old_row = await db.scalar(select(ApiKey).where(ApiKey.name == API_KEY_NAME))
    assert old_row is not None
    old_row.revoked_at = NOW
    await db.commit()

    result = await seed(db, tmp_path)
    assert result.created_key and not result.created_org
    new = (tmp_path / "api_key").read_text()
    assert new != old
    active = (
        await db.scalars(
            select(ApiKey).where(ApiKey.name == API_KEY_NAME, ApiKey.revoked_at.is_(None))
        )
    ).all()
    assert len(active) == 1 and active[0].key_hash == hash_api_key(new.strip())
    assert (tmp_path / "login.txt").read_bytes() == login

    (tmp_path / "api_key").unlink()
    await seed(db, tmp_path)
    newest = (tmp_path / "api_key").read_text()
    assert newest != new
    await db.refresh(active[0])
    assert active[0].revoked_at is not None
    assert (tmp_path / "login.txt").read_bytes() == login


async def test_a_missing_login_file_resets_the_owner_password(
    db: AsyncSession, client: httpx.AsyncClient, tmp_path: Path
) -> None:
    await seed(db, tmp_path)
    old = password_from((tmp_path / "login.txt").read_text())
    (tmp_path / "login.txt").unlink()
    await seed(db, tmp_path)
    new = password_from((tmp_path / "login.txt").read_text())
    assert new != old
    response = await client.post("/api/auth/login", json={"email": DEMO_OWNER, "password": new})
    assert response.status_code == 200


async def test_a_failed_commit_writes_no_files(
    db: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The login and key files are written only once the database has the matching password
    # and key: a failed commit must not leave a login whose password was never saved.
    async def failing_commit() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await seed(db, tmp_path)
    assert files_in(tmp_path) == []


async def test_a_failed_commit_keeps_the_old_login(
    db: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A second up after both files were lost: the seed resets the password and makes a key.
    await seed(db, tmp_path)
    (tmp_path / "login.txt").unlink()
    (tmp_path / "api_key").unlink()

    async def failing_commit() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await seed(db, tmp_path)
    assert files_in(tmp_path) == []


async def test_seed_refuses_outside_a_demo_database(
    db: AsyncSession, make_org: MakeOrg, tmp_path: Path
) -> None:
    await make_org()
    before = await counts(db)
    secrets_dir = tmp_path / "secrets"
    with pytest.raises(SeedRefused):
        await seed(db, secrets_dir)
    assert await counts(db) == before
    assert not secrets_dir.exists() or not list(secrets_dir.iterdir())


async def test_seed_needs_the_demo_flag(
    db: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HALTWATCH_DEMO", raising=False)
    with pytest.raises(SeedRefused):
        await seed(db, tmp_path)
    assert await counts(db) == (0,) * 6
    assert files_in(tmp_path) == []


def test_cli_demo_seed_exits_1_when_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("HALTWATCH_DEMO", raising=False)
    assert cli.main(["demo-seed", "--secrets-dir", str(tmp_path)]) == 1
    assert capsys.readouterr().err.startswith("error:")
