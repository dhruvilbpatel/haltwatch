import time
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent, Command, Incident, IncidentEvent, Run, Span, User
from haltwatch_server.detection.loops import apply_loop
from haltwatch_server.ingest import writer
from haltwatch_server.ingest.otlp import parse_json
from haltwatch_server.ingest.writer import IngestResult, ingest
from haltwatch_server.policy.control import issue_command
from haltwatch_server.pricing.lookup import PriceBook
from helpers import World, make_world
from otlp_helpers import body, export, new_span_id, new_trace_id, tool_span

NO_PRICES = PriceBook([])


def calls(
    trace: str, count: int, *, arguments: str = '{"q": 1}', offset_s: float = -60
) -> list[dict[str, Any]]:
    # A parent keeps each call from being the run's root, so the run stays `running`.
    start = time.time_ns() + int(offset_s * 10**9)
    parent = new_span_id()
    return [
        tool_span(
            trace, parent=parent, tool="search", arguments=arguments, start_ns=start + n * 10**6
        )
        for n in range(count)
    ]


async def send(db: AsyncSession, w: World, spans: list[dict[str, Any]]) -> IngestResult:
    payload = export(*spans, resource={"haltwatch.agent.id": str(w.agent.id)})
    return await ingest(
        db,
        workspace_id=w.workspace.id,
        resources=parse_json(body(payload)),
        prices=NO_PRICES,
        now=utcnow(),
    )


async def loops(db: AsyncSession, agent: Agent) -> list[Incident]:
    return list(
        await db.scalars(
            select(Incident)
            .where(Incident.agent_id == agent.id, Incident.type == "loop_detected")
            .order_by(Incident.opened_at, Incident.id)
        )
    )


async def test_five_identical_calls_open_an_incident_and_pause(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    result = await send(db, w, calls(new_trace_id(), 5))
    [incident] = await loops(db, w.agent)
    assert result.loops == [incident.id]
    assert incident.summary == "Loop: search called 5 times with the same input"
    assert incident.severity == "critical"
    assert incident.details["count"] == 5 and incident.details["threshold"] == 5
    assert await apply_loop(db, incident.id, utcnow())
    await db.refresh(w.agent)
    assert (w.agent.status, w.agent.status_cause, w.agent.status_incident_id) == (
        "paused",
        "loop",
        incident.id,
    )
    command = await db.scalar(select(Command).where(Command.agent_id == w.agent.id))
    assert command is not None and (command.type, command.source) == ("pause", "system")
    assert not await apply_loop(db, incident.id, utcnow())  # idempotent


async def test_calls_count_across_batches_but_not_across_inputs(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    trace = new_trace_id()
    assert (await send(db, w, calls(trace, 4))).loops == []
    assert (await send(db, w, calls(trace, 1, arguments='{"q": 2}'))).loops == []
    assert len((await send(db, w, calls(trace, 1))).loops) == 1


async def test_thresholds_follow_the_agent_then_the_workspace(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    w.agent.loop_threshold = 0  # off
    await db.flush()
    assert (await send(db, w, calls(new_trace_id(), 20))).loops == []
    w.agent.loop_threshold = None
    w.workspace.loop_threshold = 3
    await db.flush()
    assert len((await send(db, w, calls(new_trace_id(), 3))).loops) == 1


async def test_a_watch_only_agent_gets_an_incident_only(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org(), connection="otel")
    [incident_id] = (await send(db, w, calls(new_trace_id(), 5))).loops
    incident = await db.get(Incident, incident_id)
    assert incident is not None and incident.severity == "warning"
    notes = list(
        await db.scalars(
            select(IncidentEvent.message).where(
                IncidentEvent.incident_id == incident_id, IncidentEvent.kind == "note"
            )
        )
    )
    assert notes == ["This agent connects through OpenTelemetry, so Haltwatch can't pause it."]
    assert not await apply_loop(db, incident_id, utcnow())
    await db.refresh(w.agent)
    assert w.agent.status == "active"


async def test_a_retried_export_does_not_double_count(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    spans = calls(new_trace_id(), 3)
    assert (await send(db, w, spans)).loops == []
    assert (await send(db, w, spans)).loops == []  # same span IDs: duplicates


async def test_an_agent_already_paused_gets_one_note(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    w = await make_world(db, org)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db,
        w.agent,
        "pause",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="manual",
        now=utcnow(),
    )
    trace = new_trace_id()
    [incident_id] = (await send(db, w, calls(trace, 5))).loops
    assert not await apply_loop(db, incident_id, utcnow())
    assert (await send(db, w, calls(trace, 1))).loops == [incident_id]  # still unresolved
    assert not await apply_loop(db, incident_id, utcnow())
    notes = list(
        await db.scalars(
            select(IncidentEvent.message).where(
                IncidentEvent.incident_id == incident_id, IncidentEvent.kind == "note"
            )
        )
    )
    assert notes == [f"{w.agent.name} was already paused"]
    incident = await db.get(Incident, incident_id, populate_existing=True)
    assert incident is not None
    assert incident.action_taken == "None: the agent was already paused"
    await db.refresh(w.agent)
    assert w.agent.status_cause == "manual"


async def test_resume_restarts_the_count(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    w = await make_world(db, org)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    trace = new_trace_id()
    [first] = (await send(db, w, calls(trace, 5))).loops
    await apply_loop(db, first, utcnow())
    await issue_command(
        db,
        w.agent,
        "resume",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="resume",
        now=utcnow(),
    )
    run = await db.scalar(select(Run).where(Run.trace_id == trace))
    assert run is not None
    await db.refresh(run)
    assert run.loop_checked_from is not None
    resumed = list(
        await db.scalars(
            select(IncidentEvent.message).where(
                IncidentEvent.incident_id == first, IncidentEvent.kind == "action"
            )
        )
    )
    assert f"Resumed by {owner.email} from the dashboard" in resumed
    assert (await send(db, w, calls(trace, 1, offset_s=2))).loops == []
    [second] = (await send(db, w, calls(trace, 4, offset_s=3))).loops
    assert second != first
    assert await apply_loop(db, second, utcnow())
    await db.refresh(w.agent)
    assert (w.agent.status, w.agent.status_cause) == ("paused", "loop")


async def test_a_killed_agent_stays_killed(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    w = await make_world(db, org)
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    await issue_command(
        db,
        w.agent,
        "kill",
        source="dashboard",
        issued_by=owner,
        reason=None,
        idempotency_key="kill",
        now=utcnow(),
    )
    [incident_id] = (await send(db, w, calls(new_trace_id(), 5))).loops
    assert not await apply_loop(db, incident_id, utcnow())
    await db.refresh(w.agent)
    assert w.agent.status == "killed"


async def test_the_ingest_endpoint_pauses_after_commit(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    w = await make_world(db, org)
    payload = export(*calls(new_trace_id(), 5), resource={"haltwatch.agent.id": str(w.agent.id)})
    response = await client.post(
        "/v1/traces",
        content=body(payload),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    assert response.status_code == 200, response.text
    await db.refresh(w.agent)
    assert (w.agent.status, w.agent.status_cause) == ("paused", "loop")


async def test_an_archived_agent_gets_a_note_not_an_error(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    w.agent.status = "archived"
    await db.flush()
    [incident_id] = (await send(db, w, calls(new_trace_id(), 5))).loops
    assert not await apply_loop(db, incident_id, utcnow())
    notes = list(
        await db.scalars(
            select(IncidentEvent.message).where(
                IncidentEvent.incident_id == incident_id, IncidentEvent.kind == "note"
            )
        )
    )
    assert notes == [f"{w.agent.name} was already archived"]
    incident = await db.get(Incident, incident_id, populate_existing=True)
    assert incident is not None
    assert incident.action_taken == "None: the agent was already archived"


async def test_a_failed_loop_check_keeps_the_spans(
    db: AsyncSession, make_org: MakeOrg, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await make_world(db, await make_org())

    async def broken(db: AsyncSession, *_args: object) -> list[object]:
        await db.execute(text("SELECT 1"))
        raise DBAPIError("SELECT ...", {}, Exception("connection reset"))

    monkeypatch.setattr(writer, "find_loops", broken)
    trace = new_trace_id()
    result = await send(db, w, calls(trace, 5))
    assert (result.accepted, result.loops) == (5, [])
    stored = await db.scalar(
        select(func.count()).select_from(Span).where(Span.agent_id == w.agent.id)
    )
    assert stored == 5
    assert await loops(db, w.agent) == []
