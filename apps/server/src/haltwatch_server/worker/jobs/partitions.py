"""Daily partitions: create them a week ahead, drop them once past retention."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.audit import record
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job
from haltwatch_server.worker.registry import JobSpec

log = structlog.get_logger(__name__)

PARTITION_RETENTION_DAYS: dict[str, int] = {"spans": 30, "span_contents": 7, "heartbeats": 7}
DAYS_AHEAD = 7
DAYS_BEHIND = 2  # ingest accepts spans from up to 48 hours ago
DAILY_RUN_TIME = time(0, 10, tzinfo=UTC)
BOUND_PATTERN = re.compile(r"FROM \('([^']+)'\) TO \('([^']+)'\)")


@dataclass(frozen=True)
class Partition:
    name: str
    lower: datetime
    upper: datetime


def partition_name(table: str, day: date) -> str:
    return f"{table}_p{day:%Y%m%d}"


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def _parse_bound(value: str) -> datetime:
    if re.search(r"[+-]\d{2}$", value):  # Postgres prints "+00"; Python wants "+00:00"
        value += ":00"
    return datetime.fromisoformat(value)


async def create_partition(db: AsyncSession, table: str, day: date) -> str:
    if table not in PARTITION_RETENTION_DAYS:
        raise ValueError(f"{table} is not a partitioned table")
    name = partition_name(table, day)
    lower = _day_start(day).isoformat()
    upper = _day_start(day + timedelta(days=1)).isoformat()
    await db.execute(
        text(
            f'CREATE TABLE IF NOT EXISTS "{name}" PARTITION OF "{table}" '
            f"FOR VALUES FROM ('{lower}') TO ('{upper}')"
        )
    )
    return name


async def create_upcoming_partitions(db: AsyncSession, today: date) -> list[str]:
    """Ensure partitions from DAYS_BEHIND days ago through DAYS_AHEAD days ahead exist."""
    return [
        await create_partition(db, table, today + timedelta(days=offset))
        for table in PARTITION_RETENTION_DAYS
        for offset in range(-DAYS_BEHIND, DAYS_AHEAD + 1)
    ]


async def list_partitions(db: AsyncSession, table: str) -> list[Partition]:
    await db.execute(text("SET LOCAL TimeZone = 'UTC'"))
    rows = await db.execute(
        text(
            "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) "
            "FROM pg_inherits i "
            "JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_class p ON p.oid = i.inhparent "
            "JOIN pg_namespace n ON n.oid = p.relnamespace "
            "WHERE p.relname = :table AND n.nspname = current_schema() "
            "ORDER BY c.relname"
        ),
        {"table": table},
    )
    partitions = []
    for name, bound in rows:
        match = BOUND_PATTERN.search(bound)
        if match is None:  # e.g. a DEFAULT partition, which we never create
            continue
        partitions.append(Partition(name, _parse_bound(match[1]), _parse_bound(match[2])))
    return partitions


async def drop_expired_partitions(db: AsyncSession, today: date) -> list[str]:
    dropped: list[str] = []
    for table, retention_days in PARTITION_RETENTION_DAYS.items():
        cutoff = _day_start(today) - timedelta(days=retention_days)
        for partition in await list_partitions(db, table):
            if partition.upper > cutoff:
                continue
            await db.execute(text(f'DROP TABLE "{partition.name}"'))
            await record(
                db,
                action="partition.dropped",
                actor_type="system",
                target_type="partition",
                target_id=partition.name,
                details={
                    "table": table,
                    "from": partition.lower.isoformat(),
                    "to": partition.upper.isoformat(),
                },
            )
            dropped.append(partition.name)
    return dropped


async def maintain_partitions(db: AsyncSession, job: Job) -> None:
    today = utcnow().date()
    created = await create_upcoming_partitions(db, today)
    dropped = await drop_expired_partitions(db, today)
    log.info("partitions_maintained", ensured=len(created), dropped=dropped)


def next_daily_run(now: datetime) -> datetime:
    now = now.astimezone(UTC)
    candidate = datetime.combine(now.date(), DAILY_RUN_TIME)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


PARTITIONS_JOB = JobSpec(
    kind="partitions.maintain", handler=maintain_partitions, next_run=next_daily_run
)
