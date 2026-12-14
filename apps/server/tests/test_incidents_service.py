from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import IncidentEvent, User
from haltwatch_server.errors import ConflictError
from haltwatch_server.policy.incidents import (
    acknowledge_incident,
    add_event,
    open_incident,
    resolve_incident,
)


async def _events(db: AsyncSession, incident_id: object) -> list[tuple[str, str]]:
    rows = await db.execute(
        select(IncidentEvent.kind, IncidentEvent.message)
        .where(IncidentEvent.incident_id == incident_id)
        .order_by(IncidentEvent.at, IncidentEvent.id)
    )
    return [(kind, message) for kind, message in rows if kind != "notified"]


async def test_open_writes_an_opened_event(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    incident, created = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="budget_exceeded",
        severity="critical",
        summary="Daily budget exhausted",
        details={"limit": "200"},
        now=utcnow(),
    )
    assert created and incident.status == "open" and incident.summary == "Daily budget exhausted"
    assert await _events(db, incident.id) == [("opened", "Daily budget exhausted")]


async def test_same_dedupe_key_returns_the_existing_incident(
    db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    kwargs = dict(
        workspace_id=org.workspace_id,
        type="budget_exceeded",
        severity="critical",
        summary="s",
        details={},
        dedupe_key="budget:x:2026-10-10",
        now=utcnow(),
    )
    first, created = await open_incident(db, **kwargs)  # type: ignore[arg-type]
    second, again = await open_incident(db, **kwargs)  # type: ignore[arg-type]
    assert created and not again and first.id == second.id
    assert len(await _events(db, first.id)) == 1


async def test_acknowledge_then_resolve(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    owner = await db.get(User, org.owner_id)
    assert owner is not None
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="other",
        severity="info",
        summary="s",
        details={},
        now=utcnow(),
    )
    await acknowledge_incident(db, incident, owner, utcnow())
    assert incident.status == "acknowledged" and incident.acknowledged_by == owner.id
    try:
        await acknowledge_incident(db, incident, owner, utcnow())
    except ConflictError:
        pass
    else:
        raise AssertionError("acknowledging twice must conflict")
    await resolve_incident(db, incident, resolution="manual", now=utcnow(), user=owner, note="ok")
    assert incident.status == "resolved" and incident.resolution == "manual"
    kinds = [kind for kind, _ in await _events(db, incident.id)]
    assert kinds == ["opened", "acknowledged", "resolved"]
    try:
        await resolve_incident(db, incident, resolution="manual", now=utcnow(), user=owner)
    except ConflictError:
        pass
    else:
        raise AssertionError("resolving twice must conflict")


async def test_add_event_records_actor(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="other",
        severity="info",
        summary="s",
        details={},
        now=utcnow(),
    )
    await add_event(
        db, incident.id, kind="action", message="Paused invoice-bot", details={"agent": "a"}
    )
    assert (await _events(db, incident.id))[-1] == ("action", "Paused invoice-bot")
