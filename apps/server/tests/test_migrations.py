import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import insert, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.migrations import alembic_config, head_revision, include_object
from haltwatch_server.db.models import (
    Agent,
    AuditLog,
    Base,
    Budget,
    BudgetLeaseItem,
    Incident,
    IncidentEvent,
    Run,
    Workspace,
)
from haltwatch_server.fx.snapshot import load_fx_snapshot_if_empty
from helpers import make_agent, make_run

EXPECTED_TABLE_COUNT = 31


def _diff(connection: Connection) -> list[object]:
    context = MigrationContext.configure(
        connection, opts={"include_object": include_object, "compare_type": True}
    )
    return list(compare_metadata(context, Base.metadata))


async def test_models_match_migrated_database(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        diffs = await conn.run_sync(_diff)
    assert diffs == []


async def test_all_tables_exist(db: AsyncSession) -> None:
    rows = await db.execute(
        text(
            "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
            "AND c.relname <> 'alembic_version'"
        )
    )
    assert set(rows.scalars()) == set(Base.metadata.tables)
    assert len(Base.metadata.tables) == EXPECTED_TABLE_COUNT


@pytest.mark.parametrize("table", ["spans", "span_contents", "heartbeats"])
async def test_first_week_of_partitions_exists(db: AsyncSession, table: str) -> None:
    rows = await db.execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = :table"
        ),
        {"table": table},
    )
    names = set(rows.scalars())
    today = datetime.now(UTC).date()
    expected = {f"{table}_p{today + timedelta(days=d):%Y%m%d}" for d in range(8)}
    assert expected <= names


async def test_database_is_at_head(db: AsyncSession) -> None:
    current = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
    assert current == head_revision() == "0009"


async def test_audit_log_rejects_updates(db: AsyncSession) -> None:
    await db.execute(insert(AuditLog).values(actor_type="system", action="test.event"))
    with pytest.raises(DBAPIError, match="append-only"):
        await db.execute(update(AuditLog).values(action="changed"))


async def test_downgrade_then_upgrade(engine: AsyncEngine, test_database_url: str) -> None:
    config = alembic_config(test_database_url)
    await asyncio.to_thread(command.downgrade, config, "base")
    await asyncio.to_thread(command.upgrade, config, "head")
    # Pooled connections cache prepared statements for the dropped tables; start fresh.
    await engine.dispose()
    async with engine.connect() as conn:
        assert await conn.run_sync(_diff) == []
    async with AsyncSession(engine) as session:
        await load_fx_snapshot_if_empty(session)
        await session.commit()


@pytest.mark.parametrize("table", ["spans", "span_contents", "heartbeats"])
async def test_partitions_exist_two_days_back(db: AsyncSession, table: str) -> None:
    rows = await db.execute(
        text(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = :table"
        ),
        {"table": table},
    )
    names = set(rows.scalars())
    today = datetime.now(UTC).date()
    expected = {f"{table}_p{today + timedelta(days=d):%Y%m%d}" for d in range(-2, 8)}
    assert expected <= names


async def test_runs_accept_abandoned_and_are_unique_per_trace(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = Agent(
        workspace_id=org.workspace_id, name="a", connection="otel", lifecycle="short_lived"
    )
    db.add(agent)
    await db.flush()
    trace = "a" * 32
    db.add(
        Run(agent_id=agent.id, workspace_id=org.workspace_id, trace_id=trace, status="abandoned")
    )
    await db.flush()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(Run(agent_id=agent.id, workspace_id=org.workspace_id, trace_id=trace))
            await db.flush()


async def test_users_have_password_flag_and_last_login(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    row = (
        await db.execute(
            text("SELECT must_change_password, last_login_at FROM users WHERE id = :id"),
            {"id": org.owner_id},
        )
    ).one()
    assert row.must_change_password is False
    assert row.last_login_at is None


async def test_incident_events_reject_updates(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    incident = Incident(
        workspace_id=org.workspace_id, type="other", severity="info", summary="test"
    )
    db.add(incident)
    await db.flush()
    db.add(
        IncidentEvent(incident_id=incident.id, kind="note", actor_type="system", message="hello")
    )
    await db.flush()
    with pytest.raises(DBAPIError, match="append-only"):
        await db.execute(update(IncidentEvent).values(message="changed"))


@pytest.mark.parametrize(
    ("period", "action", "ok"),
    [
        ("run", "stop_run", True),
        ("run", "alert", True),
        ("run", "pause", False),
        ("day", "pause", True),
        ("month", "kill", True),
        ("day", "stop_run", False),
    ],
)
async def test_budget_period_and_action_pairs(
    db: AsyncSession, make_org: MakeOrg, period: str, action: str, ok: bool
) -> None:
    org = await make_org()
    db.add(
        Budget(
            workspace_id=org.workspace_id,
            period=period,
            limit_amount=Decimal("10"),
            currency="INR",
            action_on_exceed=action,
        )
    )
    if ok:
        await db.flush()
    else:
        with pytest.raises(IntegrityError):
            await db.flush()


async def test_one_workspace_budget_per_period(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    for _ in range(2):
        db.add(
            Budget(
                workspace_id=org.workspace_id,
                period="day",
                limit_amount=Decimal("10"),
                currency="INR",
                action_on_exceed="pause",
            )
        )
    with pytest.raises(IntegrityError):
        await db.flush()


async def test_lease_item_needs_exactly_one_scope(db: AsyncSession) -> None:
    db.add(BudgetLeaseItem(lease_id=uuid.uuid4(), budget_id=uuid.uuid4(), amount=Decimal("1")))
    with pytest.raises(IntegrityError, match="one_scope"):
        await db.flush()


async def test_m3b_health_columns_and_defaults(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    await db.refresh(workspace)
    assert (workspace.dead_after_s, workspace.stuck_after_min, workspace.loop_threshold) == (
        120,
        10,
        5,
    )
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await db.refresh(agent)
    assert agent.schedule_grace_min == 5
    assert (agent.dead_after_s, agent.stuck_after_min, agent.loop_threshold) == (None, None, None)
    assert (agent.stopped_at, agent.next_due_at) == (None, None)
    agent.health = "stopped"
    agent.status_cause = "loop"
    run = await make_run(db, agent, status="running", started_at=utcnow())
    run.loop_checked_from = utcnow()
    await db.flush()


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("dead_after_s", 29),
        ("dead_after_s", 86401),
        ("stuck_after_min", 0),
        ("loop_threshold", 1),
        ("loop_threshold", 101),
        ("schedule_grace_min", 0),
        ("health", "sleeping"),
        ("status_cause", "weather"),
    ],
)
async def test_m3b_agent_checks_reject_bad_values(
    db: AsyncSession, make_org: MakeOrg, column: str, value: object
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id)
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await db.execute(
                text(f"UPDATE agents SET {column} = :value WHERE id = :id"),
                {"value": value, "id": agent.id},
            )


async def test_m3b_loop_threshold_zero_means_off(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, loop_threshold=0)
    await db.refresh(agent)
    assert agent.loop_threshold == 0


@pytest.mark.parametrize(
    ("column", "value"),
    [("dead_after_s", 29), ("stuck_after_min", 1441), ("loop_threshold", 0)],
)
async def test_m3b_workspace_defaults_have_ranges(
    db: AsyncSession, make_org: MakeOrg, column: str, value: int
) -> None:
    org = await make_org()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await db.execute(
                text(f"UPDATE workspaces SET {column} = :value WHERE id = :id"),
                {"value": value, "id": org.workspace_id},
            )


async def test_m3b_incidents_accept_auto_resolution(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await db.execute(
        text(
            "INSERT INTO incidents (workspace_id, type, severity, status, resolution) "
            "VALUES (:ws, 'agent_dead', 'critical', 'resolved', 'auto')"
        ),
        {"ws": org.workspace_id},
    )


async def test_m5a_agent_version_columns(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = Agent(
        workspace_id=org.workspace_id,
        name="lg",
        connection="sdk",
        lifecycle="short_lived",
        framework="langgraph",
        framework_version="1.2.14",
        sdk_version="0.2.0",
    )
    db.add(agent)
    await db.flush()
    await db.refresh(agent)
    assert (agent.framework_version, agent.sdk_version) == ("1.2.14", "0.2.0")
