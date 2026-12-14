import asyncio
import uuid
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import DEFAULT_PASSWORD, MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    AuditLog,
    BudgetUsage,
    Command,
    Incident,
    IncidentEvent,
    Notification,
    NotificationChannel,
    Workspace,
    WorkspaceMember,
)
from haltwatch_server.notify import actions
from haltwatch_server.notify.channel import ChatSender
from haltwatch_server.notify.render import draft_incident, load_view, with_tokens
from haltwatch_server.onboarding import create_org
from haltwatch_server.policy.control import issue_command
from haltwatch_server.policy.incidents import open_incident
from helpers import make_agent, make_budget, make_channel, purge_org


def _sender(channel: NotificationChannel, *, user: str | None = None) -> ChatSender:
    return ChatSender(
        type="telegram",
        address=channel.address,
        external_user_id=user or channel.external_user_id or channel.address,
        label="@tester",
        private=True,
    )


async def _setup(
    db: AsyncSession,
    ws: uuid.UUID,
    owner_id: uuid.UUID,
    *,
    type_: str = "loop_detected",
    status: str = "paused",
    cause: str = "loop",
    connection: str = "sdk",
) -> tuple[Agent, Incident, NotificationChannel, Notification, dict[str, str]]:
    agent = await make_agent(db, ws, connection=connection)
    incident, _ = await open_incident(
        db,
        workspace_id=ws,
        type=type_,
        severity="critical",
        summary="Loop",
        details={"tool_name": "search", "count": 5, "threshold": 5},
        now=utcnow(),
        agent_id=agent.id,
    )
    if status != "active":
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
            cause=cause,  # type: ignore[arg-type]
        )
    channel = (
        await db.scalars(
            select(NotificationChannel).where(
                NotificationChannel.user_id == owner_id, NotificationChannel.unlinked_at.is_(None)
            )
        )
    ).one()
    note = await db.scalar(
        select(Notification).where(
            Notification.incident_id == incident.id, Notification.channel_id == channel.id
        )
    )
    assert note is not None
    note.status, note.external_message_id = "sent", "100"
    await db.flush()
    now = utcnow()
    view = await load_view(db, note, public_url=None, now=now)
    msg = await with_tokens(db, draft_incident(view, now), note.id, view, now)
    by_kind = {a.kind: a.data.removeprefix("a:") for row in msg.actions for a in row}
    return agent, incident, channel, note, by_kind


async def test_resume_from_a_loop_alert(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, incident, channel, note, tokens = await _setup(db, org.workspace_id, org.owner_id)
    text = await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    assert text.startswith("Resumed.")
    await db.refresh(agent)
    assert agent.status == "active"
    command = await db.scalar(
        select(Command).where(Command.agent_id == agent.id, Command.type == "resume")
    )
    assert command is not None and command.source == "telegram"
    assert command.idempotency_key is not None and command.idempotency_key.startswith("tg:")
    messages = list(
        await db.scalars(
            select(IncidentEvent.message).where(IncidentEvent.incident_id == incident.id)
        )
    )
    assert messages.count(f"Resumed by {org.owner_email} from Telegram") == 1
    await db.refresh(note)
    assert note.sync_pending is True


async def test_the_same_tap_twice_acts_once(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, _, tokens = await _setup(db, org.workspace_id, org.owner_id)
    await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    again = await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    assert again == actions.EXPIRED
    count = await db.scalar(
        select(func.count())
        .select_from(Command)
        .where(Command.agent_id == agent.id, Command.type == "resume")
    )
    assert count == 1


async def test_kill_asks_first_then_confirms(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, note, tokens = await _setup(db, org.workspace_id, org.owner_id)
    text = await actions.handle_tap(db, _sender(channel), tokens["kill"], utcnow())
    assert text == "Confirm below."
    await db.refresh(agent)
    assert agent.status == "paused"
    await db.refresh(note)
    assert note.pending_confirm == "kill" and note.sync_pending is True
    now = utcnow()
    view = await load_view(db, note, public_url=None, now=now)
    msg = await with_tokens(db, draft_incident(view, now), note.id, view, now)
    confirm = {a.kind: a.data.removeprefix("a:") for row in msg.actions for a in row}
    assert set(confirm) == {"kill_confirm", "cancel"}
    text = await actions.handle_tap(db, _sender(channel), confirm["kill_confirm"], utcnow())
    assert text.startswith("Killed.")
    await db.refresh(agent)
    await db.refresh(note)
    assert agent.status == "killed" and note.pending_confirm is None


async def test_cancel_restores_the_buttons(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, note, tokens = await _setup(db, org.workspace_id, org.owner_id)
    await actions.handle_tap(db, _sender(channel), tokens["kill"], utcnow())
    now = utcnow()
    view = await load_view(db, note, public_url=None, now=now)
    msg = await with_tokens(db, draft_incident(view, now), note.id, view, now)
    cancel = next(
        a.data.removeprefix("a:") for row in msg.actions for a in row if a.kind == "cancel"
    )
    assert await actions.handle_tap(db, _sender(channel), cancel, utcnow()) == "Cancelled."
    await db.refresh(note)
    assert note.pending_confirm is None
    await db.refresh(agent)
    assert agent.status == "paused"


async def test_resume_with_an_exhausted_budget_warns_first(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.policy.periods import period_bounds

    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, note, tokens = await _setup(
        db, org.workspace_id, org.owner_id, type_="budget_exceeded", cause="budget"
    )
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    budget = await make_budget(db, org.workspace_id, agent_id=agent.id, limit="10")
    start, _ = period_bounds("day", workspace.time_zone, utcnow())
    db.add(BudgetUsage(budget_id=budget.id, period_start=start, spent=10, reserved=0))
    await db.flush()
    text = await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    assert text == "Confirm below."
    await db.refresh(note)
    assert note.pending_confirm == "resume"
    await db.refresh(agent)
    assert agent.status == "paused"


async def test_acknowledge(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    _, incident, channel, _, tokens = await _setup(
        db, org.workspace_id, org.owner_id, type_="agent_dead", status="active"
    )
    assert await actions.handle_tap(db, _sender(channel), tokens["acknowledge"], utcnow()) == (
        "Acknowledged."
    )
    await db.refresh(incident)
    assert incident.status == "acknowledged" and incident.acknowledged_by == org.owner_id


async def test_wrong_chat_or_user_is_rejected_and_audited(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, _, tokens = await _setup(db, org.workspace_id, org.owner_id)
    forged = ChatSender("telegram", channel.address, "999999", None, True)
    assert await actions.handle_tap(db, forged, tokens["resume"], utcnow()) == actions.NOT_ALLOWED
    other_chat = ChatSender("telegram", "424242", channel.external_user_id or "", None, True)
    assert (
        await actions.handle_tap(db, other_chat, tokens["resume"], utcnow()) == actions.NOT_ALLOWED
    )
    await db.refresh(agent)
    assert agent.status == "paused"
    rejected = await db.scalar(
        select(func.count()).select_from(AuditLog).where(AuditLog.action == "channel.tap_rejected")
    )
    assert rejected == 2


async def test_a_demoted_owner_cannot_act(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    owner = await make_user(org, workspace_role="owner")
    await make_channel(db, owner.id)
    agent, _, channel, _, tokens = await _setup(db, org.workspace_id, owner.id)
    member = await db.get(WorkspaceMember, (org.workspace_id, owner.id))
    assert member is not None
    member.role = "viewer"
    await db.flush()
    assert await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow()) == (
        actions.NOT_OWNER
    )
    await db.refresh(agent)
    assert agent.status == "paused"


async def test_stale_unknown_and_expired_tokens(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    _, _, channel, note, tokens = await _setup(db, org.workspace_id, org.owner_id)
    assert await actions.handle_tap(db, _sender(channel), "not-a-token", utcnow()) == (
        actions.OUT_OF_DATE
    )
    # A new rendering voids the old buttons.
    now = utcnow()
    view = await load_view(db, note, public_url=None, now=now)
    await with_tokens(db, draft_incident(view, now), note.id, view, now)
    assert await actions.handle_tap(db, _sender(channel), tokens["kill"], utcnow()) == (
        actions.OUT_OF_DATE
    )
    await db.refresh(note)
    assert note.sync_pending is True
    # An expired token.
    view = await load_view(db, note, public_url=None, now=now)
    msg = await with_tokens(db, draft_incident(view, now), note.id, view, now)
    resume = next(
        a.data.removeprefix("a:") for row in msg.actions for a in row if a.kind == "resume"
    )
    later = utcnow() + timedelta(days=8)
    assert await actions.handle_tap(db, _sender(channel), resume, later) == actions.EXPIRED


async def test_a_tap_after_someone_else_acted_says_what_happened(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import User

    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, _, tokens = await _setup(db, org.workspace_id, org.owner_id)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db,
        agent,
        "resume",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="d1",
        now=utcnow(),
    )
    text = await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    assert text.startswith(f"Already resumed by {org.owner_email}")


async def test_watch_only_agents_and_resolved_incidents(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.policy.incidents import resolve_incident

    org = await make_org()
    await make_channel(db, org.owner_id)
    _, incident, channel, _, tokens = await _setup(
        db, org.workspace_id, org.owner_id, type_="agent_dead", status="active"
    )
    await resolve_incident(db, incident, resolution="auto", now=utcnow(), message="Back")
    assert await actions.handle_tap(db, _sender(channel), tokens["acknowledge"], utcnow()) == (
        actions.RESOLVED
    )


async def test_two_sessions_tapping_the_same_button_act_once(
    committed_sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Review Focus 1 with real concurrency: Telegram redelivers a callback while the first
    is still being handled. One command, one incident event, and the late tap is refused."""
    suffix = uuid.uuid4().hex[:8]
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Tap race {suffix}",
            owner_email=f"tap{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        await make_channel(db, org.owner_id)
        agent, incident, channel, _, tokens = await _setup(db, org.workspace_id, org.owner_id)
        await db.commit()
    try:

        async def tap() -> str:
            async with committed_sessions() as session:
                text = await actions.handle_tap(
                    session, _sender(channel), tokens["resume"], utcnow()
                )
                await session.commit()
                return text

        answers = await asyncio.gather(tap(), tap())
        assert sorted(answers) == sorted([actions.DONE["resume"], actions.EXPIRED])
        async with committed_sessions() as db:
            count = await db.scalar(
                select(func.count())
                .select_from(Command)
                .where(Command.agent_id == agent.id, Command.type == "resume")
            )
            assert count == 1
            messages = list(
                await db.scalars(
                    select(IncidentEvent.message).where(IncidentEvent.incident_id == incident.id)
                )
            )
            assert messages.count(f"Resumed by {org.owner_email} from Telegram") == 1
    finally:
        async with committed_sessions() as db:
            await purge_org(db, org)
            await db.commit()


async def test_a_stale_resume_does_not_revive_a_killed_agent(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import User

    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, _, tokens = await _setup(db, org.workspace_id, org.owner_id)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db,
        agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="d-kill",
        now=utcnow(),
    )
    text = await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    assert text.startswith(f"Already killed by {org.owner_email}")
    await db.refresh(agent)
    assert agent.status == "killed"
    count = await db.scalar(
        select(func.count())
        .select_from(Command)
        .where(Command.agent_id == agent.id, Command.type == "resume")
    )
    assert count == 0


async def test_a_stale_pause_on_a_killed_agent_says_killed(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import User

    org = await make_org()
    await make_channel(db, org.owner_id)
    agent, _, channel, note, tokens = await _setup(
        db, org.workspace_id, org.owner_id, type_="budget_exceeded", status="active"
    )
    assert "pause" in tokens
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db,
        agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="d-kill",
        now=utcnow(),
    )
    text = await actions.handle_tap(db, _sender(channel), tokens["pause"], utcnow())
    assert not text.startswith("Paused")
    assert text.startswith(f"Already killed by {org.owner_email}")
    await db.refresh(agent)
    await db.refresh(note)
    assert agent.status == "killed" and note.sync_pending is True


async def test_already_answers_use_the_workspace_time_zone(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    from haltwatch_server.db.models import User

    org = await make_org()
    await make_channel(db, org.owner_id)
    workspace = await db.get(Workspace, org.workspace_id)
    assert workspace is not None
    workspace.time_zone = "Asia/Kolkata"
    agent, _, channel, _, tokens = await _setup(db, org.workspace_id, org.owner_id)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db,
        agent,
        "resume",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="tz1",
        now=utcnow(),
    )
    text = await actions.handle_tap(db, _sender(channel), tokens["resume"], utcnow())
    assert text.startswith(f"Already resumed by {org.owner_email} at ")
    assert text.endswith(" IST.") and "UTC" not in text
