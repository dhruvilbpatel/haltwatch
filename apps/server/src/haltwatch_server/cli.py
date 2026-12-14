"""The `haltwatch` command."""

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Callable, Sequence

from haltwatch_server.config import get_settings
from haltwatch_server.db.engine import create_engine, create_sessionmaker
from haltwatch_server.onboarding import OnboardingError, create_org


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="haltwatch", description="Haltwatch server commands")
    commands = parser.add_subparsers(dest="command", required=True)

    org = commands.add_parser(
        "create-org", help="Create an organization with its owner and first workspace"
    )
    org.add_argument("--name", required=True, help="Organization name")
    org.add_argument("--owner-email", required=True, help="The owner's sign-in email")
    org.add_argument("--workspace", required=True, help="Name of the first workspace")
    org.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the owner's password from standard input instead of prompting",
    )
    commands.add_parser(
        "migrate", help="Upgrade the database schema, then load bundled model prices if none exist"
    )
    demo = commands.add_parser(
        "demo-seed", help="Create the demo organization, login, agent key and demo agents"
    )
    demo.add_argument(
        "--secrets-dir", default="/demo-secrets", help="Where to write api_key and login.txt"
    )
    commands.add_parser("worker", help="Run the background worker")
    commands.add_parser("api", help="Run the API server")
    return parser


def prompt_new_password(getpass_fn: Callable[[str], str] = getpass.getpass) -> str:
    first = getpass_fn("Owner password: ")
    second = getpass_fn("Repeat password: ")
    if first != second:
        raise OnboardingError("Passwords don't match")
    return first


async def _create_org(args: argparse.Namespace, password: str) -> None:
    engine = create_engine(get_settings().database_url)
    try:
        async with create_sessionmaker(engine)() as db:
            created = await create_org(
                db,
                name=args.name,
                owner_email=args.owner_email,
                workspace_name=args.workspace,
                password=password,
            )
    finally:
        await engine.dispose()
    print(f"Created organization {args.name!r} ({created.organization_id})")
    print(f"  owner:     {created.owner_email}")
    print(f"  workspace: {args.workspace!r} ({created.workspace_id})")


async def _load_reference_data(database_url: str) -> tuple[int, int]:
    from haltwatch_server.clock import utcnow
    from haltwatch_server.fx.snapshot import load_fx_snapshot_if_empty
    from haltwatch_server.pricing.snapshot import load_snapshot_if_empty
    from haltwatch_server.worker.jobs.partitions import create_upcoming_partitions

    engine = create_engine(database_url)
    try:
        async with create_sessionmaker(engine)() as db:
            await create_upcoming_partitions(db, utcnow().date())
            prices = await load_snapshot_if_empty(db)
            rates = await load_fx_snapshot_if_empty(db)
            await db.commit()
    finally:
        await engine.dispose()
    return prices, rates


def read_password_stdin() -> str:
    return sys.stdin.readline().rstrip("\r\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "create-org":
        try:
            password = read_password_stdin() if args.password_stdin else prompt_new_password()
            asyncio.run(_create_org(args, password))
        except OnboardingError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "migrate":
        from alembic import command

        from haltwatch_server.db.migrations import alembic_config

        settings = get_settings()
        # Alembic's env.py runs its own event loop, so upgrade before asyncio.run.
        command.upgrade(alembic_config(settings.database_url), "head")
        prices, rates = asyncio.run(_load_reference_data(settings.database_url))
        print(
            f"Database is at the newest migration; loaded {prices} model prices "
            f"and {rates} exchange rates"
        )
        return 0
    if args.command == "demo-seed":
        from pathlib import Path

        from haltwatch_server.demo.seed import SeedRefused, check_demo_flag, run_demo_seed

        try:
            check_demo_flag()
            result = asyncio.run(
                run_demo_seed(
                    get_settings().database_url,
                    secrets_dir=Path(args.secrets_dir),
                    public_url=os.environ.get("HALTWATCH_DEMO_PUBLIC_URL", "http://127.0.0.1:8180"),
                )
            )
        except SeedRefused as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(
            f"Demo ready: organization {'created' if result.created_org else 'already there'}, "
            f"agent key {'created' if result.created_key else 'kept'}, "
            f"{result.agents_created} agents added"
        )
        return 0
    if args.command == "worker":
        from haltwatch_server.worker.main import run_worker

        asyncio.run(run_worker(get_settings()))
        return 0
    if args.command == "api":
        import uvicorn

        from haltwatch_server.logging import uvicorn_log_config

        settings = get_settings()
        uvicorn.run(
            "haltwatch_server.api.app:create_app",
            factory=True,
            host=settings.api_host,
            port=settings.api_port,
            workers=settings.api_workers,
            # client_ip() is the one place X-Forwarded-For is read (HALTWATCH_TRUSTED_PROXIES).
            proxy_headers=False,
            # SSE streams never end on their own; browsers reconnect, so do not wait for them.
            timeout_graceful_shutdown=5,
            # JSON lines only: uvicorn's own lines through the JSON formatter, and one
            # "request" line per request from the middleware instead of the access log.
            log_config=uvicorn_log_config(settings.log_level),
            access_log=False,
        )
        return 0
    return 2
