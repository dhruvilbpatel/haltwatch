"""Starting the worker process."""

import asyncio
import signal

import structlog

from haltwatch_server.config import DEFAULT_FX_URL, DEFAULT_PRICES_URL, Settings
from haltwatch_server.db.engine import create_engine, create_sessionmaker
from haltwatch_server.logging import configure_logging
from haltwatch_server.telegram.redact import safe_error
from haltwatch_server.telegram.runner import run_telegram, set_status
from haltwatch_server.worker.jobs.approvals import APPROVALS_EXPIRE_JOB, APPROVALS_WIPE_JOB
from haltwatch_server.worker.jobs.budgets import PERIOD_RESET_JOB
from haltwatch_server.worker.jobs.channels import CHANNELS_CLEANUP_JOB
from haltwatch_server.worker.jobs.detection import HEALTH_SWEEP_JOB
from haltwatch_server.worker.jobs.fx import make_fx_job
from haltwatch_server.worker.jobs.leases import EXPIRE_LEASES_JOB
from haltwatch_server.worker.jobs.partitions import PARTITIONS_JOB
from haltwatch_server.worker.jobs.prices import http_fetcher, make_prices_job
from haltwatch_server.worker.jobs.runs import CLOSE_ABANDONED_JOB
from haltwatch_server.worker.jobs.sessions import SESSIONS_PURGE_JOB
from haltwatch_server.worker.loop import Worker
from haltwatch_server.worker.registry import JobRegistry

log = structlog.get_logger(__name__)


def build_registry(settings: Settings | None = None) -> JobRegistry:
    prices_url = settings.prices_url if settings is not None else DEFAULT_PRICES_URL
    fx_url = settings.fx_url if settings is not None else DEFAULT_FX_URL
    registry = JobRegistry()
    registry.register(PARTITIONS_JOB)
    registry.register(make_prices_job(http_fetcher(prices_url)))
    registry.register(make_fx_job(http_fetcher(fx_url)))
    registry.register(CLOSE_ABANDONED_JOB)
    registry.register(SESSIONS_PURGE_JOB)
    registry.register(EXPIRE_LEASES_JOB)
    registry.register(PERIOD_RESET_JOB)
    registry.register(HEALTH_SWEEP_JOB)
    registry.register(CHANNELS_CLEANUP_JOB)
    registry.register(APPROVALS_EXPIRE_JOB)
    registry.register(APPROVALS_WIPE_JOB)
    return registry


async def run_worker(settings: Settings) -> None:
    configure_logging(settings.log_level)
    engine = create_engine(settings.database_url)
    sessions = create_sessionmaker(engine)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows event loops have no signal handlers
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    worker = Worker(
        sessions, build_registry(settings), heartbeat_file=settings.worker_heartbeat_file
    )
    log.info("worker_started", worker_id=worker.worker_id)
    telegram: asyncio.Task[None] | None = None
    if settings.telegram_bot_token is not None:
        telegram = asyncio.create_task(
            run_telegram(settings, sessions, stop, worker_id=worker.worker_id)
        )
    else:
        try:
            await set_status(sessions, "off", detail="HALTWATCH_TELEGRAM_BOT_TOKEN is not set")
        except Exception as exc:  # Postgres may not be up yet; the job loop retries on its own
            log.warning("telegram_status_failed", error=safe_error(exc))
    try:
        await worker.run_forever(stop)
    finally:
        stop.set()
        if telegram is not None:
            await asyncio.gather(telegram, return_exceptions=True)
        await engine.dispose()
        log.info("worker_stopped", worker_id=worker.worker_id)
