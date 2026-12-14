"""The worker loop: claim a job, run its handler, record the outcome, repeat."""

import asyncio
import contextlib
import os
import socket
import uuid
from pathlib import Path
from typing import Any, cast

import structlog
from sqlalchemy import CursorResult, Result, delete, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Job
from haltwatch_server.worker.queue import MAX_ATTEMPTS, backoff, claim_next
from haltwatch_server.worker.registry import JobRegistry, JobSpec

log = structlog.get_logger(__name__)

ERROR_MAX_LENGTH = 2000


def _rowcount(result: Result[Any]) -> int:
    return cast(CursorResult[Any], result).rowcount


class Worker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        registry: JobRegistry,
        *,
        worker_id: str | None = None,
        heartbeat_file: Path | None = None,
        poll_interval: float = 1.0,
    ) -> None:
        self._sessions = sessionmaker
        self._registry = registry
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self._heartbeat_file = heartbeat_file
        self._poll_interval = poll_interval
        self._recurring_kinds = [spec.kind for spec in registry.recurring()]

    async def ensure_recurring_jobs(self) -> None:
        """Make sure exactly one row exists per recurring kind; new rows are due at once."""
        async with self._sessions() as db:
            for spec in self._registry.recurring():
                await db.execute(
                    insert(Job)
                    .values(kind=spec.kind, dedupe_key=spec.kind, run_at=utcnow())
                    .on_conflict_do_nothing(index_elements=[Job.dedupe_key])
                )
            await db.commit()

    async def run_once(self) -> bool:
        """Process one due job. Returns False when nothing was due."""
        async with self._sessions() as db:
            job_id = await claim_next(db, self.worker_id, self._recurring_kinds)
        if job_id is None:
            return False

        async with self._sessions() as db:
            job = await db.get_one(Job, job_id)
            spec = self._registry.get(job.kind)
            try:
                if spec is None:
                    raise LookupError(f"No handler registered for job kind {job.kind!r}")
                async with asyncio.timeout(spec.timeout):
                    await spec.handler(db, job)
            except Exception as exc:
                await db.rollback()
                await self._record_failure(job_id, spec, exc)
                return True
            await self._record_success(db, job, spec)
        return True

    async def run_forever(self, stop: asyncio.Event) -> None:
        await self.ensure_recurring_jobs()
        while not stop.is_set():
            try:
                did_work = await self.run_once()
            except Exception:
                log.exception("worker_loop_error", worker_id=self.worker_id)
                did_work = False
            self._touch_heartbeat()
            if not did_work:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=self._poll_interval)

    async def _record_success(self, db: AsyncSession, job: Job, spec: JobSpec) -> None:
        kind, job_id = job.kind, job.id  # rollback expires the instance
        mine = (Job.id == job_id, Job.locked_by == self.worker_id)
        if spec.next_run is not None:
            result = await db.execute(
                update(Job)
                .where(*mine)
                .values(
                    run_at=spec.next_run(utcnow()),
                    attempts=0,
                    locked_by=None,
                    locked_until=None,
                    last_error=None,
                )
                .execution_options(synchronize_session=False)
            )
        else:
            result = await db.execute(
                delete(Job).where(*mine).execution_options(synchronize_session=False)
            )
        if _rowcount(result) == 0:
            # Another worker reclaimed the job after our lock expired; its run wins.
            await db.rollback()
            log.warning("job_lock_lost", kind=kind, job_id=str(job_id), worker_id=self.worker_id)
            return
        await db.commit()
        log.info("job_succeeded", kind=kind, job_id=str(job_id))

    async def _record_failure(
        self, job_id: uuid.UUID, spec: JobSpec | None, exc: Exception
    ) -> None:
        async with self._sessions() as db:
            job = await db.get(Job, job_id, with_for_update=True)
            if job is None or job.locked_by != self.worker_id:
                await db.rollback()
                log.warning("job_lock_lost", job_id=str(job_id), worker_id=self.worker_id)
                return
            now = utcnow()
            job.last_error = f"{type(exc).__name__}: {exc}"[:ERROR_MAX_LENGTH]
            job.locked_by = None
            job.locked_until = None
            recurring = spec is not None and spec.recurring
            if not recurring and job.attempts >= MAX_ATTEMPTS:
                job.failed_at = now
            else:
                job.run_at = now + backoff(job.attempts)
            await db.commit()
            log.warning(
                "job_failed",
                kind=job.kind,
                job_id=str(job_id),
                attempts=job.attempts,
                permanently=job.failed_at is not None,
                error=job.last_error,
            )

    def _touch_heartbeat(self) -> None:
        if self._heartbeat_file is not None:
            self._heartbeat_file.touch()
