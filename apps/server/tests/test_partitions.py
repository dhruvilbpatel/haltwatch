from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from conftest import MakeOrg
from haltwatch_server.db.models import Agent, AuditLog, Heartbeat, Job
from haltwatch_server.worker.jobs.partitions import (
    PARTITIONS_JOB,
    create_partition,
    create_upcoming_partitions,
    drop_expired_partitions,
    list_partitions,
    maintain_partitions,
    next_daily_run,
    partition_name,
)
from haltwatch_server.worker.main import build_registry

FUTURE = date(2031, 1, 1)


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def test_partition_name() -> None:
    assert partition_name("spans", date(2026, 10, 8)) == "spans_p20261008"


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (utc(2026, 10, 8, 0, 5), utc(2026, 10, 8, 0, 10)),
        (utc(2026, 10, 8, 0, 10), utc(2026, 10, 9, 0, 10)),
        (utc(2026, 10, 8, 23, 0), utc(2026, 10, 9, 0, 10)),
    ],
)
def test_next_daily_run_is_the_next_0010_utc(now: datetime, expected: datetime) -> None:
    assert next_daily_run(now) == expected


def test_job_is_registered_as_recurring() -> None:
    spec = build_registry().get("partitions.maintain")
    assert spec is PARTITIONS_JOB
    assert spec.recurring


async def test_creates_today_through_seven_days_ahead(db: AsyncSession) -> None:
    names = await create_upcoming_partitions(db, FUTURE)
    assert len(names) == 3 * 10
    spans = {p.name: p for p in await list_partitions(db, "spans")}
    for offset in range(8):
        day = FUTURE + timedelta(days=offset)
        partition = spans[partition_name("spans", day)]
        assert partition.lower == datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        assert partition.upper - partition.lower == timedelta(days=1)


async def test_creating_twice_is_harmless(db: AsyncSession) -> None:
    first = await create_upcoming_partitions(db, FUTURE)
    second = await create_upcoming_partitions(db, FUTURE)
    assert first == second
    names = [p.name for p in await list_partitions(db, "heartbeats")]
    assert len(names) == len(set(names))


async def test_rows_route_to_partitions_and_out_of_range_rows_fail(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = Agent(workspace_id=org.workspace_id, name="a", connection="sdk", lifecycle="always_on")
    db.add(agent)
    await db.flush()
    await create_upcoming_partitions(db, FUTURE)
    await db.execute(insert(Heartbeat).values(agent_id=agent.id, received_at=utc(2031, 1, 3, 12)))
    with pytest.raises(DBAPIError, match="no partition"):
        await db.execute(insert(Heartbeat).values(agent_id=agent.id, received_at=utc(2040, 1, 1)))


async def test_drops_only_partitions_past_retention(db: AsyncSession) -> None:
    today = date(2031, 3, 1)
    spans_expired = await create_partition(db, "spans", today - timedelta(days=31))
    spans_kept = await create_partition(db, "spans", today - timedelta(days=30))
    contents_expired = await create_partition(db, "span_contents", today - timedelta(days=8))
    contents_kept = await create_partition(db, "span_contents", today - timedelta(days=7))

    dropped = await drop_expired_partitions(db, today)

    assert {spans_expired, contents_expired} <= set(dropped)
    assert spans_kept not in dropped
    assert contents_kept not in dropped
    remaining = {p.name for p in await list_partitions(db, "spans")}
    assert spans_kept in remaining and spans_expired not in remaining
    audit_query = select(AuditLog.target_id).where(AuditLog.action == "partition.dropped")
    audited = set((await db.execute(audit_query)).scalars())
    assert audited == set(dropped)


async def test_maintain_partitions_runs_end_to_end(db: AsyncSession) -> None:
    await maintain_partitions(db, Job(kind="partitions.maintain"))
    today = datetime.now(UTC).date()
    names = {p.name for p in await list_partitions(db, "spans")}
    assert partition_name("spans", today + timedelta(days=7)) in names


async def test_migrate_creates_the_partitions_ingest_needs(
    engine: AsyncEngine, test_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from haltwatch_server.cli import _load_reference_data
    from haltwatch_server.clock import utcnow

    async def no_snapshot(
        db: AsyncSession,
    ) -> int:  # the test database is shared; don't commit prices
        return 0

    monkeypatch.setattr("haltwatch_server.pricing.snapshot.load_snapshot_if_empty", no_snapshot)
    day = utcnow().date()
    name = partition_name("spans", day)
    async with engine.begin() as conn:
        await conn.execute(text(f'DROP TABLE "{name}"'))
    await _load_reference_data(test_database_url)
    async with AsyncSession(engine) as session:
        assert name in {p.name for p in await list_partitions(session, "spans")}
