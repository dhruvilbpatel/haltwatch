import asyncio
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, Job
from haltwatch_server.worker.loop import Worker
from haltwatch_server.worker.queue import MAX_ATTEMPTS, backoff, claim_next, enqueue
from haltwatch_server.worker.registry import JobRegistry, JobSpec

Sessions = async_sessionmaker[AsyncSession]


async def add_job(
    sessions: Sessions,
    *,
    kind: str = "test.job",
    payload: dict[str, Any] | None = None,
    run_at: datetime | None = None,
    attempts: int = 0,
    locked_by: str | None = None,
    locked_until: datetime | None = None,
    dedupe_key: str | None = None,
) -> uuid.UUID:
    async with sessions() as db:
        job = Job(
            kind=kind,
            payload=payload or {},
            run_at=run_at or utcnow() - timedelta(seconds=1),
            attempts=attempts,
            locked_by=locked_by,
            locked_until=locked_until,
            dedupe_key=dedupe_key,
        )
        db.add(job)
        await db.commit()
        return job.id


async def load_job(sessions: Sessions, job_id: uuid.UUID) -> Job | None:
    async with sessions() as db:
        return await db.get(Job, job_id)


def registry_with(*specs: JobSpec) -> JobRegistry:
    registry = JobRegistry()
    for spec in specs:
        registry.register(spec)
    return registry


async def noop(db: AsyncSession, job: Job) -> None:
    return None


async def fail(db: AsyncSession, job: Job) -> None:
    raise RuntimeError("handler exploded")


def daily(now: datetime) -> datetime:
    return now + timedelta(days=1)


def test_backoff_doubles_and_caps() -> None:
    assert backoff(0) == timedelta(seconds=30)
    assert backoff(1) == timedelta(seconds=60)
    assert backoff(3) == timedelta(seconds=240)
    assert backoff(20) == timedelta(hours=1)
    assert backoff(1000) == timedelta(hours=1)


async def test_concurrent_claims_never_share_a_job(committed_sessions: Sessions) -> None:
    await add_job(committed_sessions)

    async def claim(n: int) -> uuid.UUID | None:
        async with committed_sessions() as db:
            return await claim_next(db, f"worker-{n}")

    results = await asyncio.gather(*(claim(n) for n in range(5)))
    assert len([r for r in results if r is not None]) == 1


async def test_many_workers_claim_each_job_exactly_once(committed_sessions: Sessions) -> None:
    created = {await add_job(committed_sessions) for _ in range(20)}

    async def drain(n: int) -> list[uuid.UUID]:
        claimed: list[uuid.UUID] = []
        while True:
            async with committed_sessions() as db:
                job_id = await claim_next(db, f"worker-{n}")
            if job_id is None:
                return claimed
            claimed.append(job_id)

    batches = await asyncio.gather(*(drain(n) for n in range(4)))
    claimed = [job_id for batch in batches for job_id in batch]
    assert len(claimed) == len(set(claimed)) == 20
    assert set(claimed) == created


async def test_future_and_locked_jobs_are_not_claimed(committed_sessions: Sessions) -> None:
    await add_job(committed_sessions, run_at=utcnow() + timedelta(hours=1))
    await add_job(
        committed_sessions, locked_by="other", locked_until=utcnow() + timedelta(minutes=5)
    )
    async with committed_sessions() as db:
        assert await claim_next(db, "me") is None


async def test_expired_lock_is_reclaimed(committed_sessions: Sessions) -> None:
    job_id = await add_job(
        committed_sessions, locked_by="dead", locked_until=utcnow() - timedelta(seconds=1)
    )
    async with committed_sessions() as db:
        assert await claim_next(db, "me") == job_id
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.locked_by == "me" and job.attempts == 1


async def test_successful_one_off_job_is_deleted(committed_sessions: Sessions) -> None:
    seen: list[dict[str, Any]] = []

    async def handler(db: AsyncSession, job: Job) -> None:
        seen.append(job.payload)

    job_id = await add_job(committed_sessions, payload={"n": 7})
    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", handler)))
    assert await worker.run_once() is True
    assert seen == [{"n": 7}]
    assert await load_job(committed_sessions, job_id) is None
    assert await worker.run_once() is False


async def test_failed_job_backs_off(committed_sessions: Sessions) -> None:
    job_id = await add_job(committed_sessions)
    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", fail)))
    before = utcnow()
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None
    assert job.attempts == 1
    assert job.failed_at is None
    assert job.locked_by is None and job.locked_until is None
    assert job.last_error == "RuntimeError: handler exploded"
    delay = job.run_at - before
    assert timedelta(seconds=55) < delay < timedelta(seconds=70)


async def test_one_off_job_fails_permanently_after_max_attempts(
    committed_sessions: Sessions,
) -> None:
    job_id = await add_job(committed_sessions, attempts=MAX_ATTEMPTS - 1)
    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", fail)))
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.attempts == MAX_ATTEMPTS and job.failed_at is not None
    async with committed_sessions() as db:
        await db.execute(
            Job.__table__.update()
            .where(Job.id == job_id)
            .values(run_at=utcnow() - timedelta(seconds=1))
        )
        await db.commit()
        assert await claim_next(db, "me") is None


async def test_recurring_job_is_rescheduled(committed_sessions: Sessions) -> None:
    job_id = await add_job(
        committed_sessions, kind="test.daily", dedupe_key="test.daily", attempts=3
    )
    worker = Worker(committed_sessions, registry_with(JobSpec("test.daily", noop, next_run=daily)))
    before = utcnow()
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None
    assert job.attempts == 0
    assert job.locked_by is None
    assert job.run_at - before > timedelta(hours=23)


async def test_recurring_job_never_fails_permanently(committed_sessions: Sessions) -> None:
    job_id = await add_job(
        committed_sessions,
        kind="test.daily",
        dedupe_key="test.daily",
        attempts=MAX_ATTEMPTS + 5,
    )
    worker = Worker(committed_sessions, registry_with(JobSpec("test.daily", fail, next_run=daily)))
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.failed_at is None
    assert job.run_at > utcnow()


async def test_recurring_rows_are_not_duplicated(committed_sessions: Sessions) -> None:
    worker = Worker(committed_sessions, registry_with(JobSpec("test.daily", noop, next_run=daily)))
    await worker.ensure_recurring_jobs()
    await worker.ensure_recurring_jobs()
    async with committed_sessions() as db:
        count = await db.scalar(
            select(func.count()).select_from(Job).where(Job.kind == "test.daily")
        )
    assert count == 1


async def test_unknown_kind_is_recorded_as_a_failure(committed_sessions: Sessions) -> None:
    job_id = await add_job(committed_sessions, kind="nobody.handles.this")
    worker = Worker(committed_sessions, registry_with())
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.last_error is not None
    assert "nobody.handles.this" in job.last_error


async def test_failed_handler_writes_are_rolled_back(committed_sessions: Sessions) -> None:
    async def write_then_fail(db: AsyncSession, job: Job) -> None:
        db.add(AuditLog(actor_type="system", action="should.not.persist"))
        await db.flush()
        raise RuntimeError("boom")

    await add_job(committed_sessions)
    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", write_then_fail)))
    await worker.run_once()
    async with committed_sessions() as db:
        assert await db.scalar(select(func.count()).select_from(AuditLog)) == 0


async def test_enqueue_creates_a_due_job(committed_sessions: Sessions) -> None:
    async with committed_sessions() as db:
        job = await enqueue(db, "test.job", {"x": 1})
        await db.commit()
    stored = await load_job(committed_sessions, job.id)
    assert stored is not None and stored.payload == {"x": 1} and stored.run_at <= utcnow()


async def test_run_forever_processes_jobs_and_stops(
    committed_sessions: Sessions, tmp_path: Path
) -> None:
    seen: list[int] = []

    async def handler(db: AsyncSession, job: Job) -> None:
        seen.append(job.payload["n"])

    heartbeat = tmp_path / "alive"
    worker = Worker(
        committed_sessions,
        registry_with(JobSpec("test.job", handler)),
        heartbeat_file=heartbeat,
        poll_interval=0.05,
    )
    await add_job(committed_sessions, payload={"n": 1})
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run_forever(stop))
    for _ in range(100):
        if seen:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=5)
    assert seen == [1]
    assert heartbeat.exists()


async def steal_lock(sessions: Sessions, job_id: uuid.UUID) -> None:
    async with sessions() as other:
        job = await other.get_one(Job, job_id)
        job.locked_by = "other-worker"
        await other.commit()


async def test_success_after_losing_the_lock_is_discarded(committed_sessions: Sessions) -> None:
    job_id = await add_job(committed_sessions)

    async def handler(db: AsyncSession, job: Job) -> None:
        db.add(AuditLog(actor_type="system", action="test.side_effect"))
        await steal_lock(committed_sessions, job.id)

    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", handler)))
    assert await worker.run_once() is True

    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.locked_by == "other-worker"
    async with committed_sessions() as db:
        count = await db.scalar(
            select(func.count()).select_from(AuditLog).where(AuditLog.action == "test.side_effect")
        )
    assert count == 0


async def test_recurring_success_after_losing_the_lock_keeps_the_other_workers_state(
    committed_sessions: Sessions,
) -> None:
    job_id = await add_job(committed_sessions, kind="test.recurring", dedupe_key="test.recurring")

    async def handler(db: AsyncSession, job: Job) -> None:
        await steal_lock(committed_sessions, job.id)

    spec = JobSpec("test.recurring", handler, next_run=daily)
    worker = Worker(committed_sessions, registry_with(spec))
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.locked_by == "other-worker" and job.attempts == 1


async def test_failure_after_losing_the_lock_leaves_the_job_alone(
    committed_sessions: Sessions,
) -> None:
    job_id = await add_job(committed_sessions)

    async def handler(db: AsyncSession, job: Job) -> None:
        await steal_lock(committed_sessions, job.id)
        raise RuntimeError("boom")

    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", handler)))
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None
    assert job.locked_by == "other-worker"
    assert job.last_error is None


async def test_handler_timeout_counts_as_a_failure(committed_sessions: Sessions) -> None:
    job_id = await add_job(committed_sessions)

    async def slow(db: AsyncSession, job: Job) -> None:
        await asyncio.sleep(5)

    worker = Worker(committed_sessions, registry_with(JobSpec("test.job", slow, timeout=0.05)))
    await worker.run_once()
    job = await load_job(committed_sessions, job_id)
    assert job is not None
    assert job.last_error is not None and job.last_error.startswith("TimeoutError")
    assert job.locked_by is None
    assert job.run_at > utcnow()


async def test_one_off_job_claimed_too_often_is_given_up(committed_sessions: Sessions) -> None:
    # A job that crashed the worker MAX_ATTEMPTS times: its lock expired, attempts are used up.
    job_id = await add_job(
        committed_sessions,
        attempts=MAX_ATTEMPTS,
        locked_by="crashed",
        locked_until=utcnow() - timedelta(seconds=1),
    )
    async with committed_sessions() as db:
        assert await claim_next(db, "me") is None
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.failed_at is not None
    assert job.last_error is not None and "Gave up" in job.last_error


async def test_locked_poison_job_is_not_given_up_while_its_lock_is_live(
    committed_sessions: Sessions,
) -> None:
    job_id = await add_job(
        committed_sessions,
        attempts=MAX_ATTEMPTS,
        locked_by="busy",
        locked_until=utcnow() + timedelta(minutes=5),
    )
    async with committed_sessions() as db:
        assert await claim_next(db, "me") is None
    job = await load_job(committed_sessions, job_id)
    assert job is not None and job.failed_at is None


async def test_recurring_job_with_many_attempts_is_still_claimed(
    committed_sessions: Sessions,
) -> None:
    job_id = await add_job(
        committed_sessions,
        kind="test.recurring",
        dedupe_key="test.recurring",
        attempts=MAX_ATTEMPTS + 5,
    )
    async with committed_sessions() as db:
        assert await claim_next(db, "me", ["test.recurring"]) == job_id
