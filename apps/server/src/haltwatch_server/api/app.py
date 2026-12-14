"""The FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from haltwatch_server.api import (
    agent,
    agent_health,
    api_keys,
    approvals,
    auth,
    budgets,
    channels,
    commands,
    control,
    events,
    health,
    incidents,
    org,
    prices,
    telemetry,
    tool_rules,
    workspaces,
)
from haltwatch_server.api.deps import parse_trusted_proxies
from haltwatch_server.api.errors import install_error_handlers, install_middleware
from haltwatch_server.api.spa import Dashboard
from haltwatch_server.auth.ratelimit import LoginRateLimiter, OncePerWindow
from haltwatch_server.config import Settings, get_settings
from haltwatch_server.db.engine import create_engine, create_sessionmaker
from haltwatch_server.db.timing import install_sql_timing
from haltwatch_server.live.hub import ChangeHub
from haltwatch_server.live.stream import StreamTiming
from haltwatch_server.logging import configure_logging
from haltwatch_server.pricing.lookup import PriceCache
from haltwatch_server.ratelimit.bucket import TokenBucketLimiter, per_process, per_process_count


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    trusted_proxies = parse_trusted_proxies(settings.trusted_proxies)
    configure_logging(settings.log_level)
    engine = create_engine(settings.database_url)
    if settings.sql_timing:
        install_sql_timing(engine)
    hub = ChangeHub.for_database(settings.database_url)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()
            await engine.dispose()

    app = FastAPI(
        title="Haltwatch",
        version="0.0.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.api_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.api_docs else None,
    )
    app.state.settings = settings
    app.state.trusted_proxies = trusted_proxies
    app.state.engine = engine
    app.state.sessionmaker = create_sessionmaker(engine)
    # Limiters live in each process. Security limits are split across the workers so the
    # whole API keeps them; throughput limits are per process.
    workers = settings.api_workers
    app.state.login_limiter = LoginRateLimiter(max_failures=per_process_count(5, workers))
    app.state.login_ip_limiter = LoginRateLimiter(
        max_failures=per_process_count(30, workers), window_seconds=900
    )
    app.state.password_limiter = LoginRateLimiter(
        max_failures=per_process_count(5, workers), window_seconds=900
    )
    # Per process: with several workers a burst may write one audit row per worker.
    app.state.login_audit_gate = OncePerWindow(window_seconds=60)
    control_rate = settings.control_rate
    app.state.control_limiter = TokenBucketLimiter(rate=control_rate, capacity=control_rate * 10)
    # About ten concurrent approval waits per key, each polling every 2 s.
    approval_rate = settings.approval_rate
    app.state.approval_limiter = TokenBucketLimiter(rate=approval_rate, capacity=approval_rate * 6)
    ingest_rate = settings.ingest_rate
    app.state.ingest_limiter = TokenBucketLimiter(rate=ingest_rate, capacity=ingest_rate * 10)
    app.state.link_code_limiter = TokenBucketLimiter(
        rate=per_process(10 / 3600, workers), capacity=per_process_count(10, workers)
    )
    app.state.test_message_limiter = TokenBucketLimiter(
        rate=per_process(5 / 600, workers), capacity=per_process_count(5, workers)
    )
    app.state.price_cache = PriceCache()
    app.state.hub = hub
    app.state.stream_timing = StreamTiming()
    app.state.dashboard = (
        Dashboard(settings.dashboard_dist) if settings.dashboard_dist is not None else None
    )

    install_middleware(app)
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(workspaces.router)
    app.include_router(org.router)
    app.include_router(api_keys.router)
    app.include_router(agent.router)
    app.include_router(control.router)
    app.include_router(budgets.router)
    app.include_router(commands.router)
    app.include_router(agent_health.router)
    app.include_router(agent_health.preview_router)
    app.include_router(incidents.router)
    app.include_router(tool_rules.router)
    app.include_router(approvals.router)
    app.include_router(channels.router)
    app.include_router(telemetry.router)
    app.include_router(events.router)
    app.include_router(prices.router)
    return app
