"""From incident changes to outbox rows.

Called inside the caller's transaction: a rolled-back incident queues nothing and a
committed one can't lose its alert. The pg_notify wakes the sender when the caller commits."""

import uuid
from datetime import datetime
from typing import Literal

from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import (
    Incident,
    IncidentEvent,
    Notification,
    NotificationChannel,
)
from haltwatch_server.notify.channel import Message
from haltwatch_server.notify.eligibility import owners_linked, preference_key, recipients

OUTBOX_CHANNEL = "haltwatch_outbox"


def incident_path(workspace_id: uuid.UUID, incident_id: uuid.UUID) -> str:
    return f"/w/{workspace_id}/incidents/{incident_id}"


async def wake_sender(db: AsyncSession) -> None:
    await db.execute(select(func.pg_notify(OUTBOX_CHANNEL, "")))


async def note(db: AsyncSession, incident_id: uuid.UUID, message: str, now: datetime) -> None:
    """A `notified` event on the incident's timeline. Never queues anything."""
    db.add(
        IncidentEvent(
            incident_id=incident_id,
            at=now,
            kind="notified",
            actor_type="system",
            message=message[:1000],
            details={},
        )
    )
    await db.flush()


async def _queue_alerts(db: AsyncSession, incident: Incident, now: datetime) -> None:
    channels = await recipients(db, incident.workspace_id, preference_key(incident))
    if not channels:
        reason = (
            "no owner of this workspace has linked Telegram"
            if await owners_linked(db, incident.workspace_id) == 0
            else "no owner has alerts on for this type"
        )
        await note(db, incident.id, f"Nobody to tell: {reason}", now)
        return
    for channel in channels:
        await db.execute(
            insert(Notification)
            .values(
                channel_id=channel.id,
                incident_id=incident.id,
                workspace_id=incident.workspace_id,
                kind="alert",
                run_after=now,
            )
            .on_conflict_do_nothing(
                index_elements=["incident_id", "channel_id"], index_where=text("kind = 'alert'")
            )
        )
    await wake_sender(db)


async def _mark_sync(db: AsyncSession, incident_ids: object, now: datetime) -> int:
    """Mark these incidents' alerts for an edit. Pending alerts keep their back-off."""
    result = await db.execute(
        update(Notification)
        .where(
            Notification.kind == "alert",
            Notification.incident_id.in_(incident_ids),  # type: ignore[arg-type]
            Notification.status.in_(("pending", "sent")),
        )
        .values(
            sync_pending=True,
            run_after=case((Notification.status == "sent", now), else_=Notification.run_after),
        )
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def _wants_reply(event: IncidentEvent) -> bool:
    if event.kind == "resolved" and event.actor_type == "system":
        return True
    return event.actor_type == "user" and event.kind in ("action", "resolved")


async def _queue_replies(db: AsyncSession, incident: Incident, event: IncidentEvent) -> int:
    rows = (
        await db.execute(
            select(Notification.id, Notification.channel_id, NotificationChannel.user_id)
            .join(NotificationChannel, NotificationChannel.id == Notification.channel_id)
            .where(
                Notification.incident_id == incident.id,
                Notification.kind == "alert",
                Notification.status == "sent",  # a pending alert is rendered fresh instead
            )
            .order_by(Notification.id)
        )
    ).all()
    title = "Resolved" if event.kind == "resolved" else "Update"
    body = Message(
        title=title,
        lines=(incident.summary, event.message),
        path=incident_path(incident.workspace_id, incident.id),
    ).to_json()
    queued = 0
    for alert_id, channel_id, user_id in rows:
        if event.actor_type == "user" and user_id == event.actor_id:
            continue  # the person who acted already knows
        db.add(
            Notification(
                channel_id=channel_id,
                incident_id=incident.id,
                workspace_id=incident.workspace_id,
                kind="reply",
                parent_id=alert_id,
                body=body,
                run_after=event.at,
            )
        )
        queued += 1
    await db.flush()
    return queued


async def incident_changed(db: AsyncSession, incident_id: uuid.UUID, event: IncidentEvent) -> None:
    if event.kind == "notified":
        return
    incident = await db.get(Incident, incident_id)
    if incident is None:
        return
    if event.kind == "opened":
        await _queue_alerts(db, incident, event.at)
        return
    marked = await _mark_sync(db, [incident.id], event.at)
    replied = await _queue_replies(db, incident, event) if _wants_reply(event) else 0
    if marked or replied:
        await wake_sender(db)


async def agent_changed(db: AsyncSession, agent_id: uuid.UUID, now: datetime) -> None:
    """The agent's status changed: its open incidents' buttons may have too."""
    open_incidents = select(Incident.id).where(
        Incident.agent_id == agent_id, Incident.status != "resolved"
    )
    if await _mark_sync(db, open_incidents, now):
        await wake_sender(db)


async def queue_message(
    db: AsyncSession,
    channel: NotificationChannel,
    kind: Literal["test", "system"],
    msg: Message,
    now: datetime,
) -> Notification:
    notification = Notification(channel_id=channel.id, kind=kind, body=msg.to_json(), run_after=now)
    db.add(notification)
    await db.flush()
    await wake_sender(db)
    return notification


async def skip_pending(
    db: AsyncSession, channel_id: uuid.UUID, *, exclude: uuid.UUID | None = None
) -> None:
    """Skip a channel's pending rows, leaving any the sender holds.

    The sender locks a notification and then may write the channel, the opposite order, so this
    never waits on a locked row (SKIP LOCKED). The sender re-checks eligibility on claim and
    skips what this missed.
    """
    pending = select(Notification.id).where(
        Notification.channel_id == channel_id, Notification.status == "pending"
    )
    if exclude is not None:
        pending = pending.where(Notification.id != exclude)
    await db.execute(
        update(Notification)
        .where(Notification.id.in_(pending.with_for_update(skip_locked=True)))
        .values(status="skipped", sync_pending=False)
        .execution_options(synchronize_session=False)
    )
