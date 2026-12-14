"""Measure lease latency on a throwaway Compose stack, for each API worker count.

    uv run python scripts/lease_bench.py --workers 1,2 --requests 2000 [--profile] [--keep] \
        [--out results.md]

Each worker count gets its own stack: deploy/compose.yaml copied into a temporary folder with
its own .env, as the Compose project `haltwatch-bench`, the image built from this checkout as
`ghcr.io/dhruvilbpatel/haltwatch:bench`, a bundled Postgres and the API on 127.0.0.1:8181.
Nothing is shared with your own `haltwatch` project, and the stack is removed afterwards
(`--keep` leaves it and prints how to remove it). The control rate limit is raised for the run,
so a 429 marks the row INVALID.

Three shapes run per worker count: serial (one agent, one at a time), one agent with 10 at
once (its lock serialises them), and 10 agents with one each. `--profile` turns on the SQL
timer (HALTWATCH_SQL_TIMING) and prints the statements behind lease requests.
"""

import argparse
import asyncio
import json
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
from collections import defaultdict
from pathlib import Path

import httpx
from lease_load import ShapeResult, run_shape

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_SOURCE = ROOT / "deploy" / "compose.yaml"
ENV_EXAMPLE = ROOT / "deploy" / ".env.example"
PROJECT = "haltwatch-bench"
NETWORK = f"{PROJECT}_default"
VERSION = "bench"
IMAGE = f"ghcr.io/dhruvilbpatel/haltwatch:{VERSION}"
PORT = 8181
URL = f"http://127.0.0.1:{PORT}"
API_CONTAINER = f"{PROJECT}-api-1"
SHAPES = [("serial", 1, 1), ("one agent x 10", 1, 10), ("10 agents x 1", 10, 10)]
EMAIL = "bench@example.com"


def docker(*args: str, env: dict[str, str] | None = None, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["docker", *args], env=env, input=stdin, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise SystemExit(f"docker {' '.join(args[:3])} failed:\n{done.stderr.strip()}")
    return done.stdout


def compose(compose_file: Path, *args: str) -> list[str]:
    return ["compose", "-f", str(compose_file), "-p", PROJECT, *args]


def check_nothing_left() -> None:
    containers = docker("ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}")
    networks = docker("network", "ls", "-q", "--filter", f"name=^{NETWORK}$")
    if containers.strip() or networks.strip():
        raise SystemExit(
            f"A {PROJECT} stack is still there. Remove it first:\n  {teardown_commands()}"
        )


def teardown_commands() -> str:
    return f"docker compose -p {PROJECT} down -v --remove-orphans"


def write_stack(folder: Path, workers: int, sql_timing: bool) -> Path:
    """deploy/compose.yaml and a .env from the example, as someone self-hosting would have."""
    compose_file = folder / "compose.yaml"
    shutil.copyfile(COMPOSE_SOURCE, compose_file)
    values = {
        "POSTGRES_PASSWORD": "haltwatch",
        "HALTWATCH_VERSION": VERSION,
        "HALTWATCH_PORT": str(PORT),
        "HALTWATCH_API_WORKERS": str(workers),
        "HALTWATCH_CONTROL_RATE": "100000",
        "HALTWATCH_SQL_TIMING": "true" if sql_timing else "false",
    }
    lines = [
        line
        for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if line.split("=", 1)[0].lstrip("# ") not in values
    ]
    lines += [f"{name}={value}" for name, value in values.items()]
    (folder / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return compose_file


def set_up_workspace(compose_file: Path) -> str:
    """Create the org, sign in, and return an API key with a large daily budget in place."""
    password = secrets.token_urlsafe(18)
    out = docker(
        *compose(compose_file, "exec", "-T", "api", "haltwatch", "create-org", "--name", "Bench"),
        "--owner-email",
        EMAIL,
        "--workspace",
        "Bench",
        "--password-stdin",
        stdin=password + "\n",
    )
    workspace_id = out.split("workspace:")[1].split("(")[1].split(")")[0]
    with httpx.Client(base_url=URL, timeout=10) as client:
        client.post(
            "/api/auth/login", json={"email": EMAIL, "password": password}
        ).raise_for_status()
        key = client.post(f"/api/workspaces/{workspace_id}/api-keys", json={"name": "bench"})
        key.raise_for_status()
        budget = client.post(
            f"/api/workspaces/{workspace_id}/budgets",
            json={"period": "day", "limit": "100000", "action_on_exceed": "pause"},
        )
        budget.raise_for_status()
        return str(key.json()["key"])


def _megabytes(usage: str) -> float:
    """`docker stats` memory such as '182.4MiB / 512MiB': the first value, in MiB."""
    value = usage.split("/")[0].strip()
    for unit, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1 / 1024), ("B", 1 / 1024**2)):
        if value.endswith(unit):
            return float(value[: -len(unit)]) * factor
    return 0.0


class PeakMemory:
    """Samples the API container's memory every 2 s while a shape runs."""

    def __init__(self) -> None:
        self.peak = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._sample, daemon=True)

    def _sample(self) -> None:
        while not self._stop.is_set():
            done = subprocess.run(
                ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", API_CONTAINER],
                capture_output=True,
                text=True,
                check=False,
            )
            if done.returncode == 0 and done.stdout.strip():
                self.peak = max(self.peak, _megabytes(done.stdout))
            self._stop.wait(2.0)

    def __enter__(self) -> "PeakMemory":
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


def profile(compose_file: Path) -> str:
    """Statements per lease request and where their time goes, from the sql_statement logs."""
    logs = docker(*compose(compose_file, "logs", "--no-color", "--no-log-prefix", "api"))
    per_request: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for line in logs.splitlines():
        try:
            event = json.loads(line[line.index("{") :])
        except ValueError:
            continue
        request_id = str(event.get("request_id", ""))
        if event.get("event") == "sql_statement" and request_id.startswith("lease-"):
            per_request[request_id].append((str(event["statement"]), float(event["ms"])))
    if not per_request:
        return "No sql_statement events for lease requests (is HALTWATCH_SQL_TIMING supported?)"
    counts = sorted(len(v) for v in per_request.values())
    times = sorted(sum(ms for _, ms in v) for v in per_request.values())
    totals: dict[str, list[float]] = defaultdict(list)
    for statements in per_request.values():
        for statement, ms in statements:
            totals[statement].append(ms)
    top = sorted(totals.items(), key=lambda item: -sum(item[1]))[:10]
    lines = [
        f"Lease requests profiled: {len(per_request)}",
        f"Statements per request (p50): {statistics.median(counts):g}",
        f"SQL time per request: p50 {statistics.median(times):.1f} ms, "
        f"p95 {times[max(0, round(len(times) * 0.95) - 1)]:.1f} ms",
        "",
        "| Total ms | Count | Statement |",
        "| ---: | ---: | --- |",
    ]
    for statement, values in top:
        text = statement.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {sum(values):.0f} | {len(values)} | `{text}` |")
    return "\n".join(lines)


def row(workers: int, shape: str, result: ShapeResult, peak: float) -> str:
    valid = result.rate_limited == 0 and result.errors == 0
    p50 = f"{result.p50_ms:.1f}" if result.p50_ms is not None else "-"
    p95 = f"{result.p95_ms:.1f}" if result.p95_ms is not None else "-"
    mark = "" if valid else " INVALID"
    return (
        f"| {workers} | {shape}{mark} | {result.granted} | {result.rate_limited} | "
        f"{result.errors} | {p50} | {p95} | {peak:.0f} |"
    )


def bench(workers: int, requests: int, with_profile: bool, keep: bool) -> tuple[list[str], str]:
    check_nothing_left()
    rows: list[str] = []
    notes = ""
    with tempfile.TemporaryDirectory() as tmp:
        compose_file = write_stack(Path(tmp), workers, with_profile)
        try:
            print(f"Starting the {workers}-worker stack…", file=sys.stderr)
            docker(*compose(compose_file, "up", "--wait"))
            key = set_up_workspace(compose_file)
            for shape, agents, concurrency in SHAPES:
                print(f"  {shape}…", file=sys.stderr)
                with PeakMemory() as memory:
                    result = asyncio.run(run_shape(URL, key, requests, concurrency, agents))
                rows.append(row(workers, shape, result, memory.peak))
            if with_profile:
                notes = f"### Profile, {workers} worker(s)\n\n{profile(compose_file)}\n"
        finally:
            if keep:
                print(f"Kept the stack. Remove it with:\n  {teardown_commands()}", file=sys.stderr)
            else:
                subprocess.run(
                    ["docker", *compose(compose_file, "down", "-v", "--remove-orphans")],
                    capture_output=True,
                    check=False,
                )
    return rows, notes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", default="1,2", help="comma-separated worker counts")
    parser.add_argument("--requests", type=int, default=2000)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--keep", action="store_true", help="leave the last stack running")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    counts = [int(n) for n in args.workers.split(",") if n.strip()]
    lines = [
        f"Lease latency, {args.requests} requests per shape (ms; memory is the API's peak MiB)",
        "",
        "| Workers | Shape | Granted | 429s | Errors | p50 | p95 | API memory |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    notes: list[str] = []
    print(f"Building {IMAGE} from this checkout…", file=sys.stderr)
    docker("build", "-t", IMAGE, "-f", str(ROOT / "apps" / "server" / "Dockerfile"), str(ROOT))
    for index, workers in enumerate(counts):
        keep = args.keep and index == len(counts) - 1
        rows, note = bench(workers, args.requests, args.profile, keep)
        lines.extend(rows)
        if note:
            notes.append(note)
    report = "\n".join([*lines, "", *notes]).rstrip() + "\n"
    print(report)
    if args.out is not None:
        args.out.write_text(report)


if __name__ == "__main__":
    main()
