"""Which handler runs each kind of job, and when recurring jobs run next."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Job

# Handlers must not commit: the worker commits their work together with the job's new state.
JobHandler = Callable[[AsyncSession, Job], Awaitable[None]]
NextRun = Callable[[datetime], datetime]

# Always well below queue.LOCK_SECONDS, so a job finishes or fails before its lock expires.
DEFAULT_JOB_TIMEOUT = 60.0


@dataclass(frozen=True)
class JobSpec:
    kind: str
    handler: JobHandler
    next_run: NextRun | None = None  # set for recurring jobs
    timeout: float = DEFAULT_JOB_TIMEOUT

    @property
    def recurring(self) -> bool:
        return self.next_run is not None


class JobRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, JobSpec] = {}

    def register(self, spec: JobSpec) -> None:
        if spec.kind in self._specs:
            raise ValueError(f"Job kind {spec.kind!r} is already registered")
        self._specs[spec.kind] = spec

    def get(self, kind: str) -> JobSpec | None:
        return self._specs.get(kind)

    def recurring(self) -> list[JobSpec]:
        return [spec for spec in self._specs.values() if spec.recurring]
