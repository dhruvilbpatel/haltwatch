"""The performance targets: one test per row, each recording a `measured` row with
its number (or pass/fail where the row is a yes/no check). A target that is missed is
recorded as measured, not failed; only a malfunction fails a row.

This file runs after the F checks (fresh_install.py passes it last), because it adds load and
synthetic history to the stack. The memory peaks (sampled for the whole run) and "one command
stops everything" are recorded by fresh_install.py itself, around the stack's life.

Row IDs: T1 server permission check … T15 accessibility; T16 is the
real-Telegram manual step.
"""

import json
import re
import secrets
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml  # type: ignore[import-untyped]

from conftest import CheckStart, Owner, Psql, Rows, RunPlaywright
from report import Row, Secrets, read_rows
from stack import Stack

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "acceptance"))

import measure  # noqa: E402
import seed_history  # noqa: E402

pytestmark = pytest.mark.acceptance
MANUAL = "manual: see guide Part 23"
TIMING_SPEC = "e2e-demo/timing.spec.ts"


@dataclass(frozen=True)
class Bench:
    """A workspace of its own for the load measurements, so the demo's agents and budgets
    are untouched: a key, and a large daily budget so leases take the reservation path."""

    workspace_id: str
    key: str


@pytest.fixture(scope="module")
def bench(owner: Owner, known_secrets: Secrets) -> Bench:
    client = owner.client
    made = client.post("/api/workspaces", json={"name": f"Load bench {secrets.token_hex(3)}"})
    assert made.status_code == 201, f"workspace: HTTP {made.status_code}"
    ws = made.json()["id"]
    key = client.post(f"/api/workspaces/{ws}/api-keys", json={"name": "load"})
    assert key.status_code == 201, f"key: HTTP {key.status_code}"
    value = str(key.json()["key"])
    known_secrets.add(value)
    budget = client.post(
        f"/api/workspaces/{ws}/budgets",
        json={"period": "day", "limit": "100000", "action_on_exceed": "pause"},
    )
    assert budget.status_code == 201, f"budget: HTTP {budget.status_code}"
    return Bench(ws, value)


@pytest.fixture(scope="module")
def earlier_rows(rows_file: Path) -> Callable[[str], list[Row]]:
    """The rows the F checks recorded in this run, by criterion ID."""

    def rows_for(criterion: str) -> list[Row]:
        return [row for row in read_rows(rows_file) if row.id == criterion]

    return rows_for


# --- T1 and T2: the permission check -------------------------------------------------------


def test_t01_server_permission_check_p95(stack: Stack, bench: Bench, check: CheckStart) -> None:
    how = (
        "Permission check, server, p95 < 20 ms: scripts/lease_load.run_shape, the three lease "
        f"shapes ({measure.LEASE_REQUESTS} leases each, released at once) against this stack "
        "while the demo runs, HALTWATCH_CONTROL_RATE=100000 from the acceptance overlay, a "
        "workspace of its own with a daily budget; a shape with a 429 or an error is INVALID"
    )
    with check("T1", how) as c:
        c.result = "measured"
        shapes = measure.lease_shapes(stack.url, bench.key)
        met = [s.name for s in shapes if s.valid and s.p95_ms is not None and s.p95_ms < 20]
        c.evidence = "; ".join(s.line() for s in shapes) + (
            f". Target p95 < 20 ms met by: {', '.join(met) or 'none'}"
        )


def test_t02_local_allowance_permission_check(check: CheckStart) -> None:
    how = (
        "Permission check from the local allowance < 1 ms: 10,000 gate checks for a model call "
        "with the run's lease held, packages/sdk/tests FakeServer as the transport, in a fresh "
        "interpreter on the host; p95"
    )
    with check("T2", how) as c:
        c.result = "measured"
        gate = measure.local_gate_p95()
        c.evidence = (
            f"p95 {gate['p95_ms'] * 1000:.1f} µs ({gate['p95_ms']:.4f} ms), p50 "
            f"{gate['p50_ms'] * 1000:.1f} µs, max {gate['max_ms']:.3f} ms over {gate['checks']} "
            f"checks; {gate['lease_requests_during']} lease requests meanwhile (all local). "
            f"Target < 1 ms: {'met' if gate['p95_ms'] < 1 else 'not met'}"
        )
        assert gate["lease_requests_during"] == 0, "the held lease wasn't used"


# --- T3, T5, T6: from the F checks ---------------------------------------------------------


def _from_rows(rows: list[Row], pattern: str) -> list[float]:
    return [float(m) for row in rows for m in re.findall(pattern, row.evidence)]


def test_t03_span_visible(earlier_rows: Callable[[str], list[Row]], check: CheckStart) -> None:
    how = (
        "Span visible < 5 s: from F2 (the run, model and tool spans readable through the "
        "dashboard API after the script ends, 250 ms polls)"
    )
    with check("T3", how) as c:
        c.result = "measured"
        found = _from_rows(earlier_rows("F2"), r"visible after ([\d.]+) s")
        c.evidence = (
            f"{found[0]:.2f} s (target < 5 s: {'met' if found[0] < 5 else 'not met'})"
            if found
            else "F2 didn't run in this run"
        )


def test_t05_dead_agent_detection(
    earlier_rows: Callable[[str], list[Row]], check: CheckStart
) -> None:
    how = (
        "Dead-agent detection within 2× the heartbeat interval + 15 s: from F8, against both "
        "readings of the target"
    )
    with check("T5", how) as c:
        c.result = "measured"
        measured = [r for r in earlier_rows("F8") if r.result == "measured"]
        c.evidence = measured[0].evidence if measured else "F8 didn't run in this run"


def test_t06_pause_and_kill(earlier_rows: Callable[[str], list[Row]], check: CheckStart) -> None:
    with check("T6", "Pause or kill takes effect within 10 s: from F10 (command or tap to the "
                     "agent's refused call)") as c:  # fmt: skip
        c.result = "measured"
        rows = [r for r in earlier_rows("F10") if "≤ 10 s" in r.how]
        times = _from_rows(rows, r"([\d.]+) s (?:from the confirm )?to 'stopped")
        c.evidence = (
            f"{len(times)} cases: {', '.join(f'{t:.2f} s' for t in times)}; slowest "
            f"{max(times):.2f} s (target ≤ 10 s: {'met' if max(times) <= 10 else 'not met'})"
            if times
            else "F10 didn't run in this run"
        )


# --- T4: ingest ----------------------------------------------------------------------------


def test_t04_ingest_rate(stack: Stack, bench: Bench, psql: Psql, check: CheckStart) -> None:
    how = (
        "Ingest ≥ 500 spans/s sustained: scripts/ingest_load.py at 500 spans/s for 60 s "
        "(batches of 100) with one key and the default limits (HALTWATCH_INGEST_RATE 500/s per "
        "key per process), while the demo runs; its rate, 429/503 retries and errors, and the "
        "spans stored"
    )
    with check("T4", how) as c:
        c.result = "measured"
        result = measure.ingest_rate(stack.url, bench.key)
        service = str(result.get("service", ""))
        stored = (
            psql(
                "SELECT count(*) FROM spans s JOIN agents a ON a.id = s.agent_id "
                f"WHERE a.name = '{service}'"
            )
            if re.fullmatch(r"load-[0-9a-f]{6}", service)
            else "?"
        )
        rate = float(result.get("acknowledged_per_second", 0))
        c.evidence = (
            f"{result.get('spans_acknowledged')}/{result.get('spans_sent')} spans acknowledged "
            f"in {result.get('seconds')} s = {rate:g} spans/s; {result.get('retries')} 429/503 "
            f"retries, {result.get('spans_rejected')} rejected, errors: "
            f"{result.get('error') or 'none'}; p95 request {result.get('p95_ms')} ms; "
            f"{stored} stored for agent {service}. Target ≥ 500 spans/s: "
            f"{'met' if rate >= 500 else 'not met'}"
        )
        assert not result.get("error"), result.get("error")


# --- T8: the SDK ---------------------------------------------------------------------------


def test_t08_sdk_overhead(check: CheckStart) -> None:
    how = (
        "SDK overhead < 30 MB, background sending never blocks: RSS before and after "
        "`import haltwatch` + init + 1,000 spans (FakeServer transport, fresh interpreter); "
        "then 1,000 runs (a model call, a tool call and 1 ms of work each) with a transport "
        "whose /v1/traces is accepted and never answered, against one that answers (median of "
        "3 each); target: no more than 5% slower"
    )
    with check("T8", how) as c:
        c.result = "measured"
        sdk = measure.sdk_overhead()
        c.evidence = (
            f"RSS {sdk['before']:.1f} MiB before, {sdk['after_import']:.1f} after import, "
            f"{sdk['after_init']:.1f} after init, {sdk['after_spans']:.1f} after "
            f"{sdk['spans_sent']} spans sent: +{sdk['overhead_mib']:.1f} MiB (target < 30 MB: "
            f"{'met' if sdk['overhead_mib'] < 30 else 'not met'}). Loop {sdk['loop_ok_s']:.3f} s "
            f"answered vs {sdk['loop_blocked_s']:.3f} s never answered: "
            f"{sdk['slowdown_pct']:+.1f}% (target ≤ +5%: "
            f"{'met' if sdk['slowdown_pct'] <= 5 else 'not met'}); with the blocked transport "
            f"{sdk['blocked_stats']}"
        )


# --- T7: the dashboard pages with 30 days of history ---------------------------------------


def verdict(slow: list[str]) -> str:
    return "met by every page" if not slow else "not met by " + ", ".join(slow)


def test_t07_dashboard_pages(
    stack: Stack,
    owner: Owner,
    check: CheckStart,
    rows: Rows,
    run_playwright: RunPlaywright,
) -> None:
    with rows.row("T7", "History seed: scripts/acceptance/seed_history.py, 50 agents × 30 days "
                        "× 20 runs/day × 5 spans/run, set-based SQL into agents, runs and the "
                        "daily spans partitions") as c:  # fmt: skip
        c.result = "measured"
        counts = seed_history.seed(stack.project)
        c.evidence = ", ".join(f"{k}: {v}" for k, v in counts.items())
        assert counts.get("spans", 0) >= 150_000, counts

    how = (
        "Dashboard pages load in < 1 s with 30 days of data for 50 agents: each page's API "
        f"calls (made in parallel, as the browser does), {measure.PAGE_LOADS} loads each; p95 "
        "(nearest rank: the slowest of 10), and the slowest single call"
    )
    with rows.row("T7", how) as c:
        c.result = "measured"
        timings = measure.page_timings(owner)
        slow = [t.page for t in timings.values() if t.p95_ms >= 1000]
        c.evidence = (
            "; ".join(
                f"{t.page} ({t.calls} calls) p95 {t.p95_ms:.0f} ms, median {t.median_ms:.0f} ms, "
                f"slowest call {t.slowest_call}"
                for t in timings.values()
            )
            + f". Target < 1 s: {verdict(slow)}"
        )

    how = (
        f"One Playwright navigation per dashboard page ({TIMING_SPEC}): a full page load "
        "until its content shows, after the history seed"
    )
    with rows.row("T7", how) as c:
        c.result = "measured"
        played = run_playwright(TIMING_SPEC)
        assert played.tests, f"the timing spec didn't run (exit {played.code}): {played.output}"
        test = played.tests[0]
        assert test.status == "passed", test.error or test.status
        pages = [json.loads(a["description"]) for a in test.annotations if a["type"] == "timing"]
        slow = [p["page"] for p in pages if p["ms"] >= 1000]
        c.evidence = ", ".join(f"{p['page']} {p['ms']} ms" for p in pages)
        c.evidence += f". Target < 1 s: {verdict(slow)}"
    rows.assert_all_passed()


# --- T12: backup and restore ---------------------------------------------------------------


def test_t12_backup_and_restore(
    stack: Stack, check: CheckStart, tmp_path_factory: pytest.TempPathFactory
) -> None:
    how = (
        "Backup and restore: pg_dump -Fc inside the stack's postgres (with the snapshot the "
        "source counts were taken in, so the running demo can't skew them), pg_restore into a "
        "second postgres:18 container on the project's network (removed afterwards), then "
        "count(*) of every table in public on both sides; pass if all are equal. The nightly "
        "dump to R2 is not in scope until hosting"
    )
    with check("T12", how) as c:
        result = measure.backup_restore(stack, tmp_path_factory.mktemp("backup"))
        total = sum(a for a, _ in result.counts.values())
        biggest = sorted(result.counts.items(), key=lambda item: -item[1][0])[:4]
        c.evidence = (
            f"{len(result.counts)} tables, {total} rows in all, "
            f"{len(result.counts) - len(result.mismatched)} equal; dump "
            f"{result.dump_bytes / 2**20:.1f} MiB in {result.dump_s:.1f} s, restore "
            f"{result.restore_s:.1f} s; largest: "
            + ", ".join(f"{t} {a}/{b}" for t, (a, b) in biggest)
        )
        c.evidence += f"; public has {result.expected_tables} tables (information_schema)"
        problems = result.problems
        assert not problems, "; ".join(problems)
        restore_left = measure.oom_and_restarts(stack.project).get(f"{stack.project}-restore")
        assert restore_left is None, "the restore container is still there"


# --- T10: one command, and the health checks ------------------------------------------------


def test_t10_health(stack: Stack, check: CheckStart) -> None:
    how = (
        "One command starts and one stops everything; health endpoints: ./demo.sh up started "
        "the stack (header); here the api and worker health checks are healthy and /healthz "
        "and /readyz answer 200. The stop is recorded after teardown"
    )
    with check("T10", how) as c:
        done = stack.run_compose("ps", "--format", "json", "api", "worker", timeout=60)
        health = {
            s["Service"]: s.get("Health", "")
            for s in (json.loads(line) for line in done.stdout.splitlines() if line.strip())
        }
        with httpx.Client(base_url=stack.url, timeout=10) as client:
            codes = {path: client.get(path).status_code for path in ("/healthz", "/readyz")}
        c.evidence = f"health checks {health}; {codes}"
        assert health == {"api": "healthy", "worker": "healthy"}, health
        assert set(codes.values()) == {200}, codes


# --- T13: configuration --------------------------------------------------------------------

# Every place the server reads (or names) a file. Anything the grep finds that isn't listed
# here fails the row.
CONFIG_ALLOWED: dict[str, tuple[str, str]] = {
    # file: (a regex the line must match, why it's allowed)
    "api/spa.py": (r"dist|FileResponse|API_PATHS", "the dashboard dist (HALTWATCH_DASHBOARD_DIST)"),
    "api/app.py": (r"openapi\.json", "the OpenAPI route's URL, not a file"),
    "pricing/snapshot.py": (r"litellm-prices\.json|SNAPSHOT_PATH", "the bundled price snapshot"),
    "fx/snapshot.py": (r"ecb-rates\.json|SNAPSHOT_PATH", "the bundled FX snapshot"),
    "db/migrations.py": (r"alembic\.ini|SERVER_DIR", "Alembic's own configuration"),
    "config.py": (
        r'env_file="\.env"|model_prices_and_context_window\.json|haltwatch-worker\.alive',
        "settings from environment variables and .env (pydantic-settings); the prices URL; "
        "the worker's liveness file (written, never read as configuration)",
    ),
    "demo/seed.py": (
        r"os\.open|os\.fdopen|key_file\.read_text",
        "the demo seed's own secrets file (the agent key it writes and reads back), not config",
    ),
    "cli.py": (r"secrets_dir", "demo-seed --secrets-dir, where that secrets file goes"),
}
FILE_READ = re.compile(
    r"(?<![\w.])open\(|os\.open\(|\.read_text\(|\.read_bytes\(|FileResponse\(|"
    r"StaticFiles\(|Path\(|\.(?:toml|ini|ya?ml|json|env|cfg|conf)[\"']|configparser|tomllib"
)


def test_t13_configuration_only_env_and_database(stack: Stack, check: CheckStart) -> None:
    how = (
        "Configuration lives only in environment variables and the database: a grep of "
        "apps/server/src (the clone) for file reads and config-file names (open(, "
        "read_text(, read_bytes(, Path(, .toml/.ini/.yaml/.json/.env/.cfg); allowed: the "
        "dashboard dist, the bundled price and FX snapshots, Alembic, and .env via "
        "pydantic-settings (each listed in the test); anything else fails"
    )
    with check("T13", how) as c:
        root = stack.clone_dir / "apps" / "server" / "src" / "haltwatch_server"
        hits: dict[str, list[str]] = {}
        unexpected: list[str] = []
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(root).as_posix()
            for number, line in enumerate(path.read_text().splitlines(), 1):
                code = line.split("#", 1)[0]
                if not FILE_READ.search(code):
                    continue
                allowed = CONFIG_ALLOWED.get(rel)
                if allowed and re.search(allowed[0], code) or rel == "telegram/fake.py":
                    hits.setdefault(rel, []).append(str(number))
                else:
                    unexpected.append(f"{rel}:{number}: {code.strip()[:100]}")
        c.evidence = (
            "allowed: "
            + "; ".join(
                f"{rel} (lines {', '.join(lines)}): "
                f"{CONFIG_ALLOWED[rel][1] if rel in CONFIG_ALLOWED else 'test-only fake'}"
                for rel, lines in hits.items()
            )
            + (f". NOT allowed: {unexpected}" if unexpected else ". Nothing else")
        )
        assert not unexpected, f"file reads outside the allowed list: {unexpected}"


# --- T14: CI -------------------------------------------------------------------------------


def test_t14_ci(stack: Stack, check: CheckStart) -> None:
    how = (
        "CI runs lint, types, tests and a dashboard smoke test: .github/workflows/ci.yml in "
        "the clone"
    )
    with check("T14", how) as c:
        workflow = yaml.safe_load((stack.clone_dir / ".github/workflows/ci.yml").read_text())
        runs = {
            job: " ".join(str(step.get("run", "")) for step in spec.get("steps", []))
            for job, spec in workflow["jobs"].items()
        }
        wanted = {
            "lint (ruff)": "ruff check",
            "types (mypy)": "mypy",
            "tests (pytest)": "pytest",
            "dashboard smoke (Playwright)": "playwright",
            "demo smoke": "demo.sh up",
        }
        found = {
            name: [job for job, text in runs.items() if needle in text]
            for name, needle in wanted.items()
        }
        c.evidence = (
            "; ".join(f"{name}: job {', '.join(jobs) or 'NONE'}" for name, jobs in found.items())
            + " (.github/workflows/ci.yml)"
        )
        assert all(found.values()), found


# --- T15, T16: the manual rows -------------------------------------------------------------


@pytest.mark.parametrize(
    ("criterion", "how"),
    [
        ("T15", "Accessibility: works by keyboard; status is never colour alone (a guide "
                "checklist, run by hand once)"),
        ("T16", "Telegram with a real bot (a manual step; the user runs it once with the "
                "demo bot and ticks it off here)"),
    ],
)  # fmt: skip
def test_t15_t16_manual_rows(criterion: str, how: str, check: CheckStart) -> None:
    with check(criterion, how) as c:
        c.result = "measured"
        c.evidence = MANUAL


# --- T11: the logs, last (every request above is in them) ----------------------------------


def test_t11_json_logs_with_request_ids(stack: Stack, check: CheckStart) -> None:
    how = (
        "JSON logs with a request ID on every line: the API's logs for the whole run (docker "
        "compose logs api), and the worker's: every line is JSON, and every API request line "
        "has request_id"
    )
    with check("T11", how) as c:
        logs = measure.log_check(stack, "api")
        worker = measure.log_check(stack, "worker")
        c.evidence = (
            f"api: {logs.json_lines}/{logs.lines} lines JSON, {logs.request_lines_with_id}/"
            f"{logs.request_lines} request lines with request_id; worker: {worker.json_lines}/"
            f"{worker.lines} lines JSON"
            + (f"; not JSON, e.g. {logs.not_json[:3]}" if logs.not_json else "")
            + (f"; worker not JSON, e.g. {worker.not_json[:3]}" if worker.not_json else "")
        )
        problems = logs.problems("api") + worker.problems("worker", requests=False)
        assert not problems, "; ".join(problems)
