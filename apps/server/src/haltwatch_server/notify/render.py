"""An incident's current state → a channel-neutral message with the right buttons.

Rendering is always from the current state, at send or edit time, never from the state
when the alert was queued."""

import dataclasses
import hashlib
import json
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.db.models import (
    Agent,
    Incident,
    IncidentEvent,
    Notification,
    User,
    Workspace,
)
from haltwatch_server.notify import tokens
from haltwatch_server.notify.alerts import incident_path
from haltwatch_server.notify.approvals import KILLED_REASON, ApprovalView, approval_path
from haltwatch_server.notify.channel import (
    ACTION_PREFIX,
    Action,
    ActionKind,
    Link,
    Message,
    Severity,
    Style,
)
from haltwatch_server.notify.eligibility import key_for
from haltwatch_server.policy.budgets import amount, budget_snapshot
from haltwatch_server.policy.usage import BLOCKING_ACTIONS, workspace_budgets

TYPE_TITLE = {
    "budget_exceeded": "Budget exceeded",
    "agent_dead": "Agent stopped sending check-ins",
    "run_stuck": "Run made no progress",
    "schedule_missed": "Scheduled run didn't start",
    "loop_detected": "Loop detected",
    "other": "Incident",
}
SOFT_BUDGET_TITLE = "Budget alert"
# The sweep's summary carries the count at opening ("… (3 runs missed)"); the facts line
# carries the current one, so the message drops the stale copy.
_MISSED_SUFFIX = re.compile(r" \(\d+ runs? missed\)$")
ACTION_LABEL: dict[ActionKind, str] = {
    "resume": "Resume",
    "pause": "Pause",
    "kill": "Kill",
    "acknowledge": "Acknowledge",
    "kill_confirm": "Confirm kill",
    "resume_confirm": "Resume anyway",
    "cancel": "Cancel",
}
ACTION_STYLE: dict[ActionKind, Style] = {
    "resume": "primary",
    "kill": "danger",
    "kill_confirm": "danger",
    "resume_confirm": "primary",
}
_SEVERITIES: dict[str, Severity] = {
    "info": "info",
    "warning": "warning",
    "critical": "critical",
}
KILL_WARNING = "Confirm to kill the agent. Its current run will be stopped."
RESUME_WARNING = (
    "The budget is still exhausted. The agent will be paused again at its next model call; "
    "raise the budget first."
)


@dataclass(frozen=True)
class AgentState:
    id: uuid.UUID
    name: str
    status: str
    cause: str | None
    connection: str


@dataclass(frozen=True)
class IncidentView:
    incident_id: uuid.UUID
    workspace_id: uuid.UUID
    type: str
    severity: str
    status: str
    summary: str
    details: dict[str, Any]
    dedupe_key: str | None
    workspace_name: str
    time_zone: str
    currency: str
    agent: AgentState | None
    acknowledged_by: str | None
    resolved_message: str | None
    last_person_action: tuple[str, datetime] | None
    pending_confirm: str | None
    public_url: str | None


def _agent_buttons(view: IncidentView) -> bool:
    agent = view.agent
    return agent is not None and agent.connection == "sdk" and agent.status != "archived"


def actions_for(view: IncidentView) -> list[list[ActionKind]]:
    if view.status == "resolved":
        return []
    if view.pending_confirm == "kill":
        return [["kill_confirm", "cancel"]]
    if view.pending_confirm == "resume":
        return [["resume_confirm", "cancel"]]
    status = view.agent.status if view.agent is not None else None
    can = _agent_buttons(view)
    row: list[ActionKind] = []
    acknowledge = True
    if view.type == "budget_exceeded" and view.severity == "critical":
        acknowledge = not can
        if can and status == "paused":
            row = ["resume", "kill"]
        elif can and status == "active":
            row = ["pause"]
    elif view.type == "budget_exceeded":
        if can and status == "active":
            row = ["pause"]
        elif can and status == "paused":
            row = ["resume"]
    elif view.type == "loop_detected":
        if can and status == "paused":
            row, acknowledge = ["resume", "kill"], False
        elif can and status == "active":
            row, acknowledge = ["kill"], False
    elif view.type == "run_stuck":
        if can and status != "killed":
            row = ["kill"]
    if acknowledge and view.status == "open":
        row.append("acknowledge")
    return [row] if row else []


def _tz(view: IncidentView) -> ZoneInfo:
    return ZoneInfo(view.time_zone)


def _when(value: object, view: IncidentView) -> str | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        return None
    return moment.astimezone(_tz(view)).strftime("%H:%M %Z")


def _ago(value: object, now: datetime) -> str:
    if not isinstance(value, str):
        return ""
    try:
        minutes = int((now - datetime.fromisoformat(value)).total_seconds() // 60)
    except ValueError:
        return ""
    return f" ({minutes} min ago)" if minutes >= 1 else " (just now)"


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _amount(value: object) -> str:
    number = _decimal(value)
    return amount(number) if number is not None else str(value)


def _rate_line(d: dict[str, Any], currency: str) -> str | None:
    rate = _decimal(d.get("rate_per_usd"))
    if rate is None or rate == 1:
        return None  # no conversion, or USD to USD
    source = d.get("rate_source")
    return f"Rate 1 USD = {rate} {currency}" + (f" ({source})" if source else "")


def _facts(view: IncidentView, now: datetime) -> list[str]:
    d = view.details
    lines: list[str] = []
    if view.type == "budget_exceeded":
        currency = str(d.get("currency") or view.currency)
        if "spent" in d and "limit" in d:
            lines.append(f"Spent {_amount(d['spent'])} of {_amount(d['limit'])} {currency}")
        if rate := _rate_line(d, currency):
            lines.append(rate)
        if resets := _when(d.get("period_end"), view):
            lines.append(f"Resets at {resets}")
    elif view.type == "agent_dead":
        if seen := _when(d.get("last_seen_at"), view):
            lines.append(f"Last check-in {seen}{_ago(d.get('last_seen_at'), now)}")
    elif view.type == "run_stuck":
        run = str(d.get("run_id", ""))[:8]
        if since := _when(d.get("last_activity_at"), view):
            lines.append(f"Run {run} · no activity since {since}")
    elif view.type == "schedule_missed":
        first = _when(d.get("due_at"), view)
        last = _when(d.get("last_due_at") or d.get("due_at"), view)
        count = int(d.get("missed_count", 1))
        times = "time" if count == 1 else "times"
        lines.append(f"Missed {count} {times} since {first}; last due {last}")
    elif view.type == "loop_detected":
        lines.append(
            f"{d.get('tool_name', 'A tool')} called {d.get('count', '?')} times with the same "
            f"input (threshold {d.get('threshold', '?')})"
        )
    return lines


def _status_lines(view: IncidentView) -> list[str]:
    lines: list[str] = []
    agent = view.agent
    if agent is not None and view.status != "resolved":
        if agent.status == "paused":
            by = " by Haltwatch" if agent.cause in ("budget", "loop") else ""
            lines.append(f"Agent paused{by}")
        elif agent.status == "killed":
            lines.append("Agent killed")
        elif agent.status == "archived":
            lines.append("Agent archived")
    if view.last_person_action is not None:
        message, at = view.last_person_action
        lines.append(f"{message}, {_when(at, view)}")
    if view.acknowledged_by and view.status != "resolved":
        lines.append(f"Acknowledged by {view.acknowledged_by}")
    if view.status == "resolved" and view.resolved_message:
        lines.append(f"Resolved: {view.resolved_message}")
    if view.pending_confirm == "kill":
        lines.append(KILL_WARNING)
    elif view.pending_confirm == "resume":
        lines.append(RESUME_WARNING)
    return lines


def public_link(public_url: str | None, path: str) -> Link | None:
    """The dashboard link for a path, when the public URL is set."""
    return Link("Open in Haltwatch", f"{public_url.rstrip('/')}{path}") if public_url else None


def _title(view: IncidentView) -> str:
    if key_for(view.type, view.dedupe_key) == "budget_soft":
        return SOFT_BUDGET_TITLE
    return TYPE_TITLE.get(view.type, "Incident")


def _summary(view: IncidentView) -> str:
    if view.type == "schedule_missed":
        return _MISSED_SUFFIX.sub("", view.summary)
    return view.summary


def draft_incident(view: IncidentView, now: datetime) -> Message:
    header = f"{view.agent.name} · {view.workspace_name}" if view.agent else view.workspace_name
    path = incident_path(view.workspace_id, view.incident_id)
    link = public_link(view.public_url, path)
    rows = tuple(
        tuple(
            Action(kind, ACTION_LABEL[kind], "", ACTION_STYLE.get(kind, "default")) for kind in row
        )
        for row in actions_for(view)
    )
    severity = _SEVERITIES.get(view.severity)
    return Message(
        title=_title(view),
        lines=(header, _summary(view), *_facts(view, now), *_status_lines(view)),
        severity=severity,
        link=link,
        path=None if link else path,
        actions=rows,
    )


def content_hash(msg: Message) -> str:
    payload = {**msg.to_json(), "actions": [[a.kind for a in row] for row in msg.actions]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


async def with_tokens(
    db: AsyncSession,
    draft: Message,
    notification_id: uuid.UUID,
    view: IncidentView,
    now: datetime,
) -> Message:
    await tokens.void_open(db, notification_id, now)
    rows = []
    for row in draft.actions:
        filled = []
        for action in row:
            token = await tokens.mint(
                db,
                notification_id=notification_id,
                action=action.kind,
                incident_id=view.incident_id,
                agent_id=view.agent.id if view.agent else None,
                now=now,
            )
            filled.append(Action(action.kind, action.label, ACTION_PREFIX + token, action.style))
        rows.append(tuple(filled))
    return dataclasses.replace(draft, actions=tuple(rows))


async def resume_needs_confirm(
    db: AsyncSession, agent: Agent, workspace: Workspace, now: datetime
) -> bool:
    """A blocking day or month budget that applies to this agent is exhausted."""
    if agent.connection != "sdk":
        return False
    for budget in await workspace_budgets(db, workspace.id, [agent.id]):
        if budget.period == "run" or budget.action_on_exceed not in BLOCKING_ACTIONS:
            continue
        if (await budget_snapshot(db, budget, workspace, now)).state == "exhausted":
            return True
    return False


async def load_view(
    db: AsyncSession, notification: Notification, *, public_url: str | None, now: datetime
) -> IncidentView:
    assert notification.incident_id is not None
    incident = await db.get(Incident, notification.incident_id, populate_existing=True)
    assert incident is not None
    workspace = await db.get(Workspace, incident.workspace_id)
    assert workspace is not None
    agent = (
        await db.get(Agent, incident.agent_id, populate_existing=True)
        if incident.agent_id
        else None
    )
    acknowledged_by = (
        await db.scalar(select(User.email).where(User.id == incident.acknowledged_by))
        if incident.acknowledged_by
        else None
    )
    resolved_message = await db.scalar(
        select(IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident.id, IncidentEvent.kind == "resolved")
        .order_by(IncidentEvent.at.desc(), IncidentEvent.id.desc())
        .limit(1)
    )
    if resolved_message and resolved_message.startswith("Resolved by "):
        resolved_message = resolved_message.removeprefix("Resolved ")  # "by bob@…: note"
    person = (
        await db.execute(
            select(IncidentEvent.message, IncidentEvent.at)
            .where(
                IncidentEvent.incident_id == incident.id,
                IncidentEvent.kind == "action",
                IncidentEvent.actor_type == "user",
            )
            .order_by(IncidentEvent.at.desc(), IncidentEvent.id.desc())
            .limit(1)
        )
    ).first()
    pending = (
        notification.pending_confirm
        if notification.pending_confirm_until is not None
        and notification.pending_confirm_until > now
        else None
    )
    return IncidentView(
        incident_id=incident.id,
        workspace_id=incident.workspace_id,
        type=incident.type,
        severity=incident.severity,
        status=incident.status,
        summary=incident.summary,
        details=dict(incident.details),
        dedupe_key=incident.dedupe_key,
        workspace_name=workspace.name,
        time_zone=workspace.time_zone,
        currency=workspace.currency,
        agent=AgentState(agent.id, agent.name, agent.status, agent.status_cause, agent.connection)
        if agent is not None
        else None,
        acknowledged_by=acknowledged_by,
        resolved_message=resolved_message,
        last_person_action=(person[0], person[1]) if person is not None else None,
        pending_confirm=pending,
        public_url=public_url,
    )


PREVIEW_LINE_LIMIT = 15
PREVIEW_CHARS = 200
APPROVAL_LABEL: dict[ActionKind, str] = {"approve": "Approve", "deny": "Deny"}
VIA_WORDS = {"telegram": " from Telegram", "dashboard": " in the dashboard"}


def preview_lines(preview: dict[str, Any] | None) -> list[str]:
    if preview is None:
        return ["Arguments removed after 30 days"]
    if not preview:
        return ["No arguments shared"]
    if list(preview) == ["summary"]:
        return [str(preview["summary"])[:PREVIEW_CHARS]]
    items = list(preview.items())
    lines = [
        f"{key}: {json.dumps(value, ensure_ascii=False)}"[:PREVIEW_CHARS]
        for key, value in items[:PREVIEW_LINE_LIMIT]
    ]
    if len(items) > PREVIEW_LINE_LIMIT:
        lines.append(f"… {len(items) - PREVIEW_LINE_LIMIT} more")
    return lines


def _hhmm(moment: datetime | None, time_zone: str) -> str:
    return moment.astimezone(ZoneInfo(time_zone)).strftime("%H:%M") if moment else "?"


def _typed_reason(reason: str | None) -> str | None:
    marker = " in the dashboard: "
    if reason and marker in reason:
        return reason.split(marker, 1)[1]
    return None


def _approval_status(view: ApprovalView, now: datetime) -> tuple[str, ...]:
    at = _hhmm(view.decided_at, view.time_zone)
    if view.status == "pending":
        minutes = max(1, math.ceil((view.expires_at - now).total_seconds() / 60))
        expires = _hhmm(view.expires_at, view.time_zone)
        return (f"Expires {expires} (in {minutes} min) · no answer means deny",)
    if view.status == "approved":
        via = VIA_WORDS.get(view.decided_via or "", "")
        return (f"✅ Approved by {view.decided_by or 'someone'} at {at}{via}",)
    if view.status == "expired":
        return (f"⌛ Expired at {at}: the agent was told no",)
    if view.reason == KILLED_REASON:
        return (f"❌ Denied at {at}: the agent was killed",)
    lines = [f"❌ Denied by {view.decided_by or 'someone'} at {at}"]
    if typed := _typed_reason(view.reason):
        lines.append(f"Reason: {typed}")
    return tuple(lines)


def draft_approval(view: ApprovalView, now: datetime) -> Message:
    header = f"Agent: {view.agent_name}"
    if view.run_started_at is not None:
        header += f" · Run started {_hhmm(view.run_started_at, view.time_zone)}"
    path = approval_path(view.workspace_id, view.request_id)
    link = public_link(view.public_url, path)
    actions: tuple[tuple[Action, ...], ...] = ()
    if view.status == "pending":
        actions = (
            (
                Action("approve", APPROVAL_LABEL["approve"], "", "primary"),
                Action("deny", APPROVAL_LABEL["deny"], "", "danger"),
            ),
        )
    return Message(
        title=f"Approval needed: {view.tool_name}",
        lines=(header,),
        block=tuple(preview_lines(view.preview)),
        after=_approval_status(view, now),
        severity="warning",
        link=link,
        path=None if link else path,
        actions=actions,
    )


async def approval_with_tokens(
    db: AsyncSession, draft: Message, notification_id: uuid.UUID, view: ApprovalView, now: datetime
) -> Message:
    await tokens.void_open(db, notification_id, now)
    rows = []
    for row in draft.actions:
        filled = []
        for action in row:
            token = await tokens.mint(
                db,
                notification_id=notification_id,
                action=action.kind,
                incident_id=None,
                agent_id=view.agent_id,
                approval_request_id=view.request_id,
                expires_at=view.expires_at,
                now=now,
            )
            filled.append(Action(action.kind, action.label, ACTION_PREFIX + token, action.style))
        rows.append(tuple(filled))
    return dataclasses.replace(draft, actions=tuple(rows))
