"""Races between taps, dashboard commands, the sender and incident writers, on committed data.

A Postgres "deadlock detected" in any of these is a lock-order bug, never something to retry."""

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from conftest import DEFAULT_PASSWORD
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Command, Incident, IncidentEvent, Notification, User
from haltwatch_server.notify import actions
from haltwatch_server.notify import sender as sender_module
from haltwatch_server.notify.channel import ChatSender
from haltwatch_server.notify.render import draft_incident, load_view, with_tokens
from haltwatch_server.notify.sender import Dispatcher, SenderConfig
from haltwatch_server.onboarding import CreatedOrg, create_org
from haltwatch_server.policy.control import issue_command
from haltwatch_server.policy.incidents import acknowledge_incident, open_incident
from haltwatch_server.telegram.fake import FAKE_TOKEN
from helpers import make_agent, make_channel, purge_org
from telegram_helpers import fake_channel

Sessions = async_sessionmaker[AsyncSession]
HOLD_SECONDS = 0.3  # long enough for the other sides to reach their first lock


class Mono:
    """A monotonic clock where every call is past the per-chat pacing."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 2.0
        return self.t


async def _org(db: AsyncSession, label: str) -> CreatedOrg:
    suffix = uuid.uuid4().hex[:8]
    return await create_org(
        db,
        name=f"{label} {suffix}",
        owner_email=f"{label.lower().replace(' ', '-')}{suffix}@example.com",
        workspace_name="Main",
        password=DEFAULT_PASSWORD,
    )


async def _paused_by_loop(db: AsyncSession, org: CreatedOrg) -> tuple[Agent, Incident]:
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="loop_detected",
        severity="critical",
        summary="Loop",
        details={},
        now=utcnow(),
        agent_id=agent.id,
    )
    await issue_command(
        db,
        agent,
        "pause",
        source="system",
        issued_by=None,
        reason=None,
        idempotency_key=None,
        now=utcnow(),
        incident_id=incident.id,
        cause="loop",
    )
    return agent, incident


async def _purge(sessions: Sessions, org: CreatedOrg) -> None:
    async with sessions() as db:
        await purge_org(db, org)
        await db.commit()


async def _resumes(db: AsyncSession, agent_id: uuid.UUID) -> int | None:
    return await db.scalar(
        select(func.count())
        .select_from(Command)
        .where(Command.agent_id == agent_id, Command.type == "resume")
    )


async def test_a_tap_racing_a_dashboard_resume_changes_state_once(
    committed_sessions: Sessions,
) -> None:
    async with committed_sessions() as db:
        org = await _org(db, "Race")
        channel = await make_channel(db, org.owner_id)
        agent, incident = await _paused_by_loop(db, org)
        note = await db.scalar(select(Notification).where(Notification.incident_id == incident.id))
        assert note is not None
        note.status, note.external_message_id = "sent", "100"
        now = utcnow()
        view = await load_view(db, note, public_url=None, now=now)
        msg = await with_tokens(db, draft_incident(view, now), note.id, view, now)
        resume = next(a.data[2:] for row in msg.actions for a in row if a.kind == "resume")
        await db.commit()
    sender = ChatSender("telegram", channel.address, channel.address, None, True)
    try:

        async def tap() -> str:
            async with committed_sessions() as db:
                answer = await actions.handle_tap(db, sender, resume, utcnow())
                await db.commit()
                return answer

        async def dashboard() -> None:
            async with committed_sessions() as db:
                owner = await db.get(User, org.owner_id)
                target = await db.get(Agent, agent.id)
                assert owner is not None and target is not None
                await issue_command(
                    db,
                    target,
                    "resume",
                    source="dashboard",
                    issued_by=owner,
                    reason=None,
                    idempotency_key=f"race-{uuid.uuid4().hex}",
                    now=utcnow(),
                )
                await db.commit()

        results = await asyncio.gather(tap(), dashboard())
        async with committed_sessions() as db:
            assert await _resumes(db, agent.id) == 1
            assert results[0].startswith(("Resumed.", "Already resumed"))
            messages = list(
                await db.scalars(
                    select(IncidentEvent.message).where(IncidentEvent.incident_id == incident.id)
                )
            )
            assert sum(m.startswith(f"Resumed by {org.owner_email}") for m in messages) == 1
    finally:
        await _purge(committed_sessions, org)


async def test_concurrent_events_queue_one_alert_per_channel(
    committed_sessions: Sessions,
) -> None:
    async with committed_sessions() as db:
        org = await _org(db, "Dup")
        await make_channel(db, org.owner_id)
        await db.commit()
    dedupe = f"dead:race:{uuid.uuid4().hex}"
    try:

        async def opener() -> None:
            async with committed_sessions() as db:
                await open_incident(
                    db,
                    workspace_id=org.workspace_id,
                    type="agent_dead",
                    severity="critical",
                    summary="Dead",
                    details={},
                    now=utcnow(),
                    dedupe_key=dedupe,
                )
                await db.commit()

        await asyncio.gather(*(opener() for _ in range(10)))
        async with committed_sessions() as db:
            alerts = await db.scalar(
                select(func.count())
                .select_from(Notification)
                .where(Notification.kind == "alert", Notification.workspace_id == org.workspace_id)
            )
            assert alerts == 1
    finally:
        await _purge(committed_sessions, org)


async def test_taps_racing_the_sender_re_rendering_the_same_messages(
    committed_sessions: Sessions,
) -> None:
    """The sender re-renders (voids and mints tokens on) the very messages being tapped, and
    an acknowledgement marks them again. Lock orders: tap agent → incident → notification →
    token; sender agent (key share) → incident → notification → tokens; acknowledge incident →
    notification. No deadlock, one command per agent at most, and the sender records no error."""
    agents_count = 4
    async with committed_sessions() as db:
        org = await _org(db, "Sender race")
        channel = await make_channel(db, org.owner_id)
        pairs = [await _paused_by_loop(db, org) for _ in range(agents_count)]
        await db.commit()
    sender = ChatSender("telegram", channel.address, channel.address, None, True)
    try:
        async with fake_channel() as (fake, tg):
            dispatcher = Dispatcher(
                committed_sessions, tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
            )
            await dispatcher.pass_once()
            sent = fake.sent("sendMessage")
            assert len(sent) == agents_count
            resumes = [
                next(
                    b["callback_data"][2:]
                    for b in message["reply_markup"]["inline_keyboard"][0]
                    if b["text"] == "Resume"
                )
                for message in sent
            ]
            async with committed_sessions() as db:  # every sent message looks stale
                await db.execute(
                    update(Notification)
                    .where(Notification.workspace_id == org.workspace_id)
                    .values(sync_pending=True, content_hash="stale", run_after=utcnow())
                )
                await db.commit()

            async def tap(token: str) -> str:
                async with committed_sessions() as db:
                    answer = await actions.handle_tap(db, sender, token, utcnow())
                    await db.commit()
                    return answer

            async def acknowledge(incident_id: uuid.UUID) -> None:
                async with committed_sessions() as db:
                    incident = await db.get(Incident, incident_id)
                    owner = await db.get(User, org.owner_id)
                    assert incident is not None and owner is not None
                    await acknowledge_incident(db, incident, owner, utcnow())
                    await db.commit()

            with capture_logs() as logs:
                answers = await asyncio.gather(
                    *(tap(token) for token in resumes),
                    dispatcher.pass_once(),
                    *(acknowledge(incident.id) for _, incident in pairs),
                    dispatcher.pass_once(),
                )
            assert [entry for entry in logs if entry["log_level"] == "error"] == []
            for answer in answers[:agents_count]:
                assert answer in (actions.DONE["resume"], actions.OUT_OF_DATE), answer

            # Settle: every message ends up showing the current state.
            for _ in range(3):
                await dispatcher.pass_once()
        async with committed_sessions() as db:
            for (agent, _), answer in zip(pairs, answers[:agents_count], strict=True):
                resumed = await _resumes(db, agent.id)
                assert resumed == (1 if answer == actions.DONE["resume"] else 0)
            rows = list(
                await db.scalars(
                    select(Notification).where(Notification.workspace_id == org.workspace_id)
                )
            )
            assert rows and all(row.last_error is None for row in rows)
            assert all(row.status == "sent" and not row.sync_pending for row in rows)
    finally:
        await _purge(committed_sessions, org)


@pytest.mark.parametrize("first", ["tap", "sender"])
async def test_a_tap_and_the_sender_holding_their_locks_wait_for_each_other(
    committed_sessions: Sessions, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Forced interleaving: one side pauses while holding its row locks, the others start.

    - "tap": the tap holds agent → incident → notification and pauses before the token row,
      while the sender re-renders that message and an acknowledgement marks it.
    - "sender": the sender's phase A holds agent → incident → notification and pauses before
      voiding the message's tokens, while the tap and the acknowledgement start.
    Either way everyone waits in the same order: no deadlock, no error."""
    async with committed_sessions() as db:
        org = await _org(db, f"Hold {first}")
        channel = await make_channel(db, org.owner_id)
        agent, incident = await _paused_by_loop(db, org)
        await db.commit()
    sender = ChatSender("telegram", channel.address, channel.address, None, True)
    try:
        async with fake_channel() as (fake, tg):
            dispatcher = Dispatcher(
                committed_sessions, tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono()
            )
            await dispatcher.pass_once()
            [alert] = fake.sent("sendMessage")
            resume = next(
                b["callback_data"][2:]
                for b in alert["reply_markup"]["inline_keyboard"][0]
                if b["text"] == "Resume"
            )
            async with committed_sessions() as db:  # the sent message looks stale
                await db.execute(
                    update(Notification)
                    .where(Notification.incident_id == incident.id)
                    .values(sync_pending=True, content_hash="stale", run_after=utcnow())
                )
                await db.commit()

            held = asyncio.Event()

            if first == "tap":
                real_find = actions.find_for_update

                async def find_holding(db: AsyncSession, token: str) -> Any:
                    held.set()
                    await asyncio.sleep(HOLD_SECONDS)
                    return await real_find(db, token)

                monkeypatch.setattr(actions, "find_for_update", find_holding)
            else:
                real_with_tokens = sender_module.with_tokens

                async def with_tokens_holding(*args: Any, **kwargs: Any) -> Any:
                    if not held.is_set():
                        held.set()
                        await asyncio.sleep(HOLD_SECONDS)
                    return await real_with_tokens(*args, **kwargs)

                monkeypatch.setattr(sender_module, "with_tokens", with_tokens_holding)

            async def tap() -> str:
                if first != "tap":
                    await held.wait()
                async with committed_sessions() as db:
                    answer = await actions.handle_tap(db, sender, resume, utcnow())
                    await db.commit()
                    return answer

            async def send() -> int:
                if first != "sender":
                    await held.wait()
                return await dispatcher.pass_once()

            async def acknowledge() -> None:
                await held.wait()
                async with committed_sessions() as db:
                    row = await db.get(Incident, incident.id)
                    owner = await db.get(User, org.owner_id)
                    assert row is not None and owner is not None
                    await acknowledge_incident(db, row, owner, utcnow())
                    await db.commit()

            with capture_logs() as logs:
                answer, _, _ = await asyncio.gather(tap(), send(), acknowledge())
            monkeypatch.undo()
            assert [entry for entry in logs if entry["log_level"] == "error"] == []
            if first == "tap":
                assert answer == actions.DONE["resume"]
            else:
                assert answer == actions.OUT_OF_DATE  # the sender voided the token it drew
            for _ in range(3):  # settle
                await dispatcher.pass_once()
            last = fake.sent("editMessageText")[-1]
            buttons = [b["text"] for b in last["reply_markup"]["inline_keyboard"][0]]
            # A loop incident offers Kill on an active agent, Resume and Kill on a paused one.
            assert buttons == (["Kill"] if first == "tap" else ["Resume", "Kill"])
        async with committed_sessions() as db:
            assert await _resumes(db, agent.id) == (1 if first == "tap" else 0)
            rows = list(
                await db.scalars(
                    select(Notification).where(Notification.incident_id == incident.id)
                )
            )
            assert all(row.last_error is None and not row.sync_pending for row in rows)
    finally:
        await _purge(committed_sessions, org)
