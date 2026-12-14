import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Incident,
    IncidentEvent,
    Notification,
    WorkspaceMember,
)
from haltwatch_server.notify import sender as sender_module
from haltwatch_server.notify.channel import Message, Unauthorized
from haltwatch_server.notify.digest import Waiting, choose_digest
from haltwatch_server.notify.sender import CLAIM_SECONDS, Dispatcher, SenderConfig
from haltwatch_server.onboarding import CreatedOrg, create_org
from haltwatch_server.policy.incidents import open_incident, resolve_incident
from haltwatch_server.telegram.fake import FAKE_TOKEN, FakeTelegram
from helpers import make_agent, make_channel, purge_org
from telegram_helpers import SameSession, fake_channel


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


async def _incident(
    db: AsyncSession, ws: uuid.UUID, *, agent_name: str | None = None, **kwargs: object
) -> Incident:
    # Agent names are unique per workspace, so tests with several incidents need several.
    agent_name = agent_name or f"worker-{uuid.uuid4().hex[:6]}"
    agent = await make_agent(db, ws, agent_name, connection="sdk")
    incident, _ = await open_incident(
        db,
        workspace_id=ws,
        type=str(kwargs.pop("type", "agent_dead")),
        severity=str(kwargs.pop("severity", "critical")),
        summary=str(kwargs.pop("summary", f"{agent_name} stopped sending check-ins")),
        details={"last_seen_at": utcnow().isoformat(), "dead_after_s": 120},
        now=utcnow(),
        agent_id=agent.id,
        **kwargs,  # type: ignore[arg-type]
    )
    return incident


def _dispatcher(db: AsyncSession, channel: object, mono: Clock | None = None) -> Dispatcher:
    return Dispatcher(
        SameSession(db),
        channel,  # type: ignore[arg-type]
        SenderConfig(token=FAKE_TOKEN),
        monotonic=mono or Clock(),
    )


async def _alert(db: AsyncSession, incident: Incident) -> Notification:
    row = await db.scalar(
        select(Notification).where(
            Notification.incident_id == incident.id, Notification.kind == "alert"
        )
    )
    assert row is not None
    await db.refresh(row)
    return row


async def test_an_alert_is_sent_with_buttons_and_recorded(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=7001)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        assert await _dispatcher(db, tg).pass_once() == 1
        [sent] = fake.sent("sendMessage")
        assert str(sent["chat_id"]) == "7001"
        assert "Agent stopped sending check-ins" in sent["text"]
        buttons = sent["reply_markup"]["inline_keyboard"][0]
        assert [b["text"] for b in buttons] == ["Acknowledge"]
    alert = await _alert(db, incident)
    assert (alert.status, alert.external_message_id) == ("sent", "100")
    await db.refresh(incident)
    assert incident.notified_at is not None
    events = list(
        await db.scalars(
            select(IncidentEvent.message).where(
                IncidentEvent.incident_id == incident.id, IncidentEvent.kind == "notified"
            )
        )
    )
    assert events == [f"Alert sent to {org.owner_email} on Telegram"]
    assert channel.delivery_error is None


async def test_html_in_names_is_escaped(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incident = await _incident(db, org.workspace_id, agent_name="a<b>&c")
    async with fake_channel() as (_, tg):
        await _dispatcher(db, tg).pass_once()
    assert (await _alert(db, incident)).status == "sent"


async def test_an_edit_follows_a_change_and_unchanged_content_sends_nothing(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import User
    from haltwatch_server.policy.incidents import acknowledge_incident

    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=7002)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        await dispatcher.pass_once()
        owner = await db.get(User, org.owner_id)
        assert owner is not None
        await acknowledge_incident(db, incident, owner, utcnow())
        mono.t += 2  # past the per-chat pacing
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert f"Acknowledged by {org.owner_email}" in edit["text"]
        assert edit.get("reply_markup") in (None, {"inline_keyboard": []})
        alert = await _alert(db, incident)
        alert.sync_pending = True
        await db.flush()
        mono.t += 2
        await dispatcher.pass_once()
        assert len(fake.sent("editMessageText")) == 1  # nothing changed, so no second edit
        assert (await _alert(db, incident)).sync_pending is False


async def test_rate_limits_wait_without_spending_attempts(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        fake.fail("sendMessage", status=429, description="Too Many Requests", retry_after=7)
        await _dispatcher(db, tg).pass_once()
    alert = await _alert(db, incident)
    assert (alert.status, alert.attempts) == ("pending", 0)
    assert alert.run_after > utcnow() + timedelta(seconds=5)


async def test_transient_errors_give_up_after_five_attempts(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        fake.fail("sendMessage", status=502, description="Bad Gateway", times=5)
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        for _ in range(5):
            alert = await _alert(db, incident)
            alert.run_after = utcnow() - timedelta(seconds=1)  # skip the back-off
            await db.flush()
            mono.t += 2  # and the per-chat pacing
            await dispatcher.pass_once()
    alert = await _alert(db, incident)
    assert (alert.status, alert.attempts) == ("failed", 5)
    assert alert.last_error is not None and FAKE_TOKEN not in alert.last_error
    messages = list(
        await db.scalars(
            select(IncidentEvent.message).where(
                IncidentEvent.incident_id == incident.id, IncidentEvent.kind == "notified"
            )
        )
    )
    assert any(m.startswith("Telegram delivery failed") for m in messages)


async def test_a_blocked_bot_marks_the_channel_and_skips_the_rest(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id)
    first = await _incident(db, org.workspace_id)
    second = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        fake.fail("sendMessage", status=403, description="Forbidden: bot was blocked by the user")
        await _dispatcher(db, tg).pass_once()
        assert len(fake.sent("sendMessage")) == 1
    await db.refresh(channel)
    assert channel.delivery_error is not None and channel.delivery_error_at is not None
    assert {(await _alert(db, first)).status, (await _alert(db, second)).status} == {"skipped"}


async def test_a_demoted_owner_is_skipped(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    owner = await make_user(org, workspace_role="owner")
    await make_channel(db, owner.id)
    incident = await _incident(db, org.workspace_id)
    member = await db.get(WorkspaceMember, (org.workspace_id, owner.id))
    assert member is not None
    member.role = "viewer"
    await db.flush()
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
        assert fake.sent("sendMessage") == []
    assert (await _alert(db, incident)).status == "skipped"


async def test_an_incident_resolved_before_sending_goes_out_silently(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incident = await _incident(db, org.workspace_id)
    await resolve_incident(
        db, incident, resolution="auto", now=utcnow(), message="Check-ins resumed"
    )
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
        [sent] = fake.sent("sendMessage")
        assert sent["disable_notification"] is True
        assert "Resolved: Check-ins resumed" in sent["text"]
        assert sent.get("reply_markup") is None
    replies = await db.scalars(select(Notification).where(Notification.kind == "reply"))
    assert list(replies) == []


async def test_replies_thread_under_the_alert(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=7003)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        await dispatcher.pass_once()
        await resolve_incident(
            db, incident, resolution="auto", now=utcnow(), message="Agent is sending data again"
        )
        mono.t += 2  # past the per-chat pacing
        await dispatcher.pass_once()
        replies = [m for m in fake.messages.values() if m["reply_to"] == 100]
        assert len(replies) == 1 and "Agent is sending data again" in replies[0]["text"]


async def test_pacing_sends_one_message_per_chat_per_second(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    for _ in range(3):
        await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        await dispatcher.pass_once()
        assert len(fake.sent("sendMessage")) == 1
        mono.t += 1.1
        await dispatcher.pass_once()
        assert len(fake.sent("sendMessage")) == 2


def test_choose_digest_keeps_the_most_severe_then_oldest() -> None:
    now = utcnow()
    chan = uuid.uuid4()
    rows = [
        Waiting(
            uuid.uuid4(),
            chan,
            uuid.uuid4(),
            uuid.uuid4(),
            sev,
            now + timedelta(seconds=i),
            "agent_dead",
        )
        for i, sev in enumerate(["info"] * 6 + ["critical"] * 6)
    ]
    folded = choose_digest(rows, limit=10)
    assert len(folded) == 2
    assert all(w.severity == "info" for w in folded)
    newest_infos = sorted((w for w in rows if w.severity == "info"), key=lambda w: w.opened_at)[-2:]
    assert sorted(folded, key=lambda w: w.opened_at) == newest_infos


async def test_more_than_ten_waiting_alerts_become_a_digest(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incidents = [await _incident(db, org.workspace_id) for _ in range(12)]
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
    statuses = [(await _alert(db, i)).status for i in incidents]
    assert statuses.count("digested") == 2
    digest = await db.scalar(select(Notification).where(Notification.kind == "digest"))
    assert digest is not None and digest.body is not None
    assert digest.body["title"] == "+2 more incidents in Main"
    assert "2 agent dead" in digest.body["lines"][0]
    folded = [i.id for i in incidents if (await _alert(db, i)).status == "digested"]
    noted = list(
        await db.scalars(
            select(IncidentEvent.incident_id).where(
                IncidentEvent.kind == "notified",
                IncidentEvent.message == f"Included in a digest for {org.owner_email}",
            )
        )
    )
    assert sorted(noted) == sorted(folded)


async def test_one_bad_row_does_not_stop_the_others(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=7101)
    other = await make_org()
    await make_channel(db, other.owner_id, chat_id=7102)
    bad = await _incident(db, org.workspace_id)
    good = await _incident(db, other.workspace_id)
    real = sender_module.load_view

    async def flaky(db_: AsyncSession, notification: Notification, **kw: object):  # type: ignore[no-untyped-def]
        if notification.incident_id == bad.id:
            raise RuntimeError("boom")
        return await real(db_, notification, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(sender_module, "load_view", flaky)
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
        assert len(fake.sent("sendMessage")) == 1
    assert (await _alert(db, good)).status == "sent"
    failed = await _alert(db, bad)
    assert failed.status == "pending" and failed.attempts == 1


async def test_a_failed_commit_does_not_stop_the_others(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=7201)
    other = await make_org()
    await make_channel(db, other.owner_id, chat_id=7202)
    bad_id = (await _alert(db, await _incident(db, org.workspace_id))).id
    good_id = (await _alert(db, await _incident(db, other.workspace_id))).id
    real_commit = db.commit
    commits = 0

    async def failing_commit() -> None:
        # The second commit is the first row's claim: make its flush fail inside commit(),
        # which leaves the session needing a rollback.
        nonlocal commits
        commits += 1
        if commits == 2:
            db.add(Notification(channel_id=uuid.uuid4(), kind="test", run_after=utcnow()))
        await real_commit()

    monkeypatch.setattr(db, "commit", failing_commit)
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
        assert [str(m["chat_id"]) for m in fake.sent("sendMessage")] == ["7202"]
    good = await db.get(Notification, good_id, populate_existing=True)
    bad = await db.get(Notification, bad_id, populate_existing=True)
    assert good is not None and good.status == "sent"
    assert bad is not None and (bad.status, bad.attempts) == ("pending", 1)


async def test_a_failure_while_counting_a_failure_does_not_stop_the_others(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=7301)
    other = await make_org()
    await make_channel(db, other.owner_id, chat_id=7302)
    bad = await _incident(db, org.workspace_id)
    good = await _incident(db, other.workspace_id)
    bad_id = bad.id
    real = sender_module.load_view

    async def flaky(db_: AsyncSession, notification: Notification, **kw: object):  # type: ignore[no-untyped-def]
        if notification.incident_id == bad_id:
            raise RuntimeError("boom")
        return await real(db_, notification, **kw)  # type: ignore[arg-type]

    async def broken_count(*args: object, **kwargs: object) -> None:
        raise RuntimeError("count failed too")

    monkeypatch.setattr(sender_module, "load_view", flaky)
    monkeypatch.setattr(Dispatcher, "_count_failure", broken_count)
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
        assert [str(m["chat_id"]) for m in fake.sent("sendMessage")] == ["7302"]
    assert (await _alert(db, good)).status == "sent"


async def test_unauthorized_during_an_edit_keeps_it_due_after_the_claim(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    from haltwatch_server.db.models import User
    from haltwatch_server.policy.incidents import acknowledge_incident

    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=7401)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        await _dispatcher(db, tg).pass_once()
        owner = await db.get(User, org.owner_id)
        assert owner is not None
        await acknowledge_incident(db, incident, owner, utcnow())
        await db.flush()
        real_edit = tg.edit

        async def rejected(*args: object, **kwargs: object) -> None:
            raise Unauthorized("Unauthorized: token rejected")

        monkeypatch.setattr(tg, "edit", rejected)
        with pytest.raises(Unauthorized):
            await _dispatcher(db, tg).pass_once()
        alert = await _alert(db, incident)
        assert (alert.status, alert.sync_pending) == ("sent", True)
        claimed_until = alert.run_after
        assert claimed_until > utcnow() + timedelta(seconds=CLAIM_SECONDS - 10)
        # Not due while the claim runs; due again once it lapses.
        assert await _dispatcher(db, tg).pass_once() == 0
        monkeypatch.setattr(tg, "edit", real_edit)
        later = Dispatcher(
            SameSession(db),
            tg,
            SenderConfig(token=FAKE_TOKEN),
            clock=lambda: claimed_until + timedelta(seconds=1),
        )
        assert await later.pass_once() == 1
        [edit] = fake.sent("editMessageText")
        assert f"Acknowledged by {org.owner_email}" in edit["text"]
        assert (await _alert(db, incident)).sync_pending is False


async def _committed_alert(
    sessions: async_sessionmaker[AsyncSession],
) -> tuple[CreatedOrg, str, uuid.UUID, uuid.UUID]:
    """An org with a linked owner and one open incident, really committed."""
    suffix = uuid.uuid4().hex[:8]
    async with sessions() as db:
        org = await create_org(
            db,
            name=f"Sender race {suffix}",
            owner_email=f"sender{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        channel = await make_channel(db, org.owner_id)
        incident = await _incident(db, org.workspace_id)
        alert_id = (await _alert(db, incident)).id
        await db.commit()
        return org, channel.address, incident.id, alert_id


async def _purge(sessions: async_sessionmaker[AsyncSession], org: CreatedOrg) -> None:
    async with sessions() as db:
        await purge_org(db, org)
        await db.commit()


def _to(fake: FakeTelegram, method: str, address: str) -> list[dict[str, Any]]:
    return [call for call in fake.sent(method) if str(call["chat_id"]) == address]


async def test_no_row_lock_is_held_during_the_channel_call(
    committed_sessions: async_sessionmaker[AsyncSession],
) -> None:
    org, address, _, alert_id = await _committed_alert(committed_sessions)
    try:
        async with fake_channel() as (fake, tg):
            real_send = tg.send
            errors: list[BaseException] = []

            async def send_while_marking(address: str, msg: Message, *, silent: bool) -> str:
                # An incident change marks the alert for an edit while the call is in flight.
                try:
                    async with committed_sessions() as other:
                        await other.execute(text("SET LOCAL lock_timeout = '1s'"))
                        await other.execute(
                            text("UPDATE notifications SET sync_pending = true WHERE id = :id"),
                            {"id": alert_id},
                        )
                        await other.commit()
                except Exception as exc:  # a lock timeout fails the test below
                    errors.append(exc)
                return await real_send(address, msg, silent=silent)

            tg.send = send_while_marking
            dispatcher = Dispatcher(committed_sessions, tg, SenderConfig(token=FAKE_TOKEN))
            await dispatcher.pass_once()
            assert len(_to(fake, "sendMessage", address)) == 1
        assert errors == []
        async with committed_sessions() as db:
            alert = await db.get(Notification, alert_id)
            assert alert is not None
            assert (alert.status, alert.sync_pending) == ("sent", True)  # the mark survived
    finally:
        await _purge(committed_sessions, org)


async def test_an_edit_marked_during_the_edit_call_is_edited_again(
    committed_sessions: async_sessionmaker[AsyncSession],
) -> None:
    from haltwatch_server.db.models import User
    from haltwatch_server.policy.incidents import acknowledge_incident

    org, address, incident_id, alert_id = await _committed_alert(committed_sessions)
    try:
        async with fake_channel() as (fake, tg):
            mono = Clock()
            dispatcher = Dispatcher(
                committed_sessions, tg, SenderConfig(token=FAKE_TOKEN), monotonic=mono
            )
            await dispatcher.pass_once()
            assert len(_to(fake, "sendMessage", address)) == 1
            async with committed_sessions() as db:  # make the sent message look stale
                await db.execute(
                    text(
                        "UPDATE notifications SET sync_pending = true, content_hash = 'stale',"
                        # Due a minute ago by the database's clock: the dispatcher compares
                        # with the app's clock, which may run behind (Postgres in WSL/Docker).
                        " run_after = now() - interval '1 minute' WHERE id = :id"
                    ),
                    {"id": alert_id},
                )
                await db.commit()
            real_edit = tg.edit
            errors: list[BaseException] = []

            async def edit_while_acknowledging(address: str, message_id: str, msg: Message) -> None:
                # Someone acknowledges while the edit is in flight: a real _mark_sync.
                try:
                    async with committed_sessions() as other:
                        await other.execute(text("SET LOCAL lock_timeout = '1s'"))
                        incident = await other.get(Incident, incident_id)
                        owner = await other.get(User, org.owner_id)
                        assert incident is not None and owner is not None
                        await acknowledge_incident(other, incident, owner, utcnow())
                        await other.commit()
                except Exception as exc:
                    errors.append(exc)
                await real_edit(address, message_id, msg)

            tg.edit = edit_while_acknowledging
            mono.t += 2
            await dispatcher.pass_once()
            tg.edit = real_edit
            assert errors == []
            [first] = _to(fake, "editMessageText", address)
            assert "Acknowledged by" not in first["text"]
            async with committed_sessions() as db:
                alert = await db.get(Notification, alert_id)
                assert alert is not None and alert.sync_pending is True  # the mark survived
            mono.t += 2
            await dispatcher.pass_once()
            edits = _to(fake, "editMessageText", address)
            assert len(edits) == 2
            assert f"Acknowledged by {org.owner_email}" in edits[1]["text"]
        async with committed_sessions() as db:
            alert = await db.get(Notification, alert_id)
            assert alert is not None and alert.sync_pending is False
    finally:
        await _purge(committed_sessions, org)


def _button_tokens(call: dict[str, Any]) -> list[str]:
    markup = call.get("reply_markup") or {}
    return [
        button["callback_data"].removeprefix("a:")
        for row in markup.get("inline_keyboard", [])
        for button in row
        if "callback_data" in button
    ]


async def _mark_for_edit(db: AsyncSession, incident: Incident) -> None:
    alert = await _alert(db, incident)
    alert.sync_pending, alert.run_after = True, utcnow() - timedelta(seconds=1)
    await db.flush()


async def test_a_failed_edit_does_not_leave_dead_buttons(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import Agent
    from haltwatch_server.notify.actions import handle_tap
    from haltwatch_server.notify.channel import ChatSender

    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=7501)
    incident = await _incident(db, org.workspace_id)
    agent = await db.get(Agent, incident.agent_id)
    assert agent is not None
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        await dispatcher.pass_once()  # sent with hash H0
        # The state changes: the edit claim voids the visible buttons' tokens, then 429.
        agent.status = "paused"
        await db.flush()
        await _mark_for_edit(db, incident)
        fake.fail("editMessageText", status=429, description="Too Many Requests", retry_after=3)
        mono.t += 2
        await dispatcher.pass_once()
        # The state reverts to H0: the message must still be edited to get live buttons.
        agent.status = "active"
        await db.flush()
        await _mark_for_edit(db, incident)
        mono.t += 2
        await dispatcher.pass_once()
        edits = fake.sent("editMessageText")
        assert len(edits) == 2  # the 429 and the retry
        [token] = _button_tokens(edits[-1])
    sender = ChatSender("telegram", channel.address, channel.address, "@tester", True)
    assert await handle_tap(db, sender, token, utcnow()) == "Acknowledged."


async def test_run_paces_a_chats_backlog_at_about_one_a_second(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    import asyncio
    import time

    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=7502)
    for _ in range(3):
        await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        dispatcher = Dispatcher(
            SameSession(db), tg, SenderConfig(token=FAKE_TOKEN, idle_seconds=30.0)
        )
        stop = asyncio.Event()
        started = time.monotonic()
        task = asyncio.create_task(dispatcher.run(stop))
        try:
            while len(_to(fake, "sendMessage", channel.address)) < 3:
                assert time.monotonic() - started < 15, "the backlog waited for the idle timeout"
                await asyncio.sleep(0.05)
        finally:
            stop.set()
            await task
        elapsed = time.monotonic() - started
    # Pacing holds the 2nd and 3rd sends about a second each (the lower bound); waiting
    # the 30 s idle timeout instead would take a minute, so the upper bound is generous.
    assert 1.8 <= elapsed < 15


async def test_an_unlinked_channel_gets_one_buttonless_edit_then_none(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import ActionToken

    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=7503)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        await dispatcher.pass_once()
        channel.unlinked_at = utcnow()
        await db.flush()
        for summary in ("changed once", "changed twice"):
            incident.summary = summary
            await db.flush()
            await _mark_for_edit(db, incident)
            mono.t += 2
            await dispatcher.pass_once()
        edits = _to(fake, "editMessageText", channel.address)
        assert len(edits) == 1
        assert _button_tokens(edits[0]) == []
    assert (await _alert(db, incident)).sync_pending is False
    open_tokens = await db.scalar(
        select(ActionToken).where(
            ActionToken.notification_id == (await _alert(db, incident)).id,
            ActionToken.voided_at.is_(None),
            ActionToken.used_at.is_(None),
        )
    )
    assert open_tokens is None


async def test_a_demoted_owner_gets_one_buttonless_edit(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    owner = await make_user(org, workspace_role="owner")
    channel = await make_channel(db, owner.id, chat_id=7504)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = _dispatcher(db, tg, mono)
        await dispatcher.pass_once()
        member = await db.get(WorkspaceMember, (org.workspace_id, owner.id))
        assert member is not None
        member.role = "viewer"
        incident.summary = "changed"
        await db.flush()
        await _mark_for_edit(db, incident)
        mono.t += 2
        await dispatcher.pass_once()
        [edit] = _to(fake, "editMessageText", channel.address)
        assert _button_tokens(edit) == []
        assert "changed" in edit["text"]


async def test_a_rejected_url_button_is_sent_again_as_a_text_line(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=7505)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        fake.fail(
            "sendMessage",
            status=400,
            description="Bad Request: inline keyboard button URL 'https://haltwatch.example.com/w' "
            "is invalid: wrong HTTP URL",
        )
        dispatcher = Dispatcher(
            SameSession(db),
            tg,
            SenderConfig(token=FAKE_TOKEN, public_url="https://haltwatch.example.com"),
            monotonic=Clock(),
        )
        await dispatcher.pass_once()
        first, second = _to(fake, "sendMessage", channel.address)
        assert any("url" in b for row in first["reply_markup"]["inline_keyboard"] for b in row)
        assert not any("url" in b for row in second["reply_markup"]["inline_keyboard"] for b in row)
        assert "Open in Haltwatch: https://haltwatch.example.com/w/" in second["text"]
    assert (await _alert(db, incident)).status == "sent"


async def test_replies_and_digests_link_to_the_public_url(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    channel = await make_channel(db, org.owner_id, chat_id=7506)
    incident = await _incident(db, org.workspace_id)
    async with fake_channel() as (fake, tg):
        mono = Clock()
        dispatcher = Dispatcher(
            SameSession(db),
            tg,
            SenderConfig(token=FAKE_TOKEN, public_url="https://haltwatch.example.com"),
            monotonic=mono,
        )
        await dispatcher.pass_once()
        await resolve_incident(db, incident, resolution="auto", now=utcnow(), message="Back")
        db.add(
            Notification(
                channel_id=channel.id,
                workspace_id=org.workspace_id,
                kind="digest",
                body=Message(title="+3 more", path=f"/w/{org.workspace_id}/incidents").to_json(),
                run_after=utcnow(),
            )
        )
        await db.flush()
        for _ in range(3):
            mono.t += 2
            await dispatcher.pass_once()
        sends = _to(fake, "sendMessage", channel.address)
        assert len(sends) == 3
        for sent in sends[1:]:
            urls = [
                b["url"]
                for row in (sent.get("reply_markup") or {}).get("inline_keyboard", [])
                for b in row
                if "url" in b
            ]
            assert urls and urls[0].startswith("https://haltwatch.example.com/w/"), sent
            assert "Open Haltwatch →" not in sent["text"]


def test_the_sender_config_never_shows_the_token() -> None:
    config = SenderConfig(token=FAKE_TOKEN, public_url="https://haltwatch.example.com")
    assert FAKE_TOKEN not in repr(config) and "haltwatch.example.com" in repr(config)
