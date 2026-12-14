"""`haltwatch demo-seed`: the demo organization, its login, an agent key and the demo agents.

Safe to run again: it creates only what is missing, and refuses any database that holds an
organization other than the demo one.
"""

import os
import secrets
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.auth.api_keys import generate_api_key, hash_api_key
from haltwatch_server.auth.passwords import hash_password
from haltwatch_server.db.engine import create_engine, create_sessionmaker
from haltwatch_server.db.models import (
    Agent,
    ApiKey,
    Budget,
    Organization,
    ToolRule,
    User,
    Workspace,
)
from haltwatch_server.demo.agents import DEMO_AGENTS, DemoAgent
from haltwatch_server.detection.settings import next_due
from haltwatch_server.ingest.agents import upsert_agent
from haltwatch_server.onboarding import create_org

DEMO_ORG = "Haltwatch Demo"
DEMO_WORKSPACE = "Demo"
DEMO_OWNER = "demo-owner@example.com"
API_KEY_NAME = "demo agents"
LOGIN_NOTE = "Created by `./demo.sh up`. `./demo.sh reset` deletes it and makes a new one."
CENT = Decimal("0.01")
# The acceptance run (deploy/demo/compose.accept.yaml) sets this, so a scheduled agent misses
# a slot every minute and the missed-schedule check doesn't wait 10 minutes.
FAST_SCHEDULE_FLAG = "HALTWATCH_DEMO_FAST_SCHEDULE"
FAST_SCHEDULE = "* * * * *"
FAST_SCHEDULE_GRACE_MIN = 1


class SeedRefused(Exception):
    """The seed won't run here; the message says why and what to do."""


@dataclass(frozen=True)
class SeedResult:
    created_org: bool
    created_key: bool
    agents_created: int


def check_demo_flag() -> None:
    if os.environ.get("HALTWATCH_DEMO") != "1":
        raise SeedRefused(
            "This command only runs in the demo. Start the demo with ./demo.sh up instead."
        )


def _schedule(spec: DemoAgent) -> tuple[str | None, int]:
    """The agent's cron and grace: every minute with 1 minute's grace under the fast flag."""
    if spec.schedule and os.environ.get(FAST_SCHEDULE_FLAG) == "1":
        return FAST_SCHEDULE, FAST_SCHEDULE_GRACE_MIN
    return spec.schedule, spec.schedule_grace_min


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    os.chmod(path, 0o600)  # O_CREAT keeps the mode of a file that already existed


def _login_text(public_url: str, password: str) -> str:
    return f"{LOGIN_NOTE}\n\nOpen:     {public_url}\nEmail:    {DEMO_OWNER}\nPassword: {password}\n"


async def seed_demo(
    db: AsyncSession, *, secrets_dir: Path, public_url: str, now: datetime
) -> SeedResult:
    check_demo_flag()
    names = list(await db.scalars(select(Organization.name)))
    if any(name != DEMO_ORG for name in names):
        raise SeedRefused(
            "This database already holds organizations that are not the demo. "
            "Run the demo on its own empty database (./demo.sh reset starts fresh)."
        )

    login_file = secrets_dir / "login.txt"
    key_file = secrets_dir / "api_key"
    password = secrets.token_urlsafe(18)
    org_exists = bool(names)
    if org_exists:
        owner = await db.scalar(select(User).where(User.email == DEMO_OWNER))
        workspace = await db.scalar(select(Workspace).where(Workspace.name == DEMO_WORKSPACE))
        if owner is None or workspace is None:
            raise SeedRefused("The demo organization is incomplete. Run ./demo.sh reset.")
        owner_id, workspace_id, currency = owner.id, workspace.id, workspace.currency
    else:
        created = await create_org(
            db,
            name=DEMO_ORG,
            owner_email=DEMO_OWNER,
            workspace_name=DEMO_WORKSPACE,
            password=password,
            audit_details={"demo": True},
        )
        owner_id, workspace_id = created.owner_id, created.workspace_id
        workspace = await db.get(Workspace, workspace_id)
        assert workspace is not None
        currency = workspace.currency
        owner = await db.get(User, owner_id)
        assert owner is not None

    # The agent key: keep the file's key while it is still an active demo key.
    created_key = False
    new_key: str | None = None
    active = list(
        await db.scalars(
            select(ApiKey).where(
                ApiKey.workspace_id == workspace_id,
                ApiKey.name == API_KEY_NAME,
                ApiKey.revoked_at.is_(None),
            )
        )
    )
    existing = key_file.read_text().strip() if key_file.exists() else ""
    wanted = hash_api_key(existing) if existing else None
    if wanted is None or not any(key.key_hash == wanted for key in active):
        new = generate_api_key()
        for old in active:
            old.revoked_at = now
            old.revoked_by = owner_id
        db.add(
            ApiKey(
                workspace_id=workspace_id,
                name=API_KEY_NAME,
                prefix=new.prefix,
                key_hash=new.key_hash,
                created_by=owner_id,
            )
        )
        new_key = new.full_key
        created_key = True

    agents_created = 0
    for spec in DEMO_AGENTS:
        known = await db.scalar(
            select(Agent.id).where(Agent.workspace_id == workspace_id, Agent.name == spec.name)
        )
        agent_id = await upsert_agent(db, workspace_id, spec.name, connection="sdk", now=now)
        agent = await db.get(Agent, agent_id)
        assert agent is not None
        if known is None:
            agents_created += 1
            agent.lifecycle = spec.lifecycle
            agent.dead_after_s = spec.dead_after_s
            agent.stuck_after_min = spec.stuck_after_min
            schedule, grace = _schedule(spec)
            agent.schedule = schedule
            agent.schedule_grace_min = grace
            agent.loop_threshold = spec.loop_threshold
            if spec.lifecycle == "scheduled" and schedule:
                agent.next_due_at = next_due(schedule, now)
        for pattern, action, timeout_s in spec.rules:
            taken = await db.scalar(
                select(ToolRule.id).where(
                    ToolRule.agent_id == agent_id, ToolRule.tool_pattern == pattern
                )
            )
            if taken is None:
                db.add(
                    ToolRule(
                        agent_id=agent_id,
                        tool_pattern=pattern,
                        action=action,
                        approval_timeout_s=timeout_s,
                        created_by=owner_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
                agent.rules_version += 1
        for period, limit, action in spec.budgets:
            has = await db.scalar(
                select(Budget.id).where(Budget.agent_id == agent_id, Budget.period == period)
            )
            if has is None:
                db.add(
                    Budget(
                        workspace_id=workspace_id,
                        agent_id=agent_id,
                        period=period,
                        limit_amount=Decimal(limit).quantize(CENT),
                        currency=currency,
                        action_on_exceed=action,
                    )
                )

    # The old password is unknown when the login file is gone, so set a new one.
    new_login = not login_file.exists()
    if new_login and org_exists:
        assert owner is not None
        owner.password_hash = hash_password(password)

    await db.commit()
    # The files only after the commit: a failed commit must not leave a login file whose
    # password, or a key file whose key, the database never saved.
    if new_key is not None:
        _write_private(key_file, new_key + "\n")
    if new_login:
        _write_private(login_file, _login_text(public_url, password))
    return SeedResult(
        created_org=not org_exists, created_key=created_key, agents_created=agents_created
    )


async def run_demo_seed(database_url: str, *, secrets_dir: Path, public_url: str) -> SeedResult:
    from haltwatch_server.clock import utcnow

    engine = create_engine(database_url)
    try:
        async with create_sessionmaker(engine)() as db:
            return await seed_demo(db, secrets_dir=secrets_dir, public_url=public_url, now=utcnow())
    finally:
        await engine.dispose()
