import httpx
import structlog
from sqlalchemy import text
from structlog.testing import capture_logs

from haltwatch_server.api.app import create_app
from haltwatch_server.config import Settings
from haltwatch_server.db.engine import create_engine
from haltwatch_server.db.timing import install_sql_timing


async def test_sql_timing_logs_each_statement_with_its_request(test_database_url: str) -> None:
    engine = create_engine(test_database_url)
    install_sql_timing(engine)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 0"))  # connect before capturing
            structlog.contextvars.bind_contextvars(request_id="r1")
            try:
                with capture_logs() as logs:
                    await conn.execute(text("SELECT 1"))
            finally:
                structlog.contextvars.unbind_contextvars("request_id")
    finally:
        await engine.dispose()
    [event] = [e for e in logs if e["event"] == "sql_statement"]
    assert event["request_id"] == "r1"
    assert event["ms"] >= 0
    assert "SELECT 1" in event["statement"]


async def test_sql_timing_is_off_by_default(settings: Settings) -> None:
    assert settings.sql_timing is False
    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with capture_logs() as logs:
                assert (await client.get("/readyz")).status_code == 200
    finally:
        await app.state.engine.dispose()
    assert not [e for e in logs if e["event"] == "sql_statement"]
