"""Folding a storm of waiting alerts into one digest per workspace."""

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import Incident, Notification, NotificationChannel, User, Workspace
from haltwatch_server.notify.channel import Message

DIGEST_AFTER = 10
SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
TYPE_WORDS = {
    "budget_exceeded": "budget exceeded",
    "agent_dead": "agent dead",
    "run_stuck": "run stuck",
    "schedule_missed": "schedule missed",
    "loop_detected": "loop detected",
    "other": "other",
}


@dataclass(frozen=True)
class Waiting:
    id: uuid.UUID
    channel_id: uuid.UUID
    workspace_id: uuid.UUID
    incident_id: uuid.UUID
    severity: str
    opened_at: datetime
    type: str


def choose_digest(waiting: list[Waiting], limit: int = DIGEST_AFTER) -> list[Waiting]:
    """Per channel, everything beyond the `limit` most severe (then oldest) alerts."""
    by_channel: dict[uuid.UUID, list[Waiting]] = defaultdict(list)
    for row in waiting:
        by_channel[row.channel_id].append(row)
    folded: list[Waiting] = []
    for rows in by_channel.values():
        rows.sort(key=lambda w: (SEVERITY_RANK.get(w.severity, 3), w.opened_at, w.id))
        folded.extend(rows[limit:])
    return folded


async def apply_digests(db: AsyncSession, now: datetime) -> list[tuple[uuid.UUID, str]]:
    """Fold the alerts; returns the timeline notes to write, as (incident ID, message).

    Locks only notification rows (SKIP LOCKED), never incidents: the caller commits, then
    writes the notes in a second transaction, so the lock order agents → incidents →
    notifications holds."""
    # Approval rows are never digested.
    crowded = list(
        await db.scalars(
            select(Notification.channel_id)
            .where(Notification.kind == "alert", Notification.status == "pending")
            .group_by(Notification.channel_id)
            .having(func.count() > DIGEST_AFTER)
        )
    )
    if not crowded:
        return []
    rows = (
        await db.execute(
            select(
                Notification.id,
                Notification.channel_id,
                Incident.workspace_id,
                Incident.id,
                Incident.severity,
                Incident.opened_at,
                Incident.type,
            )
            .join(Incident, Incident.id == Notification.incident_id)
            .where(
                Notification.channel_id.in_(crowded),
                Notification.kind == "alert",
                Notification.status == "pending",
            )
            .with_for_update(of=Notification, skip_locked=True)
        )
    ).all()
    folded = choose_digest([Waiting(*row) for row in rows])
    emails = dict(
        (
            await db.execute(
                select(NotificationChannel.id, User.email)
                .join(User, User.id == NotificationChannel.user_id)
                .where(NotificationChannel.id.in_(crowded))
            )
        ).all()
    )
    notes: list[tuple[uuid.UUID, str]] = []
    groups: dict[tuple[uuid.UUID, uuid.UUID], list[Waiting]] = defaultdict(list)
    for row in folded:
        notification = await db.get(Notification, row.id, populate_existing=True)
        assert notification is not None
        notification.status = "digested"
        notification.sync_pending = False
        notes.append((row.incident_id, f"Included in a digest for {emails[row.channel_id]}"))
        groups[(row.channel_id, row.workspace_id)].append(row)
    for (channel_id, workspace_id), items in groups.items():
        name = await db.scalar(select(Workspace.name).where(Workspace.id == workspace_id))
        counts = Counter(item.type for item in items)
        summary = ", ".join(f"{n} {TYPE_WORDS.get(t, t)}" for t, n in counts.most_common())
        body = Message(
            title=f"+{len(items)} more incidents in {name}",
            lines=(summary,),
            path=f"/w/{workspace_id}/incidents",
        )
        db.add(
            Notification(
                channel_id=channel_id,
                workspace_id=workspace_id,
                kind="digest",
                body=body.to_json(),
                run_after=now,
            )
        )
    await db.flush()
    return notes
