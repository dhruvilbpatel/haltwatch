"""Live-update signals say what changed in a workspace, never the data itself.

Ingest and the worker queue a NOTIFY with a small payload; each API process turns it into
an SSE event for the browsers watching that workspace, which then refetch.
"""

import json
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

CHANNEL = "haltwatch_changes"
MAX_IDS = 50  # per list; above this a signal means "refetch everything"


@dataclass(frozen=True)
class Signal:
    agents: frozenset[str] = frozenset()
    runs: frozenset[str] = frozenset()
    incidents: frozenset[str] = frozenset()
    approvals: frozenset[str] = frozenset()
    budgets: bool = False
    all: bool = False
    resync: bool = False


ALL = Signal(all=True)
RESYNC = Signal(resync=True)


def _compact(data: dict[str, Any]) -> str:
    return json.dumps(data, separators=(",", ":"))


def build_payload(
    workspace_id: uuid.UUID | str,
    agent_ids: Iterable[uuid.UUID | str],
    run_ids: Iterable[uuid.UUID | str],
    incident_ids: Iterable[uuid.UUID | str] = (),
    budgets: bool = False,
    approval_ids: Iterable[uuid.UUID | str] = (),
) -> str:
    agents = sorted({str(a) for a in agent_ids})
    runs = sorted({str(r) for r in run_ids})
    incidents = sorted({str(i) for i in incident_ids})
    approvals = sorted({str(p) for p in approval_ids})
    if max(len(agents), len(runs), len(incidents), len(approvals)) > MAX_IDS:
        return _compact({"w": str(workspace_id), "all": True})
    data: dict[str, Any] = {"w": str(workspace_id), "a": agents, "r": runs}
    if incidents:
        data["i"] = incidents
    if approvals:
        data["p"] = approvals
    if budgets:
        data["b"] = True
    return _compact(data)


def _uuid_set(value: Any) -> frozenset[str] | None:
    if not isinstance(value, list):
        return None
    out: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            return None
        try:
            out.add(str(uuid.UUID(item)))
        except ValueError:
            return None
    return frozenset(out)


def parse_payload(payload: str) -> tuple[str, Signal] | None:
    """(workspace ID, signal), or None for anything malformed."""
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("w"), str):
        return None
    try:
        workspace_id = str(uuid.UUID(data["w"]))
    except ValueError:
        return None
    if data.get("all") is True:
        return workspace_id, ALL
    agents = _uuid_set(data.get("a", []))
    runs = _uuid_set(data.get("r", []))
    incidents = _uuid_set(data.get("i", []))
    approvals = _uuid_set(data.get("p", []))
    budgets = data.get("b", False)
    if (
        agents is None
        or runs is None
        or incidents is None
        or approvals is None
        or not isinstance(budgets, bool)
    ):
        return None
    return workspace_id, Signal(
        agents=agents, runs=runs, incidents=incidents, approvals=approvals, budgets=budgets
    )


def merge(signals: Iterable[Signal]) -> Signal:
    items = list(signals)
    if any(s.resync for s in items):
        return RESYNC
    if any(s.all for s in items):
        return ALL
    agents = frozenset[str]().union(*(s.agents for s in items))
    runs = frozenset[str]().union(*(s.runs for s in items))
    incidents = frozenset[str]().union(*(s.incidents for s in items))
    approvals = frozenset[str]().union(*(s.approvals for s in items))
    if max(len(agents), len(runs), len(incidents), len(approvals)) > MAX_IDS:
        return ALL
    return Signal(
        agents=agents,
        runs=runs,
        incidents=incidents,
        approvals=approvals,
        budgets=any(s.budgets for s in items),
    )


def format_event(signal: Signal) -> str:
    if signal.resync:
        return "event: resync\ndata: {}\n\n"
    if signal.all:
        return f"event: changes\ndata: {_compact({'all': True})}\n\n"
    data: dict[str, Any] = {"agents": sorted(signal.agents), "runs": sorted(signal.runs)}
    if signal.incidents:
        data["incidents"] = sorted(signal.incidents)
    if signal.approvals:
        data["approvals"] = sorted(signal.approvals)
    if signal.budgets:
        data["budgets"] = True
    return f"event: changes\ndata: {_compact(data)}\n\n"
