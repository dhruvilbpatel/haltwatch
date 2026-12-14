import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ApprovalRequest, Job
from haltwatch_server.policy.approvals import CallIn, request_approval
from haltwatch_server.worker.jobs.approvals import (
    APPROVALS_EXPIRE_JOB,
    APPROVALS_WIPE_JOB,
    expire_approvals,
)
from helpers import make_agent, make_rule


async def test_schedules() -> None:
    now = utcnow()
    assert APPROVALS_EXPIRE_JOB.next_run is not None and APPROVALS_WIPE_JOB.next_run is not None
    assert APPROVALS_EXPIRE_JOB.next_run(now) == now + timedelta(seconds=15)
    assert APPROVALS_WIPE_JOB.next_run(now) == now + timedelta(days=1)


async def test_the_expire_job_expires_overdue_requests(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await make_rule(db, agent, timeout_s=60)
    past = utcnow() - timedelta(minutes=5)
    answer = await request_approval(db, agent, CallIn("send_email", "fp", {}, uuid.uuid4()), past)
    await expire_approvals(db, Job(kind="approvals.expire", payload={}))
    request = await db.get(ApprovalRequest, answer.id, populate_existing=True)
    assert request is not None and request.status == "expired"
