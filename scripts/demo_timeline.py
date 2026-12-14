"""Watch the demo and print when each scenario of the demo's timeline first shows.

    uv run python scripts/demo_timeline.py [--url http://127.0.0.1:8180] \
        [--login deploy/demo/demo-login.txt] [--minutes 13] [--only support,loop]

Start it with or right after `./demo.sh up` (or `./demo.sh reset --yes`). It signs in as the
demo owner with the login file, which it reads but never prints, and asks the API every 5 s.
Each milestone gets one line with its elapsed time, counted from when the seed created the
demo agents (--from-now: from when this script started) to the server's own timestamp (when
the run ended, the incident opened, and so on). Exit code 0 once every milestone has shown,
1 if some are still missing after --minutes, 2 if it can't sign in or --only names an unknown
group. --only waits for just those groups: support, loop, budget, approval, dead, stuck, schedule.
"""

import argparse
import re
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

POLL = 5.0
SUPPORT_AGENTS = ("support-langgraph", "support-pydantic", "support-claude")
# milestone -> (incident type, agent name)
INCIDENTS = {
    "looper loop incident": ("loop_detected", "looper"),
    "budget-adk budget stop": ("budget_exceeded", "budget-adk"),
    "heartbeat-dead dead incident": ("agent_dead", "heartbeat-dead"),
    "stuck stuck incident": ("run_stuck", "stuck"),
    "nightly-report missed schedule": ("schedule_missed", "nightly-report"),
}
MILESTONES = (
    *(f"{name} first finished run" for name in SUPPORT_AGENTS),
    "looper loop incident",
    "looper paused",
    "budget-adk budget stop",
    "mailer-openai pending approval",
    "heartbeat-dead dead incident",
    "stuck stuck incident",
    "nightly-report missed schedule",
)
# --only group -> its milestones
GROUPS = {
    "support": tuple(f"{name} first finished run" for name in SUPPORT_AGENTS),
    "loop": ("looper loop incident",),
    "budget": ("budget-adk budget stop",),
    "approval": ("mailer-openai pending approval",),
    "dead": ("heartbeat-dead dead incident",),
    "stuck": ("stuck stuck incident",),
    "schedule": ("nightly-report missed schedule",),
}


def select_milestones(only: str | None) -> tuple[str, ...]:
    """The milestones to wait for: all of them, or those of the comma-separated groups.
    Raises ValueError (one plain line) for an unknown group name."""
    if only is None:
        return MILESTONES
    names = [n.strip() for n in only.split(",") if n.strip()]
    unknown = [n for n in names if n not in GROUPS]
    if unknown or not names:
        bad = ", ".join(unknown) or repr(only)
        raise ValueError(f"--only doesn't know {bad}; use any of {', '.join(GROUPS)}")
    wanted = {m for n in names for m in GROUPS[n]}
    return tuple(m for m in MILESTONES if m in wanted)


def _at(value: Any) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _items(client: httpx.Client, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Every item of a paged list, newest first."""
    cursor: str | None = None
    while True:
        page_params = {**params, "limit": 200, **({"cursor": cursor} if cursor else {})}
        reply = client.get(path, params=page_params)
        reply.raise_for_status()
        page = reply.json()
        yield from page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            return


def _earliest(values: Iterator[datetime | None]) -> datetime | None:
    seen = [v for v in values if v is not None]
    return min(seen) if seen else None


def milestones(client: httpx.Client, workspace_id: str) -> dict[str, datetime | None]:
    """When each demo milestone first happened, by the server's clock; None if not yet.
    `client` is signed in as the demo owner, with the demo's URL as its base URL."""
    ws = f"/api/workspaces/{workspace_id}"
    agents = {a["name"]: a for a in _items(client, f"{ws}/agents", {})}
    found: dict[str, datetime | None] = dict.fromkeys(MILESTONES)

    def agent_id(name: str) -> str | None:
        agent = agents.get(name)
        return str(agent["id"]) if agent else None

    for name in SUPPORT_AGENTS:
        if (aid := agent_id(name)) is not None:
            runs = _items(client, f"{ws}/runs", {"agent_id": aid, "status": "succeeded"})
            found[f"{name} first finished run"] = _earliest(_at(r["ended_at"]) for r in runs)
    for milestone, (kind, name) in INCIDENTS.items():
        if (aid := agent_id(name)) is not None:
            incidents = _items(client, f"{ws}/incidents", {"type": kind, "agent_id": aid})
            # severity "info" is a budget's 80% alert, which shares the type with the stop
            found[milestone] = _earliest(
                _at(i["opened_at"]) for i in incidents if i["severity"] != "info"
            )
    looper = agents.get("looper")
    if looper is not None and looper["status"] == "paused":
        found["looper paused"] = _at(looper["status_changed_at"])
    if (aid := agent_id("mailer-openai")) is not None:
        approvals = _items(client, f"{ws}/approvals", {"agent_id": aid})
        found["mailer-openai pending approval"] = _earliest(
            _at(a["requested_at"]) for a in approvals
        )
    return found


def read_login(path: Path) -> tuple[str, str]:
    """The email and password from the demo login file. Never printed."""
    text = path.read_text()
    email = re.search(r"^Email:\s*(\S+)", text, re.M)
    password = re.search(r"^Password:\s*(\S+)", text, re.M)
    if email is None or password is None:
        raise ValueError(f"{path} has no Email: or Password: line")
    return email.group(1), password.group(1)


def sign_in(client: httpx.Client, login: Path) -> str:
    """Sign in and return the demo workspace's ID."""
    email, password = read_login(login)
    reply = client.post("/api/auth/login", json={"email": email, "password": password})
    if reply.status_code != 200:
        raise RuntimeError(f"sign-in failed with HTTP {reply.status_code}")
    me = client.get("/api/auth/me")
    me.raise_for_status()
    return str(me.json()["workspaces"][0]["id"])


def _elapsed(at: datetime, start: datetime) -> str:
    seconds = round((at - start).total_seconds())
    sign = "-" if seconds < 0 else ""
    minutes, rest = divmod(abs(seconds), 60)
    return f"{sign}{minutes}:{rest:02d}"


def seeded_at(client: httpx.Client, workspace_id: str) -> datetime | None:
    """When the seed created the demo agents: the moment `./demo.sh up` (or reset) got them
    ready to run, so the start of the demo timeline on a fresh demo."""
    agents = _items(client, f"/api/workspaces/{workspace_id}/agents", {})
    return _earliest(_at(a["created_at"]) for a in agents)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8180")
    parser.add_argument("--login", type=Path, default=Path("deploy/demo/demo-login.txt"))
    parser.add_argument("--minutes", type=float, default=13.0)
    parser.add_argument(
        "--from-now",
        action="store_true",
        help="count from when this script starts, not from when the demo was seeded",
    )
    parser.add_argument(
        "--only",
        metavar="GROUPS",
        help=f"wait for only these comma-separated groups: {', '.join(GROUPS)}",
    )
    args = parser.parse_args(argv)
    try:
        wanted = select_milestones(args.only)
    except ValueError as exc:
        print(exc, flush=True)
        return 2
    deadline = time.monotonic() + args.minutes * 60
    with httpx.Client(base_url=args.url, timeout=10) as client:
        while True:  # the demo may still be starting: keep trying until --minutes is up
            try:
                workspace_id = sign_in(client, args.login)
                seeded = seeded_at(client, workspace_id)
                break
            except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
                if time.monotonic() >= deadline:
                    print(f"Can't sign in to the demo: {exc}. Try ./demo.sh status", flush=True)
                    return 2
                time.sleep(POLL)
        start = datetime.now(UTC) if args.from_now or seeded is None else seeded
        label = "this script started" if start is not seeded else "the demo was seeded"
        print(
            f"Watching {args.url}; elapsed (m:ss) counts from {start:%H:%M:%S} UTC, when {label}",
            flush=True,
        )
        shown: dict[str, datetime] = {}
        while True:
            try:
                found = milestones(client, workspace_id)
            except httpx.HTTPError as exc:
                print(f"  (API check failed: {exc}; trying again)", flush=True)
                found = {}
            for name in wanted:
                at = found.get(name)
                if at is not None and name not in shown:
                    shown[name] = at
                    print(f"{_elapsed(at, start):>6}  {name}  ({at:%H:%M:%S} UTC)", flush=True)
            if len(shown) == len(wanted):
                print("Every milestone showed.", flush=True)
                return 0
            if time.monotonic() >= deadline:
                missing = [name for name in wanted if name not in shown]
                print(f"Not seen after {args.minutes:g} min: {', '.join(missing)}", flush=True)
                return 1
            time.sleep(POLL)


if __name__ == "__main__":
    sys.exit(main())
