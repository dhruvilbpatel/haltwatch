"""Races on approval requests, on committed data. A "deadlock detected" is a lock-order bug."""

import asyncio
import uuid
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, ApprovalRequest, Notification, User
from haltwatch_server.notify import actions
from haltwatch_server.notify.approvals import load_approval_view
from haltwatch_server.notify.channel import ChatSender
from haltwatch_server.notify.render import approval_with_tokens, draft_approval
from haltwatch_server.onboarding import CreatedOrg, create_org
from haltwatch_server.policy.approvals import CallIn, decide, expire_due, request_approval
from haltwatch_server.policy.control import issue_command
from helpers import make_agent, make_channel, make_rule, purge_org

Sessions = async_sessionmaker[AsyncSession]


async def _org(db: AsyncSession, label: str) -> CreatedOrg:
    suffix = uuid.uuid4().hex[:8]
    return await create_org(
        db,
        name=f"{label} {suffix}",
        owner_email=f"{label.lower().replace(' ', '-')}{suffix}@example.com",
        workspace_name="Main",
        password=DEFAULT_PASSWORD,
    )


async def _purge(sessions: Sessions, org: CreatedOrg) -> None:
    async with sessions() as db:
        await purge_org(db, org)
        await db.commit()


async def _world(sessions: Sessions, label: str, timeout_s: int = 600):  # type: ignore[no-untyped-def]
    async with sessions() as db:
        org = await _org(db, label)
        agent = await make_agent(db, org.workspace_id, connection="sdk")
        await make_rule(db, agent, timeout_s=timeout_s)
        channel = await make_channel(db, org.owner_id)
        await db.commit()
    return org, agent.id, channel


async def test_identical_creates_make_one_request(committed_sessions: Sessions) -> None:
    org, agent_id, _ = await _world(committed_sessions, "Twins")
    try:

        async def create() -> uuid.UUID | None:
            async with committed_sessions() as db:
                agent = await db.get(Agent, agent_id)
                assert agent is not None
                answer = await request_approval(
                    db, agent, CallIn("send_email", "same", {}, uuid.uuid4()), utcnow()
                )
                await db.commit()
                return answer.id

        ids = await asyncio.gather(*(create() for _ in range(8)))
        assert len(set(ids)) == 1
        async with committed_sessions() as db:
            count = await db.scalar(
                select(func.count())
                .select_from(ApprovalRequest)
                .where(ApprovalRequest.agent_id == agent_id)
            )
            assert count == 1
    finally:
        await _purge(committed_sessions, org)


async def test_a_tap_racing_a_dashboard_decision_ends_once(committed_sessions: Sessions) -> None:
    org, agent_id, channel = await _world(committed_sessions, "Tap race")
    try:
        async with committed_sessions() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            now = utcnow()
            answer = await request_approval(
                db, agent, CallIn("send_email", "fp", {}, uuid.uuid4()), now
            )
            note = await db.scalar(
                select(Notification).where(Notification.approval_request_id == answer.id)
            )
            assert note is not None
            note.status, note.external_message_id = "sent", "100"
            view = await load_approval_view(db, note, public_url=None, now=now)
            msg = await approval_with_tokens(db, draft_approval(view, now), note.id, view, now)
            approve = next(a.data[2:] for row in msg.actions for a in row if a.kind == "approve")
            await db.commit()
        assert answer.id is not None
        request_id = answer.id
        sender = ChatSender("telegram", channel.address, channel.address, None, True)

        async def tap() -> str:
            async with committed_sessions() as db:
                text = await actions.handle_tap(db, sender, approve, utcnow())
                await db.commit()
                return text

        async def dashboard() -> bool:
            async with committed_sessions() as db:
                owner = await db.get(User, org.owner_id)
                assert owner is not None
                decision = await decide(
                    db, request_id, "denied", user=owner, via="dashboard", reason=None, now=utcnow()
                )
                await db.commit()
                return decision.changed

        tapped, denied = await asyncio.gather(tap(), dashboard())
        async with committed_sessions() as db:
            request = await db.get(ApprovalRequest, request_id)
            assert request is not None and request.status in ("approved", "denied")
            if request.status == "approved":
                assert tapped.startswith("Approved.") and not denied
            else:
                assert denied and tapped.startswith("Already denied")
    finally:
        await _purge(committed_sessions, org)


async def test_decide_racing_expiry_and_kill(committed_sessions: Sessions) -> None:
    org, agent_id, _ = await _world(committed_sessions, "Three way", timeout_s=60)
    try:
        async with committed_sessions() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            start = utcnow() - timedelta(seconds=59)
            answer = await request_approval(
                db, agent, CallIn("send_email", "fp", {}, uuid.uuid4()), start
            )
            await db.commit()
        assert answer.id is not None
        request_id = answer.id
        moment = start + timedelta(seconds=60)

        async def approve() -> None:
            async with committed_sessions() as db:
                owner = await db.get(User, org.owner_id)
                assert owner is not None
                await decide(
                    db, request_id, "approved", user=owner, via="dashboard", reason=None, now=moment
                )
                await db.commit()

        async def expire() -> None:
            async with committed_sessions() as db:
                await expire_due(db, moment)
                await db.commit()

        async def kill() -> None:
            async with committed_sessions() as db:
                owner = await db.get(User, org.owner_id)
                agent = await db.get(Agent, agent_id)
                assert owner is not None and agent is not None
                await issue_command(
                    db,
                    agent,
                    "kill",
                    source="dashboard",
                    issued_by=owner,
                    reason=None,
                    idempotency_key=f"k-{uuid.uuid4().hex}",
                    now=moment,
                )
                await db.commit()

        await asyncio.gather(approve(), expire(), kill())
        async with committed_sessions() as db:
            request = await db.get(ApprovalRequest, request_id)
            assert request is not None and request.status in ("expired", "denied")
    finally:
        await _purge(committed_sessions, org)
