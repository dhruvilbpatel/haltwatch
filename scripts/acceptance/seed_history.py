"""Synthetic history for the dashboard timings: N agents × D days × R runs per
agent per day × S spans per run, written straight into an acceptance stack's database.

    uv run python scripts/acceptance/seed_history.py --project haltwatch-accept-<hex> \
        [--agents 50] [--days 30] [--runs-per-day 20] [--spans-per-run 5]

It writes through `docker compose -p <project> exec -T postgres psql`, in one transaction of
set-based SQL (INSERT ... SELECT over generate_series), into the tables ingest writes: agents,
runs and spans, in the demo workspace. spans is partitioned by day on start_time (UTC); the
worker's partition job only keeps two days back, so the missing daily partitions are created
first with the same statement as `worker/jobs/partitions.create_partition`
(CREATE TABLE IF NOT EXISTS spans_pYYYYMMDD PARTITION OF spans FOR VALUES FROM (day) TO (day+1)).
Every run is finished (succeeded), its spans are an agent root plus alternating model
(gpt-4o-mini, priced at the newest global price row) and tool spans, and the run's totals are
the sums of its spans. The agents are named history-01 ... history-NN; it refuses to seed twice,
and refuses any project that isn't haltwatch-accept-*. It prints the row counts.
"""

import argparse
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests" / "acceptance"))

from stack import check_project  # noqa: E402  (tests/acceptance isn't a package)

DEMO_ORG = "Haltwatch Demo"
DEMO_WORKSPACE = "Demo"
PREFIX = "history-"
TOKENS_IN, TOKENS_OUT = 800, 200  # per model span
SPAN_STEP_S = 2  # span k starts k × 2 s into the run, and lasts 1.5 s


def partition_sql(day: date) -> str:
    """The worker's own partition statement (worker/jobs/partitions.create_partition)."""
    lower = datetime.combine(day, clock_time.min, tzinfo=UTC).isoformat()
    upper = datetime.combine(day + timedelta(days=1), clock_time.min, tzinfo=UTC).isoformat()
    return (
        f'CREATE TABLE IF NOT EXISTS "spans_p{day:%Y%m%d}" PARTITION OF "spans" '
        f"FOR VALUES FROM ('{lower}') TO ('{upper}');"
    )


def build_sql(agents: int, days: int, runs_per_day: int, spans_per_run: int, today: date) -> str:
    """The whole seed, as one psql script. Only integers are formatted into it."""
    if not (1 <= agents <= 99 and 1 <= days <= 30 and runs_per_day >= 1 and spans_per_run >= 2):
        raise ValueError("need 1-99 agents, 1-30 days, >= 1 run per day, >= 2 spans per run")
    # Run n of day d starts 1 h + d days + n × (20 h / runs) ago: all in the past, all within
    # the last `days` days, so inside the spans' 30-day retention.
    gap_s = 20 * 3600 // runs_per_day
    run_s = spans_per_run * SPAN_STEP_S
    model_calls = spans_per_run // 2  # spans 1, 3, 5, ...
    tool_calls = (spans_per_run - 1) // 2  # spans 2, 4, ...
    partitions = "\n".join(partition_sql(today - timedelta(days=n)) for n in range(days + 2))
    return f"""
\\set ON_ERROR_STOP 1
SET client_min_messages = warning;
BEGIN;
{partitions}

CREATE TEMP TABLE hist_ws ON COMMIT DROP AS
  SELECT w.id FROM workspaces w JOIN organizations o ON o.id = w.organization_id
  WHERE o.name = '{DEMO_ORG}' AND w.name = '{DEMO_WORKSPACE}';
DO $$ BEGIN
  IF (SELECT count(*) FROM hist_ws) <> 1 THEN
    RAISE EXCEPTION 'no demo workspace ({DEMO_ORG} / {DEMO_WORKSPACE}) in this database';
  END IF;
  IF EXISTS (SELECT 1 FROM agents WHERE workspace_id = (SELECT id FROM hist_ws)
             AND name LIKE '{PREFIX}%') THEN
    RAISE EXCEPTION 'history is already seeded here ({PREFIX}* agents exist)';
  END IF;
END $$;

CREATE TEMP TABLE hist_price ON COMMIT DROP AS
  SELECT round(({TOKENS_IN} * input_per_mtok_usd + {TOKENS_OUT} * output_per_mtok_usd)
               / 1000000, 8) AS per_call
  FROM model_prices WHERE model = 'gpt-4o-mini' AND workspace_id IS NULL
  ORDER BY valid_from DESC LIMIT 1;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM hist_price) THEN
    RAISE EXCEPTION 'no global price for gpt-4o-mini';
  END IF;
END $$;

INSERT INTO agents (workspace_id, name, connection, lifecycle, framework, sdk_version,
                    status, health, last_seen_at)
  SELECT (SELECT id FROM hist_ws), '{PREFIX}' || lpad(g::text, 2, '0'), 'sdk', 'short_lived',
         'python', '0.2.0', 'active', 'healthy', now() - interval '1 hour'
  FROM generate_series(1, {agents}) g;

CREATE TEMP TABLE hist_runs ON COMMIT DROP AS
  SELECT a.id AS agent_id, a.workspace_id,
         md5(a.id::text || '-' || d || '-' || n) AS trace_id,
         now() - interval '1 hour' - make_interval(days => d, secs => n * {gap_s})
           AS started_at
  FROM agents a, generate_series(0, {days - 1}) d, generate_series(0, {runs_per_day - 1}) n
  WHERE a.workspace_id = (SELECT id FROM hist_ws) AND a.name LIKE '{PREFIX}%';

INSERT INTO runs (agent_id, workspace_id, trace_id, status, started_at, ended_at,
                  model_calls, tool_calls, tokens_in, tokens_out, cost_usd, last_activity_at)
  SELECT h.agent_id, h.workspace_id, h.trace_id, 'succeeded', h.started_at,
         h.started_at + make_interval(secs => {run_s}),
         {model_calls}, {tool_calls}, {model_calls * TOKENS_IN}, {model_calls * TOKENS_OUT},
         {model_calls} * p.per_call, h.started_at + make_interval(secs => {run_s})
  FROM hist_runs h, hist_price p;

INSERT INTO spans (start_time, workspace_id, trace_id, span_id, run_id, agent_id,
                   parent_span_id, kind, name, provider, model, tool_name, status,
                   duration_ms, tokens_in, tokens_out, cost_usd, priced, attributes,
                   received_at)
  SELECT r.started_at + make_interval(secs => k * {SPAN_STEP_S}), r.workspace_id, r.trace_id,
         substr(md5(r.trace_id || '-' || k), 1, 16), r.id, r.agent_id,
         CASE WHEN k > 0 THEN substr(md5(r.trace_id || '-0'), 1, 16) END,
         CASE WHEN k = 0 THEN 'agent' WHEN k % 2 = 1 THEN 'model' ELSE 'tool' END,
         CASE WHEN k = 0 THEN 'invoke_agent history' WHEN k % 2 = 1 THEN 'chat gpt-4o-mini'
              ELSE 'execute_tool lookup_order' END,
         CASE WHEN k % 2 = 1 THEN 'openai' END,
         CASE WHEN k % 2 = 1 THEN 'gpt-4o-mini' END,
         CASE WHEN k > 0 AND k % 2 = 0 THEN 'lookup_order' END,
         'ok',
         CASE WHEN k = 0 THEN {run_s * 1000} ELSE 1500 END,
         CASE WHEN k % 2 = 1 THEN {TOKENS_IN} END,
         CASE WHEN k % 2 = 1 THEN {TOKENS_OUT} END,
         CASE WHEN k % 2 = 1 THEN p.per_call END,
         k % 2 = 1, '{{}}'::jsonb, r.started_at + make_interval(secs => {run_s + 1})
  FROM runs r
  JOIN hist_runs h ON h.agent_id = r.agent_id AND h.trace_id = r.trace_id
  CROSS JOIN hist_price p
  CROSS JOIN generate_series(0, {spans_per_run - 1}) k;
COMMIT;
ANALYZE agents;
ANALYZE runs;
ANALYZE spans;
SELECT 'agents', count(*) FROM agents a JOIN workspaces w ON w.id = a.workspace_id
  WHERE w.name = '{DEMO_WORKSPACE}' AND a.name LIKE '{PREFIX}%';
SELECT 'runs', count(*) FROM runs r JOIN agents a ON a.id = r.agent_id
  WHERE a.name LIKE '{PREFIX}%';
SELECT 'spans', count(*) FROM spans s JOIN agents a ON a.id = s.agent_id
  WHERE a.name LIKE '{PREFIX}%';
SELECT 'span partitions', count(*) FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent
  WHERE p.relname = 'spans';
"""


def seed(
    project: str,
    agents: int = 50,
    days: int = 30,
    runs_per_day: int = 20,
    spans_per_run: int = 5,
) -> dict[str, int]:
    """Seed the stack's database; the row counts (agents, runs, spans, span partitions)."""
    check_project(project)
    sql = build_sql(agents, days, runs_per_day, spans_per_run, datetime.now(UTC).date())
    done = subprocess.run(
        ["docker", "compose", "-p", project, "exec", "-T", "postgres", "psql", "-U", "haltwatch",
         "-d", "haltwatch", "-q", "-tA", "-F", "|"],
        input=sql, capture_output=True, text=True, timeout=900, check=False,
    )  # fmt: skip
    if done.returncode != 0:
        raise RuntimeError(f"the history seed failed: {done.stderr.strip()[-600:]}")
    counts: dict[str, int] = {}
    for line in done.stdout.splitlines():
        name, sep, value = line.partition("|")
        if sep and value.strip().isdigit():
            counts[name] = int(value)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--project", required=True, help="the acceptance project")
    parser.add_argument("--agents", type=int, default=50)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--runs-per-day", type=int, default=20)
    parser.add_argument("--spans-per-run", type=int, default=5)
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        counts = seed(args.project, args.agents, args.days, args.runs_per_day, args.spans_per_run)
    except (ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"seed_history: {exc}", file=sys.stderr)
        return 1
    for name, value in counts.items():
        print(f"{name}: {value}")
    print(f"seeded in {time.monotonic() - started:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
