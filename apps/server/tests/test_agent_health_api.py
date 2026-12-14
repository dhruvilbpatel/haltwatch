from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg, MakeUser
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import AuditLog, Incident
from haltwatch_server.policy.incidents import open_incident
from helpers import make_agent, sign_in


def health_url(ws: object, agent: object) -> str:
    return f"/api/workspaces/{ws}/agents/{agent}/health"


async def test_an_owner_makes_an_agent_always_on(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id),
        json={"lifecycle": "always_on", "dead_after_s": 300},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["lifecycle"] == "always_on"
    assert data["health_settings"]["dead_after_s"] == 300
    assert data["health_settings"]["stuck_after_min"] == 10  # the workspace default
    assert data["health_settings"]["overrides"] == {
        "dead_after_s": 300,
        "stuck_after_min": None,
        "loop_threshold": None,
    }
    audit = await db.scalar(
        select(AuditLog).where(
            AuditLog.target_id == str(agent.id),
            AuditLog.action == "agent.health_settings_updated",
        )
    )
    assert audit is not None
    assert set(audit.details["changed"]) == {"lifecycle", "dead_after_s"}


async def test_null_goes_back_to_the_default_and_zero_turns_loops_off(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk", stuck_after_min=30)
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id),
        json={"stuck_after_min": None, "loop_threshold": 0},
    )
    assert response.status_code == 200, response.text
    settings = response.json()["health_settings"]
    assert settings["stuck_after_min"] == 10
    assert settings["loop_threshold"] == 0
    assert settings["overrides"]["loop_threshold"] == 0


async def test_a_schedule_sets_the_next_due_time(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id),
        json={"lifecycle": "scheduled", "schedule": " 0  *  * * * ", "schedule_grace_min": 15},
    )
    assert response.status_code == 200, response.text
    settings = response.json()["health_settings"]
    assert settings["schedule"] == "0 * * * *"
    assert settings["schedule_valid"] is True
    assert settings["schedule_grace_min"] == 15
    assert settings["next_due_at"] is not None


async def test_validation_errors_name_the_field(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    url = health_url(org.workspace_id, agent.id)
    cases = [
        ({"schedule": "every hour"}, "body.schedule: Enter a cron expression with 5 fields"),
        ({"lifecycle": "scheduled"}, "body.schedule: Add a schedule for a scheduled agent"),
        ({"dead_after_s": 10}, "body.dead_after_s"),
        ({"loop_threshold": 1}, "body.loop_threshold: Enter 0 to turn loop detection off"),
        ({"lifecycle": None}, "body.lifecycle"),
        ({"schedule_grace_min": None}, "body.schedule_grace_min"),
        ({"unknown": 1}, "body.unknown"),
    ]
    for payload, expected in cases:
        response = await client.patch(url, json=payload)
        assert response.status_code == 422, (payload, response.text)
        assert expected in response.json()["error"]["message"], payload


async def test_leaving_always_on_resolves_the_dead_incident(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    now = utcnow()
    agent = await make_agent(
        db,
        org.workspace_id,
        connection="sdk",
        lifecycle="always_on",
        health="dead",
        last_seen_at=now - timedelta(hours=1),
    )
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="agent_dead",
        severity="critical",
        summary="gone",
        details={},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"dead:{agent.id}:x",
    )
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id), json={"lifecycle": "short_lived"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["health"] == "healthy"
    await db.refresh(incident)
    assert (incident.status, incident.resolution) == ("resolved", "auto")


async def test_clearing_the_schedule_resolves_a_missed_schedule(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    now = utcnow()
    agent = await make_agent(
        db,
        org.workspace_id,
        connection="sdk",
        lifecycle="scheduled",
        schedule="0 * * * *",
        next_due_at=now,
    )
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="schedule_missed",
        severity="warning",
        summary="missed",
        details={"due_at": now.isoformat()},
        now=now,
        agent_id=agent.id,
        dedupe_key=f"schedule:{agent.id}:x",
    )
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id),
        json={"lifecycle": "short_lived", "schedule": None},
    )
    assert response.status_code == 200, response.text
    assert response.json()["health_settings"]["next_due_at"] is None
    await db.refresh(incident)
    assert incident.status == "resolved"


async def test_viewers_read_but_cannot_change(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_user: MakeUser
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk")
    viewer = await make_user(org, workspace_role="viewer")
    await sign_in(client, viewer.email)
    read = await client.get(f"/api/workspaces/{org.workspace_id}/agents/{agent.id}")
    assert read.status_code == 200
    assert read.json()["health_settings"]["loop_threshold"] == 5
    response = await client.patch(
        health_url(org.workspace_id, agent.id), json={"lifecycle": "always_on"}
    )
    assert response.status_code == 403
    preview = await client.post(
        f"/api/workspaces/{org.workspace_id}/cron-preview", json={"schedule": "0 9 * * 1-5"}
    )
    assert preview.status_code == 200
    assert len(preview.json()["next_runs"]) == 3


async def test_cron_preview_rejects_a_bad_expression(
    client: httpx.AsyncClient, make_org: MakeOrg
) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    response = await client.post(
        f"/api/workspaces/{org.workspace_id}/cron-preview", json={"schedule": "0 0 * *"}
    )
    assert response.status_code == 422
    assert response.json()["error"]["message"].startswith("body.schedule: Enter a cron")


async def test_an_unreadable_saved_schedule_is_flagged(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(
        db, org.workspace_id, connection="sdk", lifecycle="scheduled", schedule="nonsense"
    )
    await sign_in(client, org.owner_email)
    response = await client.get(f"/api/workspaces/{org.workspace_id}/agents/{agent.id}")
    assert response.json()["health_settings"]["schedule_valid"] is False


async def test_workspace_health_defaults(client: httpx.AsyncClient, make_org: MakeOrg) -> None:
    org = await make_org()
    await sign_in(client, org.owner_email)
    url = f"/api/workspaces/{org.workspace_id}"
    response = await client.patch(
        url, json={"dead_after_s": 600, "stuck_after_min": 30, "loop_threshold": 8}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["dead_after_s"], data["stuck_after_min"], data["loop_threshold"]) == (600, 30, 8)
    for payload in ({"dead_after_s": 29}, {"stuck_after_min": 0}, {"loop_threshold": 0}):
        bad = await client.patch(url, json=payload)
        assert bad.status_code == 422, payload


async def test_agent_fields_in_the_list(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk", lifecycle="always_on")
    await sign_in(client, org.owner_email)
    response = await client.get(f"/api/workspaces/{org.workspace_id}/agents")
    [item] = [a for a in response.json()["items"] if a["id"] == str(agent.id)]
    assert item["lifecycle"] == "always_on"
    assert item["stopped_at"] is None and item["status_incident_id"] is None
    assert item["health_settings"]["dead_after_s"] == 120
    assert (await db.scalar(select(Incident.id).where(Incident.agent_id == agent.id))) is None


async def test_scheduled_with_an_unreadable_saved_schedule_is_a_422(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(db, org.workspace_id, connection="sdk", schedule="nonsense")
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id), json={"lifecycle": "scheduled"}
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["message"].startswith("body.schedule: Enter a cron")


async def test_an_unreadable_saved_schedule_does_not_block_other_settings(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    agent = await make_agent(
        db, org.workspace_id, connection="sdk", lifecycle="scheduled", schedule="nonsense"
    )
    await sign_in(client, org.owner_email)
    response = await client.patch(health_url(org.workspace_id, agent.id), json={"dead_after_s": 60})
    assert response.status_code == 200, response.text
    assert response.json()["health_settings"]["dead_after_s"] == 60


async def test_another_workspaces_agent_is_not_found(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg
) -> None:
    org = await make_org()
    other = await make_org()
    agent = await make_agent(db, other.workspace_id, connection="sdk")
    await sign_in(client, org.owner_email)
    response = await client.patch(
        health_url(org.workspace_id, agent.id), json={"lifecycle": "always_on"}
    )
    assert response.status_code == 404
