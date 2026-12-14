from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    AuditLog,
    BudgetUsage,
    Incident,
    Run,
    RunBudgetUsage,
)
from haltwatch_server.ingest.otlp import parse_json
from haltwatch_server.ingest.writer import IngestResult, ingest
from haltwatch_server.policy.budgets import (
    apply_exhaustion,
    budget_snapshot,
    check_limit_change,
    period_reset,
)
from haltwatch_server.policy.control import issue_command
from haltwatch_server.policy.incidents import resolve_incident
from haltwatch_server.policy.leases import Granted, grant_lease
from haltwatch_server.pricing.lookup import Price, PriceBook
from helpers import World, make_agent, make_budget, make_world
from otlp_helpers import body, export, model_span, new_span_id, span

D = Decimal
BOOK = PriceBook(
    [
        Price(
            provider="openai",
            model="gpt-4o",
            input_per_mtok=D("2.5"),
            output_per_mtok=D("10"),
            cached_input_per_mtok=None,
            workspace_id=None,
            valid_from=datetime(2000, 1, 1, tzinfo=UTC),
        )
    ]
)
# 1,000 input and 100 output tokens of gpt-4o cost $0.0035, or ₹0.3105 at the bundled 88.712.
ONE_CALL_INR = D("0.3105")


async def _send(db: AsyncSession, w: World, *spans: dict[str, object]) -> IngestResult:
    payload = export(*spans, resource={"haltwatch.agent.id": str(w.agent.id)})
    return await ingest(
        db,
        workspace_id=w.workspace.id,
        resources=parse_json(body(payload)),
        prices=BOOK,
        now=utcnow(),
    )


async def _spent(db: AsyncSession, budget_id: object) -> Decimal:
    value = await db.scalar(
        select(func.coalesce(func.sum(BudgetUsage.spent), 0)).where(
            BudgetUsage.budget_id == budget_id
        )
    )
    return D(value)


async def _incidents(db: AsyncSession, workspace_id: object) -> list[Incident]:
    return list(
        await db.scalars(
            select(Incident).where(Incident.workspace_id == workspace_id).order_by(Incident.id)
        )
    )


async def test_inserted_priced_spans_settle_once(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    day = await make_budget(db, w.workspace.id, limit="200")
    run_budget = await make_budget(db, w.workspace.id, period="run", limit="50", action="stop_run")
    trace = w.run.trace_id
    call = model_span(trace, parent=new_span_id())
    await _send(db, w, call)
    assert await _spent(db, day.id) == ONE_CALL_INR
    rows = list(
        await db.scalars(select(RunBudgetUsage).where(RunBudgetUsage.budget_id == run_budget.id))
    )
    assert [r.spent for r in rows] == [ONE_CALL_INR]
    await _send(db, w, call)  # the same span again: a retried export
    assert await _spent(db, day.id) == ONE_CALL_INR


async def test_stamped_spans_free_what_their_lease_held(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    day = await make_budget(db, w.workspace.id, limit="200")
    granted = await grant_lease(
        db, workspace=w.workspace, agent=w.agent, run_id=w.run.id, rate=w.rate, now=utcnow()
    )
    assert isinstance(granted, Granted)
    stamped = model_span(
        w.run.trace_id, parent=new_span_id(), extra={"haltwatch.lease.id": str(granted.lease.id)}
    )
    await _send(db, w, stamped)
    usage = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == day.id))
    assert usage is not None
    await db.refresh(usage)
    assert (usage.spent, usage.reserved) == (ONE_CALL_INR, D("10") - ONE_CALL_INR)


async def test_unpriced_calls_settle_nothing(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    day = await make_budget(db, w.workspace.id)
    await _send(db, w, model_span(w.run.trace_id, parent=new_span_id(), model="mystery-model"))
    assert await _spent(db, day.id) == 0


async def test_one_big_call_past_the_limit_opens_one_incident_and_pauses(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.30")  # one call costs ₹0.3105
    first = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = first.exhaustions
    applied = await apply_exhaustion(db, incident_id, utcnow())
    assert applied.agent_ids == {w.agent.id}
    agent = await db.get(Agent, w.agent.id, populate_existing=True)
    assert agent is not None
    assert (agent.status, agent.status_cause, agent.status_incident_id) == (
        "paused",
        "budget",
        incident_id,
    )
    second = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert second.exhaustions == [incident_id]  # the same incident, not a new one
    [incident] = await _incidents(db, w.workspace.id)
    assert (incident.severity, incident.details["action"]) == ("critical", "pause")
    assert "Daily budget for" in incident.summary and "0.31 INR of 0.30 INR" in incident.summary


async def _hold(db: AsyncSession, budget_id: object, amount: str) -> None:
    """Leave a lease's unspent allowance reserved, as a granted lease does."""
    usage = await db.scalar(select(BudgetUsage).where(BudgetUsage.budget_id == budget_id))
    assert usage is not None
    usage.reserved = D(amount)
    await db.flush()


async def test_a_settle_triggered_stop_shows_the_settled_spend_not_the_holds(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="0.50")
    await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    await _hold(db, budget.id, "0.50")  # an open lease's allowance, not spend
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert len(result.exhaustions) == 1
    [incident] = await _incidents(db, w.workspace.id)
    assert "0.62 INR of 0.50 INR" in incident.summary
    assert D(incident.details["spent"]) == 2 * ONE_CALL_INR
    assert D(incident.details["settled"]) == 2 * ONE_CALL_INR


async def test_a_limit_change_stop_shows_the_settled_spend_not_the_holds(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="200")
    await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    await _hold(db, budget.id, "0.50")
    budget.limit_amount = D("0.20")
    await db.flush()
    await check_limit_change(db, budget, w.workspace, utcnow())
    [incident] = await _incidents(db, w.workspace.id)
    assert "0.31 INR of 0.20 INR" in incident.summary
    assert D(incident.details["spent"]) == ONE_CALL_INR
    assert D(incident.details["settled"]) == ONE_CALL_INR


async def test_soft_alert_opens_once_without_action(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.38")  # 0.3105 is 81.7%
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert result.exhaustions == []
    [incident] = await _incidents(db, w.workspace.id)
    assert incident.severity == "info" and incident.dedupe_key is not None
    assert incident.dedupe_key.startswith("budget_soft:")


async def test_otel_agent_budgets_only_alert(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org(), connection="otel")
    await make_budget(db, w.workspace.id, limit="0.10", agent_id=w.agent.id)
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    assert (await apply_exhaustion(db, incident_id, utcnow())).agent_ids == set()
    [incident] = await _incidents(db, w.workspace.id)
    assert (incident.severity, incident.details["action"]) == ("warning", "alert")


async def test_workspace_budget_pauses_every_sdk_agent(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    second = await make_agent(db, w.workspace.id, connection="sdk")
    otel = await make_agent(db, w.workspace.id, connection="otel")
    await make_budget(db, w.workspace.id, limit="0.10")
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    applied = await apply_exhaustion(db, incident_id, utcnow())
    assert applied.agent_ids == {w.agent.id, second.id}
    refreshed = await db.get(Agent, otel.id, populate_existing=True)
    assert refreshed is not None and refreshed.status == "active"
    incident = await db.get(Incident, incident_id, populate_existing=True)
    assert incident is not None and incident.agent_id is None
    assert sorted(incident.details["agent_ids"]) == sorted([str(w.agent.id), str(second.id)])


async def test_reapplying_adds_newly_paused_agents_to_the_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.10")
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    await apply_exhaustion(db, incident_id, utcnow())
    late = await make_agent(db, w.workspace.id, connection="sdk")
    assert (await apply_exhaustion(db, incident_id, utcnow())).agent_ids == {late.id}
    incident = await db.get(Incident, incident_id, populate_existing=True)
    assert incident is not None
    assert sorted(incident.details["agent_ids"]) == sorted([str(w.agent.id), str(late.id)])


async def test_run_budget_stops_only_the_run(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, period="run", limit="0.10", action="stop_run")
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    applied = await apply_exhaustion(db, incident_id, utcnow())
    assert applied.run_ids == {w.run.id}
    run = await db.get(Run, w.run.id, populate_existing=True)
    agent = await db.get(Agent, w.agent.id, populate_existing=True)
    assert run is not None and (run.status, run.error_summary) == ("stopped", "Run budget exceeded")
    assert agent is not None and agent.status == "active"
    [audit] = list(await db.scalars(select(AuditLog).where(AuditLog.action == "run.stopped")))
    assert (audit.actor_type, audit.target_type, audit.target_id) == (
        "system",
        "run",
        str(w.run.id),
    )
    assert audit.workspace_id == w.workspace.id
    assert audit.details["incident_id"] == str(incident_id)


async def test_workspace_run_budget_only_alerts_for_otel_runs(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org(), connection="otel")
    budget = await make_budget(db, w.workspace.id, period="run", limit="0.10", action="stop_run")
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    assert (await apply_exhaustion(db, incident_id, utcnow())).run_ids == set()
    run = await db.get(Run, w.run.id, populate_existing=True)
    assert run is not None and run.status == "running"
    [incident] = await _incidents(db, w.workspace.id)
    assert (incident.severity, incident.details["action"]) == ("warning", "alert")
    # Saving the limit again finds the same alert-only incident.
    assert await check_limit_change(db, budget, w.workspace, utcnow()) == [incident_id]


async def test_otel_run_lowered_limit_only_alerts(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org(), connection="otel")
    budget = await make_budget(db, w.workspace.id, period="run", limit="200", action="stop_run")
    await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    budget.limit_amount = D("0.10")
    await db.flush()
    [incident_id] = await check_limit_change(db, budget, w.workspace, utcnow())
    incident = await db.get(Incident, incident_id)
    assert incident is not None and incident.details["action"] == "alert"
    assert (await apply_exhaustion(db, incident_id, utcnow())).run_ids == set()


async def test_root_span_outcome_stopped_closes_the_run_as_stopped(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    root = span(
        w.run.trace_id,
        name="invoke_agent bot",
        status=2,
        attributes={
            "gen_ai.operation.name": "invoke_agent",
            "haltwatch.run.outcome": "stopped",
            "haltwatch.run.stop_reason": "Paused by Haltwatch: daily budget exhausted",
        },
    )
    await _send(db, w, root)
    run = await db.get(Run, w.run.id, populate_existing=True)
    assert run is not None and run.status == "stopped"
    assert run.error_summary == "Paused by Haltwatch: daily budget exhausted"


async def test_lowering_a_limit_below_spend_exhausts_now(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="200")
    await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    budget.limit_amount = D("0.20")
    await db.flush()
    [incident_id] = await check_limit_change(db, budget, w.workspace, utcnow())
    assert (await db.get(Incident, incident_id)) is not None


async def test_snapshot_reports_state(db: AsyncSession, make_org: MakeOrg) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="0.38")
    await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    snap = await budget_snapshot(db, budget, w.workspace, utcnow())
    assert snap.spent == ONE_CALL_INR and snap.state == "soft_alert" and snap.percent == D("81.7")
    assert snap.period_start is not None and snap.period_end is not None


async def test_period_reset_resumes_only_budget_pauses(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    w = await make_world(db, org)
    manual = await make_world(db, org)
    await make_budget(db, w.workspace.id, limit="0.10", agent_id=w.agent.id)
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    await apply_exhaustion(db, incident_id, utcnow())
    await issue_command(
        db,
        manual.agent,
        "pause",
        source="system",
        issued_by=None,
        reason="by hand",
        idempotency_key=None,
        now=utcnow(),
    )
    incident = await db.get(Incident, incident_id)
    assert incident is not None
    period_end = datetime.fromisoformat(incident.details["period_end"])
    touched = await period_reset(db, period_end + timedelta(seconds=1))
    assert touched == {w.workspace.id}
    resumed = await db.get(Agent, w.agent.id, populate_existing=True)
    still = await db.get(Agent, manual.agent.id, populate_existing=True)
    assert resumed is not None and resumed.status == "active"
    assert still is not None and still.status == "paused"
    await db.refresh(incident)
    assert (incident.status, incident.resolution) == ("resolved", "period_reset")


async def test_period_reset_resumes_after_a_manual_resolve(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.10", agent_id=w.agent.id)
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    await apply_exhaustion(db, incident_id, utcnow())
    incident = await db.get(Incident, incident_id)
    assert incident is not None
    await resolve_incident(db, incident, resolution="manual", now=utcnow())
    paused = await db.get(Agent, w.agent.id, populate_existing=True)
    assert paused is not None and (paused.status, paused.status_cause) == ("paused", "budget")
    period_end = datetime.fromisoformat(incident.details["period_end"])
    assert await period_reset(db, period_end - timedelta(seconds=1)) == set()
    assert await period_reset(db, period_end + timedelta(seconds=1)) == {w.workspace.id}
    resumed = await db.get(Agent, w.agent.id, populate_existing=True)
    assert resumed is not None and resumed.status == "active"
    await db.refresh(incident)
    assert incident.resolution == "manual"  # a resolved incident is left as it was


async def test_apply_does_nothing_under_a_resolved_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.10")
    result = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = result.exhaustions
    incident = await db.get(Incident, incident_id)
    assert incident is not None
    await resolve_incident(db, incident, resolution="manual", now=utcnow())
    assert (await apply_exhaustion(db, incident_id, utcnow())).agent_ids == set()
    agent = await db.get(Agent, w.agent.id, populate_existing=True)
    assert agent is not None and agent.status == "active"


async def _resume(db: AsyncSession, agent: Agent) -> None:
    await issue_command(
        db,
        agent,
        "resume",
        source="dashboard",
        issued_by=None,
        reason="limit raised",
        idempotency_key=None,
        now=utcnow(),
    )


async def test_exhaustion_after_a_manual_resolve_opens_a_new_incident_and_acts(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.10")
    first = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [first_id] = first.exhaustions
    await apply_exhaustion(db, first_id, utcnow())
    old = await db.get(Incident, first_id)
    assert old is not None
    await resolve_incident(db, old, resolution="manual", now=utcnow())
    await _resume(db, w.agent)
    second = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [second_id] = second.exhaustions
    assert second_id != first_id
    assert (await apply_exhaustion(db, second_id, utcnow())).agent_ids == {w.agent.id}
    agent = await db.get(Agent, w.agent.id, populate_existing=True)
    assert agent is not None
    assert (agent.status, agent.status_incident_id) == ("paused", second_id)
    new = await db.get(Incident, second_id)
    assert new is not None and (new.status, new.severity) == ("open", "critical")
    # While the new incident is open, further crossings still find it.
    third = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert third.exhaustions == [second_id]
    assert len([i for i in await _incidents(db, w.workspace.id) if i.severity != "info"]) == 2


async def test_alert_budget_stays_deduped_after_a_manual_resolve(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    await make_budget(db, w.workspace.id, limit="0.10", action="alert")
    first = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [first_id] = first.exhaustions
    old = await db.get(Incident, first_id)
    assert old is not None
    await resolve_incident(db, old, resolution="manual", now=utcnow())
    second = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert second.exhaustions == [first_id]  # no new alert incident in the same period


async def test_switching_an_exhausted_alert_budget_to_pause_takes_effect(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="0.10", action="alert")
    first = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = first.exhaustions
    assert (await apply_exhaustion(db, incident_id, utcnow())).agent_ids == set()
    budget.action_on_exceed = "pause"
    await db.flush()
    second = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert second.exhaustions == [incident_id]
    assert (await apply_exhaustion(db, incident_id, utcnow())).agent_ids == {w.agent.id}
    incident = await db.get(Incident, incident_id, populate_existing=True)
    assert incident is not None
    assert (incident.details["action"], incident.severity, incident.action_taken) == (
        "pause",
        "critical",
        "Paused the agent",
    )


async def test_switching_an_exhausted_pause_budget_to_kill_takes_effect(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    w = await make_world(db, await make_org())
    budget = await make_budget(db, w.workspace.id, limit="0.10")
    first = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    [incident_id] = first.exhaustions
    await apply_exhaustion(db, incident_id, utcnow())
    budget.action_on_exceed = "kill"
    await db.flush()
    second = await _send(db, w, model_span(w.run.trace_id, parent=new_span_id()))
    assert second.exhaustions == [incident_id]
    assert (await apply_exhaustion(db, incident_id, utcnow())).agent_ids == {w.agent.id}
    agent = await db.get(Agent, w.agent.id, populate_existing=True)
    assert agent is not None and agent.status == "killed"
    incident = await db.get(Incident, incident_id, populate_existing=True)
    assert incident is not None and incident.details["action"] == "kill"
