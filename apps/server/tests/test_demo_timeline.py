"""scripts/demo_timeline.py: the --only filter and milestones() against a canned API."""

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "demo_timeline.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("demo_timeline", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["demo_timeline"] = module
    spec.loader.exec_module(module)
    return module


timeline = _load()
WS = "ws1"
T0 = "2026-10-18T10:00:00+00:00"
T1 = "2026-10-18T10:01:30+00:00"


def _api(
    agents: list[dict[str, Any]],
    runs: dict[str, list[dict[str, Any]]],
    incidents: dict[tuple[str, str], list[dict[str, Any]]],
) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        q = request.url.params
        path = request.url.path
        assert path.startswith(f"/api/workspaces/{WS}/")
        kind = path.rsplit("/", 1)[1]
        if kind == "agents":
            items = agents
        elif kind == "runs":
            items = runs.get(q["agent_id"], [])
        elif kind == "incidents":
            items = incidents.get((q["type"], q["agent_id"]), [])
        else:
            items = []
        return httpx.Response(200, json={"items": items, "next_cursor": None})

    return httpx.Client(base_url="http://demo", transport=httpx.MockTransport(handler))


def _agent(name: str, status: str = "active") -> dict[str, Any]:
    return {"id": f"id-{name}", "name": name, "status": status, "status_changed_at": T1}


def test_milestones_reads_runs_and_incidents() -> None:
    client = _api(
        [_agent("support-langgraph"), _agent("support-pydantic"), _agent("looper", "paused")],
        {"id-support-langgraph": [{"ended_at": T1}, {"ended_at": T0}]},
        {
            ("loop_detected", "id-looper"): [{"severity": "critical", "opened_at": T1}],
            ("budget_exceeded", "id-looper"): [],
        },
    )
    found = timeline.milestones(client, WS)
    assert found["support-langgraph first finished run"] == datetime.fromisoformat(T0)
    assert found["support-pydantic first finished run"] is None
    assert found["support-claude first finished run"] is None  # agent not created yet
    assert found["looper loop incident"] == datetime.fromisoformat(T1)
    assert found["looper paused"] == datetime.fromisoformat(T1)
    assert found["budget-adk budget stop"] is None
    assert datetime.fromisoformat(T0).tzinfo is UTC


def test_budget_alert_with_info_severity_is_not_a_stop() -> None:
    client = _api(
        [_agent("budget-adk")],
        {},
        {("budget_exceeded", "id-budget-adk"): [{"severity": "info", "opened_at": T0}]},
    )
    assert timeline.milestones(client, WS)["budget-adk budget stop"] is None


def test_only_picks_the_milestones_of_the_named_groups() -> None:
    assert timeline.select_milestones("support,loop") == (
        "support-langgraph first finished run",
        "support-pydantic first finished run",
        "support-claude first finished run",
        "looper loop incident",
    )
    assert timeline.select_milestones(None) == timeline.MILESTONES
    assert timeline.select_milestones("loop") == ("looper loop incident",)


def test_only_with_an_unknown_group_exits_2_with_one_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert timeline.main(["--only", "support,bogus"]) == 2
    out = capsys.readouterr()
    lines = (out.out + out.err).strip().splitlines()
    assert len(lines) == 1
    assert "bogus" in lines[0]
    assert "support" in lines[0]  # lists the valid names
