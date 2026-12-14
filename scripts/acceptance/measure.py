"""The performance measurements of the acceptance run.

`tests/acceptance/test_nfr.py` calls most of these against the stack; `fresh_install.py` runs
the memory sampler for the whole run. Nothing here prints or records a key or a password:
keys go to the load scripts as arguments in this process, never on a command line.

- lease_shapes: scripts/lease_load.run_shape, the three lease shapes, 2,000 leases each;
  a row with any 429 or error is invalid (as scripts/lease_bench.py marks it).
- ingest_rate: scripts/ingest_load.run at 500 spans/s for 60 s, with the default limits.
- page_timings: the p95 over 10 loads of each dashboard page's API calls (made in parallel,
  as the browser makes them).
- MemoryPeaks: `docker stats --no-stream` every 5 s, the peak per Compose service.
- backup_restore: pg_dump -Fc in the stack's postgres, pg_restore into a second postgres:18
  container on the project's network, and count(*) of every public table on both sides.
- log_check: the API's logs: every line JSON, and every request line with a request_id.
- sdk_overhead and local_gate_p95: in-process on the host, with packages/sdk/tests'
  FakeServer as the transport (run in a fresh interpreter, so RSS is the SDK's own).
"""

import asyncio
import contextlib
import importlib.util
import io
import json
import math
import re
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
SDK_TESTS = REPO / "packages" / "sdk" / "tests"
sys.path.insert(0, str(REPO / "tests" / "acceptance"))

from stack import Stack, check_project  # noqa: E402  (tests/acceptance isn't a package)

LEASE_REQUESTS = 2000
# (name, agents, concurrency), as scripts/lease_bench.py runs them.
LEASE_SHAPES = [("serial", 1, 1), ("one agent x 10", 1, 10), ("10 agents x 1", 10, 10)]
# Earlier numbers on a clean 2-worker stack: p95 in ms.
LEASE_M6A_P95_MS = {"serial": 20.8, "one agent x 10": 86.0, "10 agents x 1": 74.0}
PAGE_LOADS = 10
SAMPLE_EVERY_S = 5.0
RESTORE_IMAGE = "postgres:18"


def p95(values: list[float]) -> float:
    """The nearest-rank 95th percentile (the same as scripts/lease_load.py)."""
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


def _script(name: str) -> ModuleType:
    """scripts/<name>.py (scripts/ isn't a package)."""
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"can't load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- lease latency ------------------------------------------------------------------------


@dataclass(frozen=True)
class Shape:
    name: str
    agents: int
    concurrency: int
    requests: int
    granted: int
    denied: int
    rate_limited: int
    errors: int
    release_failures: int
    p50_ms: float | None
    p95_ms: float | None

    @property
    def valid(self) -> bool:
        """lease_bench's rule: a 429 or an error means the row measures something else."""
        return self.rate_limited == 0 and self.errors == 0 and self.p95_ms is not None

    def line(self) -> str:
        p50 = f"{self.p50_ms:.1f}" if self.p50_ms is not None else "-"
        p95_ = f"{self.p95_ms:.1f}" if self.p95_ms is not None else "-"
        m6a = LEASE_M6A_P95_MS.get(self.name)
        return (
            f"{self.name}{'' if self.valid else ' INVALID'}: p50 {p50} ms, p95 {p95_} ms"
            f"{f' (clean stack {m6a:g} ms)' if m6a else ''}; {self.granted}/{self.requests}"
            f" granted, {self.denied} denied, {self.rate_limited} 429s, {self.errors} errors, "
            f"{self.release_failures} release failures"
        )


def lease_shapes(url: str, key: str, requests: int = LEASE_REQUESTS) -> list[Shape]:
    """The three lease shapes through scripts/lease_load.run_shape. The key's workspace
    should have a daily budget, so leases take the reservation path."""
    run_shape = _script("lease_load").run_shape
    shapes: list[Shape] = []
    for name, agents, concurrency in LEASE_SHAPES:
        result = asyncio.run(run_shape(url, key, requests, concurrency, agents))
        shapes.append(
            Shape(
                name, agents, concurrency, requests, result.granted, result.denied,
                result.rate_limited, result.errors, result.release_failures,
                result.p50_ms, result.p95_ms,
            )
        )  # fmt: skip
    return shapes


# --- ingest throughput --------------------------------------------------------------------


def ingest_rate(
    url: str, key: str, rate: float = 500, seconds: float = 60, batch: int = 100
) -> dict[str, Any]:
    """scripts/ingest_load.py's run, at `rate` spans/s for `seconds`; its JSON report, plus
    `exit` (0 when every span sent was acknowledged) and `error` (a failure, if any)."""
    run = _script("ingest_load").run
    out = io.StringIO()
    error = ""
    code: int | None = None
    try:
        with contextlib.redirect_stdout(out):
            code = asyncio.run(run(url, key, rate, seconds, batch))
    except SystemExit as exc:  # ingest_load stops on an unexpected HTTP status
        error = str(exc)
    except httpx.HTTPError as exc:
        error = f"{type(exc).__name__}: {exc}"
    text = out.getvalue()
    report: dict[str, Any] = {}
    if "{" in text:
        with contextlib.suppress(ValueError):
            report = json.loads(text[text.index("{") :])
    report.update(exit=code, error=error, target_rate=rate, target_seconds=seconds)
    return report


# --- dashboard page timings ---------------------------------------------------------------


class OwnerLike(Protocol):
    @property
    def client(self) -> httpx.Client: ...
    @property
    def workspace_id(self) -> str: ...


@dataclass(frozen=True)
class PageTiming:
    page: str
    calls: int
    p95_ms: float
    median_ms: float
    slowest_call: str


def _first(client: httpx.Client, path: str, **params: Any) -> dict[str, Any]:
    reply = client.get(path, params={"limit": 1, **params})
    reply.raise_for_status()
    found: list[dict[str, Any]] = reply.json()["items"]
    if not found:
        raise LookupError(f"nothing at {path} {params}")
    return found[0]


def page_calls(owner: OwnerLike, agent_name: str = "looper") -> dict[str, list[str]]:
    """Each dashboard page's API calls on load (apps/dashboard/src/pages and the queries they
    use), with the shell's own calls (the user, the workspace and the sidebar counts)."""
    client, ws = owner.client, f"/api/workspaces/{owner.workspace_id}"
    workspace = client.get(ws)
    workspace.raise_for_status()
    today = datetime.now(ZoneInfo(workspace.json()["time_zone"])).date()

    def days(n: int) -> str:
        return f"from={today - timedelta(days=n - 1)}&to={today}&group_by=agent"

    agents = client.get(f"{ws}/agents", params={"limit": 200})
    agents.raise_for_status()
    agent = next(a for a in agents.json()["items"] if a["name"] == agent_name)
    run = _first(client, f"{ws}/runs", agent_id=agent["id"])
    incident = _first(client, f"{ws}/incidents", agent_id=agent["id"])
    shell = ["/api/auth/me", ws, f"{ws}/incidents/summary", f"{ws}/approvals/summary"]
    listed = f"{ws}/agents?limit=200"
    a = f"{ws}/agents/{agent['id']}"
    return {
        "agents": [*shell, listed],
        "agent": [
            *shell,
            listed,
            a,
            f"{ws}/costs?{days(30)}",
            f"{ws}/budgets",
            f"{a}/tool-rules",
            f"{a}/tool-names",
            f"{a}/commands?limit=20",
            f"{ws}/runs?agent_id={agent['id']}&limit=50",
        ],  # fmt: skip
        "runs": [*shell, listed, f"{ws}/runs?limit=50"],
        "run": [
            *shell,
            listed,
            f"{ws}/runs/{run['id']}",
            f"{ws}/approvals?status=pending&run_id={run['id']}&limit=50",
        ],  # fmt: skip
        "costs": [*shell, listed, f"{ws}/costs?{days(30)}"],
        "incidents": [*shell, listed, f"{ws}/incidents?status=open,acknowledged&limit=50"],
        "incident": [*shell, listed, f"{ws}/incidents/{incident['id']}"],
    }


def page_timings(
    owner: OwnerLike, loads: int = PAGE_LOADS, agent_name: str = "looper"
) -> dict[str, PageTiming]:
    """Per page: its calls made in parallel, `loads` times; the p95 of the load's wall time
    (with 10 loads, nearest-rank p95 is the slowest load)."""
    pages = page_calls(owner, agent_name)
    client = owner.client
    timings: dict[str, PageTiming] = {}

    def timed(path: str) -> tuple[str, float]:
        started = time.perf_counter()
        reply = client.get(path)
        elapsed = (time.perf_counter() - started) * 1000
        if reply.status_code != 200:
            raise RuntimeError(f"GET {path.split('?')[0]}: HTTP {reply.status_code}")
        return path, elapsed

    with ThreadPoolExecutor(max_workers=8) as pool:
        for page, calls in pages.items():
            walls: list[float] = []
            slowest: dict[str, float] = {}
            for _ in range(loads):
                started = time.perf_counter()
                for path, ms in pool.map(timed, calls):
                    slowest[path] = max(slowest.get(path, 0.0), ms)
                walls.append((time.perf_counter() - started) * 1000)
            worst = max(slowest, key=lambda p: slowest[p])
            name = re.sub(r"/api/workspaces/[^/?]+", "", worst).split("?")[0] or "/"
            timings[page] = PageTiming(
                page, len(calls), p95(walls), statistics.median(walls),
                f"{name} {slowest[worst]:.0f} ms",
            )  # fmt: skip
    return timings


# --- memory -------------------------------------------------------------------------------


def _mib(usage: str) -> float:
    """`docker stats` memory such as '182.4MiB / 512MiB': the first value, in MiB."""
    value = usage.split("/")[0].strip()
    for unit, factor in (("GiB", 1024.0), ("MiB", 1.0), ("KiB", 1 / 1024), ("kB", 1 / 1024),
                         ("MB", 1.0), ("GB", 1024.0), ("B", 1 / 1024**2)):  # fmt: skip
        if value.endswith(unit):
            with contextlib.suppress(ValueError):
                return float(value[: -len(unit)]) * factor
    return 0.0


@dataclass
class ServiceMemory:
    peak_mib: float = 0.0
    limit_mib: float = 0.0
    containers: set[str] = field(default_factory=set)


class MemoryPeaks:
    """Samples every container of the project with `docker stats --no-stream` every 5 s, in
    a thread, from start() to stop(); the peak and the memory limit per Compose service."""

    def __init__(self, project: str, every: float = SAMPLE_EVERY_S) -> None:
        check_project(project)
        self.project, self.every = project, every
        self.services: dict[str, ServiceMemory] = {}
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="memory-peaks")

    def start(self) -> "MemoryPeaks":
        self._thread.start()
        return self

    def stop(self) -> dict[str, ServiceMemory]:
        self._stop.set()
        if self._thread.ident is not None:  # started
            self._thread.join(timeout=60)
        return self.services

    def _containers(self) -> dict[str, str]:
        done = subprocess.run(
            ["docker", "ps", "--filter", f"label=com.docker.compose.project={self.project}",
             "--format", '{{.Names}}\t{{.Label "com.docker.compose.service"}}'],
            capture_output=True, text=True, timeout=30, check=False,
        )  # fmt: skip
        found: dict[str, str] = {}
        for line in done.stdout.splitlines():
            name, _, service = line.partition("\t")
            if name:
                found[name] = service or name
        return found

    def sample(self) -> None:
        containers = self._containers()
        if not containers:
            return
        done = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}",
             *containers],
            capture_output=True, text=True, timeout=60, check=False,
        )  # fmt: skip
        for line in done.stdout.splitlines():
            name, _, usage = line.partition("\t")
            if name not in containers:
                continue
            service = self.services.setdefault(containers[name], ServiceMemory())
            used = _mib(usage)
            service.peak_mib = max(service.peak_mib, used)
            if "/" in usage:
                service.limit_mib = max(service.limit_mib, _mib(usage.split("/", 1)[1]))
            service.containers.add(name)
        self.samples += 1

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            with contextlib.suppress(subprocess.SubprocessError, OSError):
                self.sample()
            self._stop.wait(max(0.0, self.every - (time.monotonic() - started)))


def oom_and_restarts(project: str) -> dict[str, tuple[bool, int]]:
    """Each running container of the project: (OOMKilled, RestartCount)."""
    check_project(project)
    names = subprocess.run(
        ["docker", "ps", "-a", "-q", "--filter", f"label=com.docker.compose.project={project}"],
        capture_output=True, text=True, timeout=30, check=False,
    ).stdout.split()  # fmt: skip
    if not names:
        return {}
    done = subprocess.run(
        ["docker", "inspect", "-f",
         '{{.Name}}\t{{.State.OOMKilled}}\t{{.RestartCount}}', *names],
        capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    out: dict[str, tuple[bool, int]] = {}
    for line in done.stdout.splitlines():
        name, oom, restarts = line.split("\t")
        out[name.lstrip("/")] = (oom == "true", int(restarts))
    return out


# --- backup and restore -------------------------------------------------------------------

COUNTS_SQL = (
    "SELECT table_name, (xpath('/row/c/text()', query_to_xml(format("
    "'SELECT count(*) AS c FROM public.%I', table_name), false, true, '')))[1]::text "
    "FROM information_schema.tables WHERE table_schema = 'public' "
    "AND table_type = 'BASE TABLE' ORDER BY 1;"
)
TABLES_SQL = (
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
    "AND table_type = 'BASE TABLE';"
)
END = "--end-of-counts--"


def _parse_counts(lines: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in lines:
        table, sep, count = line.strip().partition("|")
        if sep:
            counts[table] = int(count)
    return counts


@dataclass(frozen=True)
class BackupResult:
    counts: dict[str, tuple[int, int]]  # table: (in the stack at the dump, after the restore)
    dump_bytes: int
    dump_s: float
    restore_s: float
    snapshot: str
    expected_tables: int  # public BASE TABLEs in information_schema, in the dump's snapshot

    @property
    def mismatched(self) -> list[str]:
        return [t for t, (a, b) in self.counts.items() if a != b]

    @property
    def problems(self) -> list[str]:
        """Why the check fails; empty when every public table was compared and is equal.
        Comparing nothing (both parses empty) is a failure, not a pass."""
        if not self.counts:
            return ["no tables were compared"]
        found: list[str] = []
        if len(self.counts) != self.expected_tables:
            found.append(
                f"{len(self.counts)} tables compared, but public has {self.expected_tables}"
            )
        if self.mismatched:
            pairs = ", ".join(
                f"{t} {self.counts[t][0]}/{self.counts[t][1]}" for t in self.mismatched
            )
            found.append(f"counts differ (dump, restore): {pairs}")
        return found


def backup_restore(stack: Stack, work: Path) -> BackupResult:
    """pg_dump -Fc of the stack's database, pg_restore into a second postgres:18 container on
    the project's network, then count(*) for every public table on both sides. The stack keeps
    running, so the source counts and the dump share one exported snapshot: the counts are
    exactly what the dump holds. The second container is always removed (with its volume)."""
    check_project(stack.project)
    restore = f"{stack.project}-restore"
    dump = work / "haltwatch.dump"
    env, cwd = stack.compose_env(), stack.clone_dir
    session = subprocess.Popen(
        stack.compose("exec", "-T", "postgres", "psql", "-U", "haltwatch", "-d", "haltwatch",
                      "-q", "-tA", "-F", "|", "-v", "ON_ERROR_STOP=1"),
        cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    assert session.stdin is not None and session.stdout is not None
    try:
        session.stdin.write(
            "BEGIN ISOLATION LEVEL REPEATABLE READ;\nSELECT pg_export_snapshot();\n"
        )
        session.stdin.flush()
        snapshot = session.stdout.readline().strip()
        if not re.fullmatch(r"[0-9A-F-]+", snapshot):
            raise RuntimeError(f"no exported snapshot from psql: {snapshot!r}")
        session.stdin.write(f"{COUNTS_SQL}\nSELECT '{END}';\n")
        session.stdin.flush()
        lines: list[str] = []
        while (line := session.stdout.readline()) and line.strip() != END:
            lines.append(line)
        source = _parse_counts(lines)
        session.stdin.write(f"{TABLES_SQL}\n")
        session.stdin.flush()
        expected = session.stdout.readline().strip()
        if not expected.isdigit():
            raise RuntimeError(f"no table count from psql: {expected!r}")
        started = time.monotonic()
        with dump.open("wb") as out:
            dumped = subprocess.run(
                stack.compose("exec", "-T", "postgres", "pg_dump", "-U", "haltwatch",
                              "-d", "haltwatch", "-Fc", f"--snapshot={snapshot}"),
                cwd=cwd, env=env, stdout=out, stderr=subprocess.PIPE, timeout=600, check=False,
            )  # fmt: skip
        dump_s = time.monotonic() - started
        if dumped.returncode != 0:
            raise RuntimeError(f"pg_dump failed: {dumped.stderr.decode()[-400:]}")
        session.stdin.write("COMMIT;\n")
        session.stdin.close()
        session.wait(timeout=30)
    finally:
        if session.poll() is None:
            session.kill()
    try:
        subprocess.run(
            ["docker", "run", "-d", "--name", restore, "--network", f"{stack.project}_default",
             "--label", f"com.docker.compose.project={stack.project}", "--memory", "1g",
             "-e", "POSTGRES_USER=haltwatch", "-e", "POSTGRES_PASSWORD=haltwatch-restore",
             "-e", "POSTGRES_DB=haltwatch", RESTORE_IMAGE],
            capture_output=True, text=True, timeout=300, check=True,
        )  # fmt: skip
        deadline = time.monotonic() + 120
        # The entrypoint's first server listens on the socket only; TCP means the real one.
        while subprocess.run(
            ["docker", "exec", restore, "pg_isready", "-h", "127.0.0.1", "-U", "haltwatch",
             "-d", "haltwatch"], capture_output=True, timeout=30, check=False,
        ).returncode != 0:  # fmt: skip
            if time.monotonic() > deadline:
                raise TimeoutError("the restore container's postgres never became ready")
            time.sleep(1)
        started = time.monotonic()
        with dump.open("rb") as handle:
            restored = subprocess.run(
                ["docker", "exec", "-i", restore, "pg_restore", "-U", "haltwatch", "-d",
                 "haltwatch", "--no-owner", "--exit-on-error"],
                stdin=handle, capture_output=True, timeout=900, check=False,
            )  # fmt: skip
        restore_s = time.monotonic() - started
        if restored.returncode != 0:
            raise RuntimeError(f"pg_restore failed: {restored.stderr.decode()[-400:]}")
        counted = subprocess.run(
            ["docker", "exec", restore, "psql", "-U", "haltwatch", "-d", "haltwatch", "-q", "-tA",
             "-F", "|", "-v", "ON_ERROR_STOP=1", "-c", COUNTS_SQL],
            capture_output=True, text=True, timeout=300, check=True,
        )  # fmt: skip
        target = _parse_counts(counted.stdout.splitlines())
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", restore], capture_output=True, check=False)
    tables = sorted(set(source) | set(target))
    counts = {t: (source.get(t, -1), target.get(t, -1)) for t in tables}
    return BackupResult(counts, dump.stat().st_size, dump_s, restore_s, snapshot, int(expected))


# --- logs ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class LogCheck:
    lines: int
    json_lines: int
    request_lines: int
    request_lines_with_id: int
    not_json: list[str]  # the first few, cut short

    def problems(self, service: str, requests: bool = True) -> list[str]:
        """Why the target "JSON logs with a request ID on every line" fails for this service;
        `requests`: the service serves requests (the API), so it must have request lines."""
        if self.lines == 0:
            return [f"{service}: no log lines"]
        found: list[str] = []
        if self.json_lines != self.lines:
            found.append(
                f"{service}: {self.lines - self.json_lines} of {self.lines} lines aren't JSON"
            )
        if requests and self.request_lines == 0:
            found.append(f"{service}: no request lines")
        elif self.request_lines_with_id != self.request_lines:
            missing = self.request_lines - self.request_lines_with_id
            found.append(
                f"{service}: {missing} of {self.request_lines} request lines have no request_id"
            )
        return found


def log_check(stack: Stack, service: str = "api") -> LogCheck:
    """The service's logs for the whole run: how many lines are JSON, and how many request
    lines ("request" events) carry a request_id."""
    done = stack.run_compose("logs", "--no-color", "--no-log-prefix", service, timeout=300)
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    json_lines = requests = with_id = 0
    not_json: list[str] = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            if len(not_json) < 5:
                not_json.append(line[:120])
            continue
        if not isinstance(event, dict):
            not_json.append(line[:120])
            continue
        json_lines += 1
        if event.get("event") == "request":
            requests += 1
            with_id += bool(event.get("request_id"))
    return LogCheck(len(lines), json_lines, requests, with_id, not_json)


# --- the SDK, in-process on the host ------------------------------------------------------

# Run in a fresh interpreter, so the RSS before `import haltwatch` is the interpreter's alone.
# argv: "memory" | "loop ok" | "loop blocked" | "gate"
SDK_PROBE = r"""
import json, os, sys, threading, time

def rss_mib():
    with open("/proc/self/statm") as handle:
        return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20

before = rss_mib()
import haltwatch
after_import = rss_mib()
sys.path.insert(0, sys.argv[1])
from sdk_fakes import FakeServer

class NeverAnswers(FakeServer):
    "Control works; /v1/traces (the background sending) is accepted and never answered."
    def __init__(self):
        super().__init__()
        self.release = threading.Event()
    def post(self, path, body, content_type="application/json"):
        if path == "/v1/traces":
            self.release.wait()
        return super().post(path, body, content_type)

class Usage:
    prompt_tokens, completion_tokens = 120, 30

class Answer:
    model, usage = "gpt-4o-mini", Usage()

@haltwatch.tool
def lookup(n: int) -> int:
    return n

mode = sys.argv[2]
if mode == "gate":
    from haltwatch.control import Controller
    from haltwatch.gate import Gate
    server = FakeServer()
    control = Controller(server, lambda: "agent-1", poll_interval=5.0)
    control.start()
    assert control.wait_first_contact(2.0)
    gate = Gate(control)
    trace = "a" * 32
    gate.check("model", trace, "gpt-4o-mini")  # takes the lease
    leases = server.leases
    times = []
    for _ in range(10000):
        started = time.perf_counter()
        gate.check("model", trace, "gpt-4o-mini")
        times.append((time.perf_counter() - started) * 1000)
    control.stop()
    times.sort()
    print(json.dumps({"checks": len(times), "p50_ms": times[len(times) // 2],
                      "p95_ms": times[int(len(times) * 0.95) - 1], "max_ms": times[-1],
                      "lease_requests_during": server.leases - leases}))
    sys.stdout.flush()
    os._exit(0)

server = NeverAnswers() if (len(sys.argv) > 3 and sys.argv[3] == "blocked") else FakeServer()
haltwatch.init("sdk-probe", api_key="probe-key-not-a-real-key", transport=server)
after_init = rss_mib()
if mode == "memory":
    with haltwatch.run():
        for n in range(999):  # with the run's own span: 1,000 spans
            lookup(n)
    haltwatch.flush(10)
    print(json.dumps({"before": before, "after_import": after_import, "after_init": after_init,
                      "after_spans": rss_mib(), "spans_sent": len(server.spans())}))
else:
    started = time.perf_counter()
    for n in range(1000):
        with haltwatch.run():
            with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
                call.record(Answer())
            lookup(n)
            time.sleep(0.001)  # the agent's own work
    loop_s = time.perf_counter() - started
    print(json.dumps({"loop_s": loop_s, "dropped": haltwatch.stats().get("dropped_spans", 0),
                      "stats": haltwatch.stats()}))
sys.stdout.flush()
os._exit(0)  # no exit hooks: the blocked transport never answers a final flush
"""


def _probe(*args: str) -> dict[str, Any]:
    done = subprocess.run(
        [sys.executable, "-c", SDK_PROBE, str(SDK_TESTS), *args],
        cwd=REPO, capture_output=True, text=True, timeout=300, check=False,
    )  # fmt: skip
    if done.returncode != 0:
        raise RuntimeError(f"the SDK probe {args} failed: {done.stderr.strip()[-600:]}")
    result: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    return result


def sdk_overhead(repeats: int = 3) -> dict[str, Any]:
    """Resident memory before and after `import haltwatch`, init and 1,000 spans; and the
    agent loop (1,000 runs of a model call, a tool call and 1 ms of work) with a transport
    that answers against one whose /v1/traces never answers: the median of `repeats` each."""
    memory = _probe("memory")
    ok: list[float] = []
    blocked: list[float] = []
    blocked_stats: dict[str, Any] = {}
    for _ in range(repeats):
        ok.append(float(_probe("loop", "ok")["loop_s"]))
        run = _probe("loop", "blocked")
        blocked.append(float(run["loop_s"]))
        blocked_stats = run["stats"]
    ok_s, blocked_s = statistics.median(ok), statistics.median(blocked)
    return {
        **memory,
        "overhead_mib": memory["after_spans"] - memory["before"],
        "loop_ok_s": ok_s,
        "loop_blocked_s": blocked_s,
        "slowdown_pct": (blocked_s - ok_s) / ok_s * 100,
        "blocked_stats": blocked_stats,
        "repeats": repeats,
    }


def local_gate_p95() -> dict[str, Any]:
    """10,000 gate checks for a model call with the run's lease already held, against the
    fake transport: p50, p95 and max in ms, and the lease requests made meanwhile (0: every
    check was answered from the local allowance)."""
    return _probe("gate")
