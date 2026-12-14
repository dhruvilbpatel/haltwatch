import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Incident, IncidentEvent, Notification, User
from haltwatch_server.policy.control import issue_command
from haltwatch_server.policy.incidents import (
    acknowledge_incident,
    add_event,
    open_incident,
    resolve_incident,
)
from helpers import make_agent, make_channel


async def _open(db: AsyncSession, ws: uuid.UUID, **kwargs: object) -> Incident:
    incident, _ = await open_incident(
        db,
        workspace_id=ws,
        type=str(kwargs.pop("type", "agent_dead")),
        severity=str(kwargs.pop("severity", "critical")),
        summary=str(kwargs.pop("summary", "worker-1 stopped sending check-ins")),
        details={},
        now=utcnow(),
        **kwargs,  # type: ignore[arg-type]
    )
    return incident


async def _notes(
    db: AsyncSession, incident: Incident, kind: str | None = None
) -> list[Notification]:
    stmt = select(Notification).where(Notification.incident_id == incident.id)
    if kind is not None:
        stmt = stmt.where(Notification.kind == kind)
    return list(await db.scalars(stmt.order_by(Notification.id)))


async def _events(db: AsyncSession, incident: Incident) -> list[str]:
    rows = await db.scalars(
        select(IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident.id)
        .order_by(IncidentEvent.at, IncidentEvent.id)
    )
    return list(rows)


async def test_opening_queues_one_alert_per_eligible_owner(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    mine = await make_channel(db, org.owner_id)
    co_owner = await make_user(org, workspace_role="owner")
    theirs = await make_channel(db, co_owner.id)
    viewer = await make_user(org, workspace_role="viewer")
    await make_channel(db, viewer.id)
    incident = await _open(db, org.workspace_id)
    alerts = await _notes(db, incident, "alert")
    assert {n.channel_id for n in alerts} == {mine.id, theirs.id}
    assert all(n.status == "pending" and n.workspace_id == org.workspace_id for n in alerts)


async def test_soft_alerts_are_muted_by_default(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    soft = await _open(
        db, org.workspace_id, type="budget_exceeded", severity="info", dedupe_key="budget_soft:x:1"
    )
    assert await _notes(db, soft) == []
    assert any(m.startswith("Nobody to tell") for m in await _events(db, soft))


async def test_nobody_to_tell(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    incident = await _open(db, org.workspace_id)
    assert await _notes(db, incident) == []
    messages = await _events(db, incident)
    assert "Nobody to tell: no owner of this workspace has linked Telegram" in messages


async def test_a_rolled_back_incident_queues_nothing(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    savepoint = await db.begin_nested()
    incident = await _open(db, org.workspace_id)
    incident_id = incident.id
    await savepoint.rollback()
    left = await db.scalars(select(Notification).where(Notification.incident_id == incident_id))
    assert list(left) == []


async def test_changes_mark_sent_alerts_for_an_edit(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incident = await _open(db, org.workspace_id)
    [alert] = await _notes(db, incident, "alert")
    alert.status, alert.sent_at, alert.external_message_id = "sent", utcnow(), "100"
    await db.flush()
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await acknowledge_incident(db, incident, owner, utcnow())
    await db.refresh(alert)
    assert alert.sync_pending is True
    assert await _notes(db, incident, "reply") == []  # acknowledging is a silent edit


async def test_auto_resolve_replies_to_sent_alerts_only(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    co_owner = await make_user(org, workspace_role="owner")
    await make_channel(db, co_owner.id)
    incident = await _open(db, org.workspace_id)
    first, second = await _notes(db, incident, "alert")
    first.status, first.external_message_id = "sent", "100"  # second is still pending
    await db.flush()
    await resolve_incident(
        db, incident, resolution="auto", now=utcnow(), message="Agent is sending data again"
    )
    [reply] = await _notes(db, incident, "reply")
    assert reply.parent_id == first.id and reply.channel_id == first.channel_id
    assert reply.body is not None
    assert reply.body["title"] == "Resolved"
    assert "Agent is sending data again" in reply.body["lines"]


async def test_a_persons_action_replies_to_everyone_else(
    db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    mine = await make_channel(db, org.owner_id)
    co_owner = await make_user(org, workspace_role="owner")
    theirs = await make_channel(db, co_owner.id)
    incident = await _open(db, org.workspace_id)
    for alert in await _notes(db, incident, "alert"):
        alert.status, alert.external_message_id = "sent", "100"
    await db.flush()
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await resolve_incident(
        db, incident, resolution="manual", now=utcnow(), user=owner, note="fixed"
    )
    replies = await _notes(db, incident, "reply")
    assert [r.channel_id for r in replies] == [theirs.id]
    assert mine.id not in {r.channel_id for r in replies}


async def test_commands_say_who_and_from_where_and_resync(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    incident = await _open(db, org.workspace_id, type="loop_detected", agent_id=agent.id)
    [alert] = await _notes(db, incident, "alert")
    alert.status, alert.external_message_id = "sent", "100"
    await db.flush()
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
    await db.refresh(alert)
    assert alert.sync_pending is True
    alert.sync_pending = False
    await db.flush()
    result = await issue_command(
        db,
        agent,
        "resume",
        source="telegram",
        issued_by=owner,
        reason=None,
        idempotency_key="tg:1",
        now=utcnow(),
        incident_id=incident.id,
    )
    assert result.incident_ids == [incident.id]
    assert f"Resumed by {owner.email} from Telegram" in await _events(db, incident)
    await db.refresh(alert)
    assert alert.sync_pending is True


async def test_a_dashboard_kill_of_a_budget_paused_agent_notes_the_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    incident = await _open(db, org.workspace_id, type="budget_exceeded", agent_id=agent.id)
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
        cause="budget",
    )
    result = await issue_command(
        db,
        agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="k1",
        now=utcnow(),
    )
    assert result.incident_ids == [incident.id]
    assert f"Killed by {owner.email} from the dashboard" in await _events(db, incident)
    refreshed = await db.get(Agent, agent.id)
    assert refreshed is not None and refreshed.status == "killed"


async def test_notified_events_trigger_nothing(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id)
    incident = await _open(db, org.workspace_id)
    [alert] = await _notes(db, incident, "alert")
    alert.status, alert.external_message_id = "sent", "100"
    await db.flush()
    await add_event(db, incident.id, kind="notified", message="Alert sent", now=utcnow())
    await db.refresh(alert)
    assert alert.sync_pending is False
