import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    AuditLog,
    Organization,
    Run,
    Span,
    User,
    Workspace,
    WorkspaceMember,
)
from haltwatch_server.ingest.otlp import parse_json
from haltwatch_server.ingest.writer import ingest
from haltwatch_server.onboarding import CreatedOrg, create_org
from haltwatch_server.pricing.lookup import PriceBook
from otlp_helpers import body, export, model_span, new_span_id, new_trace_id

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def committed_org(committed_sessions: Sessions) -> AsyncIterator[CreatedOrg]:
    suffix = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Concurrency {suffix}",
            owner_email=f"c{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        await db.commit()
    yield org
    workspace_id, org_id = org.workspace_id, org.organization_id
    async with committed_sessions() as db:
        for statement in (
            delete(Span).where(Span.workspace_id == workspace_id),
            delete(Run).where(Run.workspace_id == workspace_id),
            delete(Agent).where(Agent.workspace_id == workspace_id),
            delete(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id),
            delete(AuditLog).where(AuditLog.organization_id == org_id),
            delete(Workspace).where(Workspace.id == workspace_id),
            delete(User).where(User.organization_id == org_id),
            delete(Organization).where(Organization.id == org_id),
        ):
            await db.execute(statement)
        await db.commit()


async def test_concurrent_batches_for_one_run_keep_exact_totals(
    committed_sessions: Sessions, committed_org: CreatedOrg
) -> None:
    trace, root = new_trace_id(), new_span_id()
    unique = [
        export(*[model_span(trace, parent=root, tokens_in=10, tokens_out=1) for _ in range(10)])
        for _ in range(10)
    ]
    batches = unique + unique  # the second half repeats the first, racing with it
    book = PriceBook([])

    async def send_one(payload: dict[str, object]) -> None:
        async with committed_sessions() as db:
            await ingest(
                db,
                workspace_id=committed_org.workspace_id,
                resources=parse_json(body(payload)),
                prices=book,
                now=utcnow(),
            )
            await db.commit()

    await asyncio.gather(*(send_one(payload) for payload in batches))
    async with committed_sessions() as db:
        run = (await db.scalars(select(Run).where(Run.trace_id == trace))).one()
        agents = list(
            await db.scalars(select(Agent).where(Agent.workspace_id == committed_org.workspace_id))
        )
    assert (run.model_calls, run.tokens_in, run.tokens_out) == (100, 1000, 100)
    assert len(agents) == 1
