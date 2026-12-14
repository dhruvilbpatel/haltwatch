"""Start Haltwatch for the dashboard's Playwright tests.

Resets a *_test database, migrates it, seeds an owner and a viewer, then runs the worker
and the API (serving the built dashboard). Playwright starts this as its web server.
"""

import asyncio
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "apps" / "dashboard" / "dist"
PORT = os.environ.get("E2E_PORT", "8090")
OWNER_EMAIL = "owner@e2e.example.com"
VIEWER_EMAIL = "viewer@e2e.example.com"
FAKE_PORT = os.environ.get("FAKE_TELEGRAM_PORT", "8091")
# Test-only; mirrors haltwatch_server.telegram.fake.FAKE_TOKEN. The fake Bot API accepts it only.
FAKE_TOKEN = "123456:TEST-token-for-fake-bot-api-000000"
PASSWORD = "e2e password one"  # test-only; mirrored in apps/dashboard/e2e/helpers.ts


def database_url() -> str:
    url = os.environ.get("E2E_DATABASE_URL") or os.environ.get("TEST_DATABASE_URL")
    if not url:
        sys.exit("Set E2E_DATABASE_URL (or TEST_DATABASE_URL) to a database ending in _test")
    if not (make_url(url).database or "").endswith("_test"):
        sys.exit("The end-to-end database must end in _test: its schema is dropped")
    return url


async def reset_schema(url: str) -> None:
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()


async def seed(url: str) -> None:
    from haltwatch_server.auth.passwords import hash_password
    from haltwatch_server.db.engine import create_engine, create_sessionmaker
    from haltwatch_server.db.models import User, WorkspaceMember
    from haltwatch_server.onboarding import create_org

    engine = create_engine(url)
    async with create_sessionmaker(engine)() as db:
        org = await create_org(
            db, name="E2E", owner_email=OWNER_EMAIL, workspace_name="Main", password=PASSWORD
        )
        viewer = User(
            organization_id=org.organization_id,
            email=VIEWER_EMAIL,
            password_hash=hash_password(PASSWORD),
            role="member",
        )
        db.add(viewer)
        await db.flush()
        db.add(WorkspaceMember(workspace_id=org.workspace_id, user_id=viewer.id, role="viewer"))
        await db.commit()
    await engine.dispose()


def wait_for_fake() -> None:
    url = f"http://127.0.0.1:{FAKE_PORT}/_fake/messages"
    deadline = time.monotonic() + 10
    while True:
        try:
            with urllib.request.urlopen(url, timeout=1):  # noqa: S310 - fixed local URL
                return
        except OSError:
            if time.monotonic() > deadline:
                sys.exit("The fake Telegram Bot API did not start within 10 seconds")
            time.sleep(0.2)


def main() -> None:
    url = database_url()
    if not (DIST / "index.html").is_file():
        sys.exit("Build the dashboard first: npm run build in apps/dashboard")
    # Explicit values win over the repo's .env, so this never touches the dev database.
    env = {
        **os.environ,
        "DATABASE_URL": url,
        "HALTWATCH_API_HOST": "127.0.0.1",
        "HALTWATCH_API_PORT": PORT,
        "HALTWATCH_COOKIE_SECURE": "false",
        "HALTWATCH_DASHBOARD_DIST": str(DIST),
        "HALTWATCH_WORKER_HEARTBEAT_FILE": str(ROOT / ".e2e-worker.alive"),
        "HALTWATCH_TELEGRAM_BOT_TOKEN": FAKE_TOKEN,
        "HALTWATCH_TELEGRAM_API_URL": f"http://127.0.0.1:{FAKE_PORT}",
        "FAKE_TELEGRAM_PORT": FAKE_PORT,
    }
    asyncio.run(reset_schema(url))
    subprocess.run(["haltwatch", "migrate"], env=env, check=True)
    asyncio.run(seed(url))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # let `finally` stop the worker
    fake = subprocess.Popen([sys.executable, "-m", "haltwatch_server.telegram.fake"], env=env)
    worker: subprocess.Popen[bytes] | None = None
    try:
        wait_for_fake()
        worker = subprocess.Popen(["haltwatch", "worker"], env=env)
        subprocess.run(["haltwatch", "api"], env=env, check=False)
    finally:
        if worker is not None:
            worker.terminate()
            worker.wait(timeout=10)
        fake.terminate()
        fake.wait(timeout=10)


if __name__ == "__main__":
    main()
