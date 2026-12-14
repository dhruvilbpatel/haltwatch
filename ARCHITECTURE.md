# Haltwatch architecture

How Haltwatch is built, from one model call to deployment. The [README](README.md) says what
Haltwatch does and how to run it; this page says how it works inside and why it is built
that way. File paths are relative to the repository root; server modules live under
`apps/server/src/haltwatch_server/` and the SDK under `packages/sdk/src/haltwatch/`.

Contents:

1. [The pieces and where they run](#1-the-pieces-and-where-they-run)
2. [One model call](#2-one-model-call)
3. [One span](#3-one-span)
4. [Pause, resume and kill](#4-pause-resume-and-kill)
5. [An approval](#5-an-approval)
6. [Health](#6-health)
7. [Telegram](#7-telegram)
8. [Framework adapters](#8-framework-adapters)
9. [Failure modes](#9-failure-modes)
10. [Deployment and operations](#10-deployment-and-operations)

## 1. The pieces and where they run

Haltwatch is two server processes and one database, plus a small SDK inside each agent. Both
server processes come from the same Python package and the same Docker image: `haltwatch api`
and `haltwatch worker` (`cli.py`). Keeping it this small is deliberate: everything fits on one
laptop next to an IDE, and every piece of state lives in one place, Postgres.

```mermaid
flowchart LR
    subgraph agent["Agent process"]
        code["Agent code and its framework"] --> adapter["Framework adapter"]
        adapter --> gate["SDK gate: rules, lease, pause and kill"]
        gate --> ctl["Control thread: check-in every 5 s"]
        gate --> exp["Exporter thread: span batches"]
    end
    otel["Agent with OpenTelemetry only"]
    subgraph api["API service: haltwatch api"]
        agentapi["Agent API: /v1/control, /v1/agents, /v1/runs"]
        ingest["Ingest: /v1/traces"]
        policy["Policy: leases, budgets, rules, approvals, commands"]
        dash["Dashboard API: /api/..."]
        sse["Live updates: SSE"]
        spa["Built dashboard files"]
    end
    worker["Worker: haltwatch worker, jobs and Telegram"]
    db[("Postgres 18")]
    browser["Dashboard in the browser"]
    tg["Telegram Bot API"]

    ctl --> agentapi
    exp --> ingest
    otel --> ingest
    agentapi --> policy
    ingest --> policy
    dash --> policy
    policy <--> db
    db -- "NOTIFY haltwatch_changes" --> sse
    browser <--> dash
    sse --> browser
    spa --> browser
    worker <--> db
    worker <--> tg
```

| Piece | Runs where | What it does | Code |
| --- | --- | --- | --- |
| SDK | Inside each agent's process | Checks runs, model calls and tool calls before they run; holds a budget lease per run; checks in every 5 s; sends spans in the background; never raises its own errors into the agent | `packages/sdk/src/haltwatch/` |
| API service | Server | One FastAPI app: the agent API (registration, run start, control poll, leases, rules, approvals), OTLP ingest, the dashboard API, the SSE stream and the built dashboard | `api/app.py` |
| Policy | Modules inside the API service (the worker calls some of them too) | Leases and budgets, pause, resume and kill, tool rules, approvals, incidents | `policy/` |
| Ingest | Module inside the API service | Parses OTLP, maps spans to one shape, removes known content attributes, prices model calls, writes spans and run totals, settles spend, counts loops | `ingest/`, `pricing/`, `detection/loops.py` |
| Worker | Server, a separate process | Runs recurring jobs from a Postgres job table, and the Telegram poller and sender | `worker/`, `telegram/`, `notify/` |
| Postgres 18 | Server | The only datastore. It also carries the live-update signals (LISTEN/NOTIFY) and the worker's job queue | `db/` |
| Dashboard | Browser, served by the API | A React app; it refetches what a live-update signal names | `apps/dashboard/` |

**The API** (`api/app.py`) builds one app per process. `haltwatch api` starts
`HALTWATCH_API_WORKERS` Uvicorn processes: 1 by default, 2 in both Compose stacks. Each
process has its own rate limiters. The throughput limits (control, approval and ingest
requests per API key) are per process, so two processes allow twice the rate. The security
limits (failed sign-ins per account and per address, password changes, Telegram link codes
and test messages) are divided across the processes, rounded up, so the whole API keeps them
(`ratelimit/bucket.py`; `test_security_limiters_are_split_across_workers` in
`apps/server/tests/test_app.py`).

**Logs** are one JSON object per line (`logging.py`). Uvicorn's access log is off; the
request middleware (`api/errors.py`) writes one `request` line per request with its
`request_id`, which is also returned in the `X-Request-ID` header and in error bodies. The
acceptance run (T11) checks that every API and worker line is JSON and every request line
has a `request_id`.

**The worker** (`worker/loop.py`, `worker/queue.py`) claims one due job at a time from the
`jobs` table with `FOR UPDATE SKIP LOCKED`, runs its handler under a timeout, and records the
outcome. One-off jobs retry with exponential backoff (at most 1 hour between tries) and give
up after 10 attempts; recurring jobs never give up. It touches a heartbeat file after every
loop, which the container health check reads. The recurring jobs (`worker/main.py`):

| Job | Every | What it does |
| --- | --- | --- |
| `approvals.expire` | 15 s | Ends overdue approval requests as expired |
| `health.sweep` | 30 s | Dead agents, stuck runs, missed schedules ([section 6](#6-health)) |
| `leases.expire` | 30 s | Releases leases nobody renewed or released, and drops reported spend whose spans never arrived |
| `budgets.period_reset` | 1 min | Resumes agents a day or month budget paused, once the period is over |
| `runs.close_abandoned` | 5 min | Closes runs with no activity for an hour as abandoned |
| `sessions.purge` | 1 hour | Deletes expired sign-in sessions |
| `partitions.maintain` | daily | Creates daily partitions a week ahead and drops expired ones |
| prices and FX refresh | daily | Model prices from LiteLLM's table; exchange rates from the ECB |
| `channels.cleanup` | daily | Drops expired Telegram link codes and action tokens |
| `approvals.wipe_previews` | daily | Wipes argument previews 30 days after the decision |

**One lock order.** Every server path that locks more than one kind of row locks them in
this order: agents → incidents → approval requests → runs → leases → usage rows →
notifications → action tokens. Rows of one kind are locked in a fixed order too (agents by ID, for example). A fixed order is what
lets leases, ingest, commands, the worker and Telegram taps run at the same time without
deadlocks (`test_leases_and_ingest_interleave_without_deadlocks` in
`apps/server/tests/test_control_concurrency.py`). There are two documented exceptions. The
daily preview wipe locks only final approval requests, which no other path locks again, so
it takes no agent lock. A kill, holding the agent, denies the agent's pending approval
requests before it adds incident events.

## 2. One model call

The SDK checks a model call against a *lease*: a small slice of the remaining budget that the
server reserves for one run. Most checks are answered from the lease in memory, so they need
no network call.

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent code
    participant G as SDK gate
    participant C as SDK control
    participant API as API control endpoints
    participant DB as Postgres
    participant I as Ingest

    A->>G: model call (run trace id, model)
    G->>G: killed raises, paused holds, fail-closed and stale refuses
    alt the run's lease has balance and is fresh
        G-->>A: go (local, no network)
    else no lease, spent, old or a new model
        G->>C: one lease request per run at a time
        C->>API: POST /v1/control/lease
        API->>DB: lock the agent (FOR NO KEY UPDATE), upsert the run
        API->>DB: release the old lease, keep reported spend held
        API->>DB: lock usage rows of every applicable budget
        alt every blocking budget has money left
            API->>DB: insert the lease, reserve it on each budget
            API-->>C: allow: lease id, amount, prices, control state
            C-->>G: new lease
            G-->>A: go
        else a blocking budget is spent
            API->>DB: open the budget incident, commit
            API->>DB: apply it: stop the run, or pause or kill the agent
            API-->>C: deny: budget_exceeded and the budget
            G-->>A: raise BudgetExceeded
        end
    end
    A->>G: after the call: tokens
    G->>G: charge the lease at the lease's prices
    Note over A,I: Later the span arrives through ingest, is priced, and settles the spend
    I->>DB: spend added, what the lease held is freed
```

**In the SDK** (`gate.py`, `lease.py`, `control.py`):

- **The order of checks.** A wrong API key (HTTP 401) turns the gate into a no-op. Otherwise
  a kill raises `AgentKilled`; a pause holds the call (or raises `AgentPaused` with
  `on_pause="raise"`) for up to `pause_timeout`, 30 minutes by default; a fail-closed agent
  whose last contact is more than 15 s old raises `HaltwatchUnavailable`; then a model call
  needs a lease with balance.
- **The first check.** A process's first check waits up to 5 s for the first control reply
  and the tool rules it names, so it starts with the current state.
- **Renewal.** A lease is renewed when it is 4 minutes old, 30 s before it expires, when its
  balance is spent, or when the run calls a model the lease has no price for. Threads of one
  run share one renewal instead of each asking (`test_concurrent_renewals_of_one_run_ask_once`
  in `packages/sdk/tests/test_sdk_gate.py`). A renewal names the models the process used
  recently, so the reply carries their prices.
- **Charging.** After each call the SDK charges the lease with the same arithmetic the
  server's pricing uses, including cached and cache-write tokens. When the run ends, the
  control thread releases the lease and reports what the run spent.

**On the server** (`api/control.py`, `policy/leases.py`, `policy/usage.py`,
`policy/budgets.py`):

- **The agent lock.** The lease path finds and locks its agent in one statement with
  `FOR NO KEY UPDATE` (`_locked_agent`). That still serialises it with every other writer of
  the agent, which take `FOR UPDATE`, but not with inserts that only reference the agent
  (runs, spans, leases).
- **Fewer writes.** The lease path writes the agent's `last_seen_at` only when the stored
  value is at least 5 s old (`test_a_lease_touches_last_seen_only_after_5_seconds` in
  `apps/server/tests/test_control_api.py`). Market exchange rates are cached per process for
  60 s (`fx/rates.py`; `test_market_rates_are_cached_for_60_seconds` in
  `apps/server/tests/test_periods_fx.py`); a workspace's own rate override applies at once.
  Prices are cached per process for 60 s (`pricing/lookup.py`). Each statement on the
  lease path has a 2 s timeout.
- **The amount.** For each blocking budget the lease takes 10% of what is left, but at least
  1% of the limit and never more than is left. The lease is the smallest of these, capped at
  the workspace's lease cap (₹10 by default, converted to the workspace currency). Without a
  blocking budget the lease is unlimited. A lease lasts 5 minutes.
- **Reported spend.** On renewal or release the SDK reports what it spent. The part ingest
  hasn't settled yet stays reserved on the budgets ("held") until the spans arrive, so a
  renewal can't free money that was already spent. A hold whose spans never arrive stops
  counting after 10 minutes (`leases.expire`).
- **Exhaustion** has two phases. The incident opens inside the transaction that holds the
  usage locks; the action runs after that commits, in its own transaction, locking agents
  first. A run budget stops only that run, and the agent's next run goes ahead
  (`test_run_budget_stops_only_the_run` in `apps/server/tests/test_budget_policy.py`). A day
  or month budget pauses or kills the agent, or for a workspace budget every SDK agent in
  the workspace, as its owner chose; or it only alerts. Agents connected only through
  OpenTelemetry are never blocked: their budgets alert.

**Measured.** Checks against a lease the SDK already holds take p95 1.5 µs. Getting a new
lease from the server is slower than the 20 ms target when many arrive at once. These are
p95 times with 2 API workers and 2,000 requests per shape (`scripts/lease_load.py`, from
a clean-stack measurement and the acceptance run on the busy demo stack):

| Shape | Clean stack (17 Oct 2026) | Busy demo stack (18 Oct 2026) |
| --- | ---: | ---: |
| One lease at a time | 20.8 ms | 22.0 ms |
| One agent, 10 leases at once | 86 ms | 94.5 ms |
| 10 agents, 1 lease each at once | 74 ms | 70.2 ms |

The concurrent shapes queue on the agent's lock and on the workspace budget's usage row.
That queueing is what keeps budgets exact, and an agent asks for a lease about once per run,
so it rarely waits like this. `scripts/lease_bench.py --workers 1,2` repeats the measurement
on a throwaway stack.

## 3. One span

Everything Haltwatch knows about what an agent did arrives as OpenTelemetry spans. The SDK
encodes them as OTLP/JSON itself, so it needs no OpenTelemetry packages; other agents can
send OTLP/JSON or protobuf from any exporter.

```mermaid
flowchart TD
    sdk["SDK exporter: batches of up to 200 spans, every second"] --> post["POST /v1/traces"]
    otel["OpenTelemetry exporter"] --> post
    post --> limit{"Per-key span rate within the limit?"}
    limit -- "no" --> busy["429 with Retry-After; the SDK keeps its queue and retries"]
    limit -- "yes" --> agent["Find the agent: haltwatch.agent.id, else gen_ai.agent.name or service.name"]
    agent --> map["Map each span: kind, GenAI names, tokens; remove known content attributes; cap sizes; fingerprint tool input"]
    map --> price["Price model spans from the price book"]
    price --> write["One transaction: upsert runs, insert new spans, add run totals"]
    write --> settle["Settle spend: lease holds, then budget usage rows"]
    settle --> loops["Count identical tool calls per run"]
    loops --> notify["pg_notify haltwatch_changes, sent on commit"]
    notify --> commit["Commit"]
    commit --> act["Apply budget actions and loop pauses, each in its own transaction"]
    commit --> hub["Each API process: one LISTEN connection"]
    hub --> stream["SSE stream per browser: at most one event a second, ping every 15 s"]
    stream --> refetch["Dashboard refetches the agents and runs the event names"]
```

**Ingest** (`api/agent.py`, `ingest/`):

- **Limits.** A request holds at most 5,000 spans. Spans are rate-limited per API key with a
  token bucket in each API process (`HALTWATCH_INGEST_RATE`, 500 spans/s by default); over
  it the request gets 429 with `Retry-After`. Spans that started outside the last 48 hours
  are rejected and counted in OTLP's partial-success reply.
- **The agent.** SDK spans carry `haltwatch.agent.id` on their resource. Other spans name
  their agent with `gen_ai.agent.name` or `service.name`, and an unknown name creates an
  OpenTelemetry-only (watch-only) agent.
- **Mapping** (`ingest/mapping.py`) turns OTel GenAI and OpenInference attributes into one
  internal shape that follows the GenAI names: kind (model, tool or agent), provider,
  model, token counts and tool name (other spans are kept as `other`). Known prompt and output attributes are removed here:
  a denylist of content keys and key prefixes (GenAI messages, tool arguments and results,
  and the content attributes of OpenInference, Pydantic AI, Traceloop, the Vercel AI SDK,
  Langfuse and MLflow), matched ignoring case (`test_content_keys_are_stripped` in
  `apps/server/tests/test_mapping.py`). Being a denylist, it removes only names it knows.
  Each remaining value is capped at 1 KB and a span's attributes at 16 KB. Loop counting
  uses a fingerprint of each tool call's input: the SDK's own `haltwatch.tool.input_fp`, or
  the first 16 hex digits of a SHA-256 of the input attribute, computed before it is removed.
- **Pricing** (`pricing/lookup.py`). A model's price is the workspace's override, else the
  global price valid at the span's start; if neither exists, the same two for the model
  name without a date suffix. A span with no price is stored with no cost, and the run
  page counts it as unpriced.
- **Writing** (`ingest/writer.py`) happens in one transaction per request: agents, runs,
  spans (inserted with `ON CONFLICT DO NOTHING`, so a retried export never counts twice),
  then run totals from the spans actually inserted. Spend settlement locks the spans'
  leases, then the usage rows. Loop counting runs in a savepoint, so a failure there never
  loses the spans.
- **Loops** (`detection/loops.py`). A run that calls the same tool with the same input
  fingerprint as often as the loop threshold (5 by default) opens a loop incident; after the
  commit, the agent is paused if it uses the SDK. A resume restarts the counting from that
  moment.

**Live updates** (`live/`, D31). A signal says what changed, never the data itself: the
workspace and the IDs of agents, runs, incidents and approvals, and whether budgets changed
(more than 50 IDs of a kind become "refetch everything"). It is queued with `pg_notify` inside
the writer's transaction, so Postgres delivers it only if the transaction commits. Each API
process holds one LISTEN connection (`live/hub.py`) and fans signals out to the browsers
watching that workspace. A stream (`live/stream.py`) merges signals into at most one event per
second, sends a ping after 15 s of silence, and re-checks the session every 60 s; a lost
LISTEN connection ends with a `resync` event for everyone once it is back. The dashboard
(`apps/dashboard/src/live/use-workspace-events.ts`) invalidates the matching queries and
refetches.

## 4. Pause, resume and kill

A person pauses, resumes or kills an SDK agent from the dashboard or from a Telegram button.
Both call the same function, `issue_command` (`policy/control.py`); the system calls it too
for budget and loop pauses. The agent learns of it at its next check-in.

```mermaid
sequenceDiagram
    autonumber
    participant P as Person
    participant UI as Dashboard or Telegram
    participant API as API or worker
    participant DB as Postgres
    participant C as SDK control thread
    participant G as SDK gate
    participant A as Agent code

    P->>UI: Pause, Resume or Kill
    UI->>API: POST .../agents/{id}/commands, or a button tap
    API->>DB: lock the agent, insert the command, set its status
    opt kill
        API->>DB: deny pending approvals, stop running runs, release their leases
    end
    API->>DB: audit row, incident event, outbox rows, NOTIFY
    API-->>UI: the agent's new state
    loop every 5 s, every 2 s while a call is held
        C->>API: POST /v1/control with the last command seen
        API->>DB: lock the agent, record the check-in, acknowledge commands
        API-->>C: status, cause, reason, failure mode, latest command, rules version
    end
    C->>G: new state
    alt paused
        G->>A: the next call waits until resume or kill
    else killed
        G->>A: the next call raises AgentKilled
    else resumed
        G->>A: the held call goes through
    end
```

- **The command** (`policy/control.py`, `api/commands.py`). The dashboard sends an
  idempotency key with each command, so a repeated click changes nothing. A command that
  wouldn't change anything is a no-op: a pause never downgrades a kill. Archived agents and
  watch-only agents can't be paused, resumed or killed.
- **A kill** stops the agent's running runs, releases their leases and denies its pending
  approval requests, in the lock order (agent, approval requests, runs, leases, usage).
- **A resume** clears the status cause and restarts loop counting for running runs, so the
  calls that caused a loop pause don't pause the agent again at once.
- **The check-in is the heartbeat** (`detection/heartbeat.py`). Each control poll locks the
  agent, records `last_seen_at`, and acknowledges every command up to the one the SDK saw;
  the acknowledgement adds "Agent confirmed" to the incident. A poll after a clean shutdown
  (including Ctrl+C or SIGTERM) marks the agent stopped instead of letting it go dead.
- **In the SDK** (`control.py`), one daemon thread polls every 5 s, and every 2 s while a
  call is held. Lease replies carry the same control state, so a new lease can deliver a
  pause too. On 429 or 503 the thread waits out `Retry-After`, or an exponential backoff
  from 1 to 60 s, before any control call.

## 5. An approval

Tool rules say Allow, Deny or Needs approval for a tool name or a `*` pattern. A call that
needs approval waits for a workspace owner.

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent code
    participant S as SDK gate
    participant API as API
    participant DB as Postgres
    participant W as Worker
    participant O as Owner

    Note over S: rules cached, a new rules version is fetched at the next check-in
    A->>S: tool call
    S->>S: match the cached rules
    alt Allow or no rule
        S-->>A: run the tool
    else Deny
        S-->>A: raise ToolDenied
    else Needs approval
        S->>API: POST /v1/control/approvals: tool, input fingerprint, redacted preview, call key
        API->>DB: lock the agent, re-check the rule
        API->>DB: attach to an identical pending request, or create one and queue a message per owner
        API-->>S: pending, expires in N s
        W->>O: Telegram message with Approve and Deny
        loop every 2 s until the timeout plus 10 s
            S->>API: POST /v1/control/approvals/{id}
            API-->>S: status
        end
        O->>API: Approve or Deny, in the dashboard or on Telegram
        API->>DB: lock the agent, then the request, decide, edit every message
        API-->>S: approved or denied
        alt approved
            S-->>A: run the tool
        else denied, expired or killed
            S-->>A: raise ToolDenied, or AgentKilled after a kill
        end
    end
    W->>DB: approvals.expire every 15 s ends overdue requests
```

1. **Rules** (`policy/rules.py`, the SDK's `rules.py`). The most specific matching rule wins:
   an exact name beats a pattern, then the pattern with the most literal characters, then
   the oldest rule. No match means allow. The SDK and the server use the same matching
   algorithm. A rule change bumps the agent's `rules_version`; the SDK sees the new version
   in its next control reply and fetches the rules.
2. **Local decision** (`gate.py`). Allow runs the tool and Deny raises `ToolDenied` at
   once, with no network call.
3. **Create** (`policy/approvals.py`, `request_approval`). The SDK sends the tool name, a
   fingerprint of the arguments, a redacted preview (`preview.py`: secret-looking keys masked,
   about 1 KB in all, or your own summary) and a fresh call key, so a retried create never asks
   twice. The server locks the agent and re-checks the current rule. It attaches the call to
   a pending request for the same agent, tool and fingerprint if there is one; otherwise it
   creates the request and queues one approval message per eligible owner in the same
   transaction.
4. **Wait** (the SDK's `approval.py`). The SDK polls every 2 s and gives up at its own
   deadline, the timeout plus 10 s, measured from the create's reply. A kill ends the wait
   at once. While it waits, the stuck-run check leaves the run alone.
5. **Decide** (`decide`). A dashboard click or a Telegram tap locks the agent, then the
   request. Only owners decide. A decision at or after the deadline is refused and the
   request ends expired. Every end (decision, expiry, kill) gives each recipient's message a
   final edit without buttons.
6. **Expire.** The `approvals.expire` job ends overdue requests every 15 s, each in its own
   savepoint, skipping rows another transaction holds. A status poll that finds its own
   request overdue expires it too.

The stored preview is wiped 30 days after the decision.

## 6. Health

The `health.sweep` job (`detection/sweep.py`) runs every 30 s. Each agent or run is handled in
its own savepoint and locked with `SKIP LOCKED`: a row a check-in or a command holds is picked
up on the next pass instead of blocking the sweep, and a failure on one row never rolls back
the others. Every change is checked again under the lock, because a check-in can land
between the select and the lock.

| Check | Opens an incident when | Closes it on its own when |
| --- | --- | --- |
| Dead | An active, always-on agent that hasn't shut down cleanly has not checked in for its dead-after time (default 120 s) | Check-ins resume (an SDK agent at its next control poll; a watch-only agent when its spans resume), or the agent is no longer always-on |
| Stuck | A running run of an active, not dead agent has had no activity for its stuck-after time (default 10 min), and isn't waiting for an approval the SDK polled in the last minute | The run moves again or ends |
| Missed schedule | A scheduled agent hasn't started a run by its cron time (UTC) plus its grace period (default 5 min); a run that starts up to 1 minute early counts | A run starts. Later misses fold into the open incident, with at most one "Missed again" event per 15 minutes |

Each pass resolves before it checks, so a run that moved and stalled again gets a fresh
incident in the same pass. An incident opened since the last check-in (or the run's last
activity) covers that episode, even if an owner resolved it by hand: the sweep doesn't
reopen it until the agent comes back and goes silent again (or the run moves and stalls
again). Loop incidents ([section 3](#3-one-span)) don't close on their own.

## 7. Telegram

Telegram is the only alert channel; Slack comes later, as a second adapter behind the same
interface. The worker sends alerts with buttons and handles the buttons' taps.

```mermaid
sequenceDiagram
    autonumber
    participant P as API or worker path
    participant DB as Postgres
    participant S as Sender in the lock holder
    participant T as Telegram Bot API

    P->>DB: incident change plus outbox rows, one transaction
    P->>DB: pg_notify haltwatch_outbox, sent on commit
    DB-->>S: wake, or the 5 s idle timer
    S->>DB: claim: lock agent, incident or request, notification, then render and commit
    S->>T: send or edit, with no transaction open
    S->>DB: record: lock in the same order, save the message id or schedule a retry
```

- **One process per bot** (`telegram/runner.py`). The runner is a task in the worker. It
  takes a Postgres advisory lock on a dedicated connection, so only one worker polls and
  sends for a database. It pings that connection every 15 s with a 5 s timeout; a failed ping
  counts as a lost lock, and the runner stops and starts over. A worker without the lock
  retries every 30 s. If Telegram reports that someone else is polling the same bot (another
  Haltwatch with its own database, say), the Account page shows "Another Haltwatch is polling
  this bot".
- **The outbox** (`notify/alerts.py`). Incident changes write rows to the `notifications`
  table in the same transaction, with `pg_notify('haltwatch_outbox')`, so a rolled-back change
  sends nothing and a committed one can't lose its alert.
- **The sender** (`notify/sender.py`) works in three steps: claim a due row and render it in a
  short transaction, call Telegram with no transaction open, then record the result in a
  second short transaction. Both transactions lock the agent (`FOR KEY SHARE`), then the
  incident or approval request, then the notification row; the claim skips rows another
  transaction holds. No row lock is held across the network call
  (`test_no_row_lock_is_held_during_the_channel_call` in
  `apps/server/tests/test_notify_sender.py`). It sends at most one message per chat per
  second and 25 per second in all. A failed send is retried after 5 s, 30 s, 2 min, 10 min
  and 30 min, then marked failed. Delivery is at least once: a crash between the call and
  the record can send a message twice once the 60 s claim lapses.
- **The poller** (`telegram/poller.py`) long-polls Telegram (30 s), so no public address is
  needed. It handles link codes, button taps and unlinking, each update in its own
  transaction.
- **Taps** (`notify/actions.py`) lock agent, then incident or approval request, then
  notification, then the action token, and check everything again on the locked rows: the
  token, who tapped, whether they are still an owner, and whether the current message still
  offers that button. A tap then calls the same `issue_command` or `decide` as the
  dashboard. Kill asks for confirmation.
- **Channel-neutral.** Sending and taps go through the interface in `notify/channel.py`;
  nothing in `notify/` imports `telegram/`. The `channels.cleanup` job drops expired link
  codes and action tokens daily.

## 8. Framework adapters

Every adapter goes through one layer, the adapter kit (`adapters/_kit.py`), to the same gate
as plain Python. The kit has calls such as `open_run`, `before_model`, `record_model` and
`before_tool`; the adapter translates its framework's events into them, and their answers
back into what the framework understands. Policy lives in the gate; the kit and the adapters
decide nothing. A framework is imported only when its adapter is.

| Framework | Hook it offers | Model calls | Tool calls |
| --- | --- | --- | --- |
| Plain Python | `haltwatch.run()`, `haltwatch.model_call()`, `@haltwatch.tool` | Before each call | Before each call |
| LangChain / LangGraph | `HaltwatchMiddleware` (agent middleware wrapping model and tool calls); `HaltwatchCallbackHandler` and ToolNode wrappers for hand-built graphs | Before each call | Before each call |
| Pydantic AI | `HaltwatchCapability` (wraps the run, each model request and each tool execution) | Before each call | Before each call |
| OpenAI Agents SDK | `HaltwatchHooks` (run hooks), a tracing processor, and tool input guardrails | Before each call | Function tools before each call |
| Google ADK | `HaltwatchPlugin` (before and after run, model and tool callbacks) | Before each call | Before each call |
| CrewAI | `install()`: process-wide before and after hooks for LLM and tool calls, plus kickoff events | Before each call | Before each call |
| Claude Agent SDK | `query()` and `HaltwatchClient`, which add hook matchers for prompt submit and tool use | Between turns: when the prompt is sent and before every tool call | Before each call, built-in tools included |

The README's "Framework support" table is generated from `apps/dashboard/src/lib/frameworks.ts`,
the same list the agent page's Connection card uses, and a test keeps them equal
(`apps/dashboard/tests/lib/readme-parity.test.ts`). Its limit notes:

- **LangChain / LangGraph:** a hand-built graph with only the callback handler stops the
  run on a denied tool (the ToolNode wrappers avoid it). On resume after `interrupt()`,
  LangGraph runs that tool again, so loop rules count it twice and approval rules ask twice.
- **OpenAI Agents SDK:** hosted tools (web search, code interpreter) run on OpenAI's side and
  are not checked.
- **Google ADK:** built-in tools that run on Google's side, such as Google Search grounding,
  are not checked.
- **CrewAI:** a stop that lands at a tool takes effect at the next model call.
- **Claude Agent SDK:** the SDK reports a model call only after it happened, so one long
  reply can slightly overshoot a run budget. As a backstop, `query()` with the default
  transport sets the SDK's own `max_budget_usd` to the smaller of yours and the run budget
  left.
- **OpenTelemetry only:** watch only. Haltwatch records runs, tokens and cost; pause, kill,
  budgets and approvals need the SDK.

## 9. Failure modes

The first rule: Haltwatch must never be the reason a healthy agent crashes. The SDK raises
only its own stop exceptions on purpose (all subclasses of `HaltwatchStop`), and catches and
logs everything else. Each agent is fail-open (the default) or fail-closed, set on its page;
before the first contact, `failure_mode=` or `HALTWATCH_FAILURE_MODE` is the hint.

| What fails | Fail-open agent | Fail-closed agent |
| --- | --- | --- |
| API unreachable, slow or answering 429 or 503 | Model calls carry on within the run's lease; a run without a lease carries on. Spans wait in a queue of 10,000 (the oldest are dropped and counted when it is full) and are retried with backoff | After a first contact, once the last contact is more than 15 s old, model and tool calls raise `HaltwatchUnavailable`. Run starts are never refused |
| The lease runs out (or expires) while unreachable | Model calls raise `HaltwatchUnavailable` ("budget unknown"), the local hard cap; an unlimited lease carries on | Same |
| Approval needed while unreachable | The tool is denied (`ToolDenied`); the agent can carry on with other work | Same |
| Unreachable when the agent starts, so its rules aren't loaded | Tools run unchecked until the rules load | With the fail-closed hint, tool calls raise `HaltwatchUnavailable` until the rules load. After contact, the dashboard's mode wins: a fail-closed agent without its rules refuses tool calls |
| A missing or wrong API key | Haltwatch is off for the process: nothing is sent and nothing is checked | Same, even with the fail-closed hint |
| An internal error while checking a tool | The tool runs; after a Deny or Needs-approval rule matched, it is denied | The tool is denied |
| Postgres down | The API answers 503 ("unavailable"); the SDK backs off and treats it as unreachable, and the exporter keeps its queue | Same |
| Worker down | Leases, ingest, control and approvals keep working; health checks, lease expiry, period resets and Telegram wait until it restarts, and its due jobs run then. A status poll still expires its own overdue approval | Same |
| Telegram down | Messages are retried with backoff, then marked failed; everything is on the dashboard; approvals with no answer expire as denied | Same |
| Span flood from one key | 429 with `Retry-After` from the per-key rate limit; the SDK retries | Same |
| Old data | Daily partitions are dropped after their retention: spans 30 days, heartbeats and span contents 7 days | Same |

The SDK's own tests cover the main rows, for example
`test_unreachable_spent_lease_hits_the_local_cap` and
`test_fail_closed_refuses_once_contact_is_stale` in `packages/sdk/tests/test_sdk_gate.py`.

## 10. Deployment and operations

There are two Docker Compose stacks, running the same images. Every published port is
bound to 127.0.0.1.

| Stack | File | Postgres | API port | Agents |
| --- | --- | --- | --- | --- |
| Demo (`./demo.sh`, project `haltwatch-demo`) | `deploy/demo/compose.yaml` | Its own `postgres:18`, no port on the host | `127.0.0.1:8180` (`HALTWATCH_DEMO_PORT`) | Eight sample agents on fake models; `runaway` with `./demo.sh run video`, `support-crewai` with `./demo.sh up --all` |
| Self-hosted (project `haltwatch`) | `deploy/compose.yaml` (pulls `ghcr.io/dhruvilbpatel/haltwatch`; add `deploy/compose.build.yaml` to build from source) | Its own `postgres:18` (`COMPOSE_PROFILES=bundled-db`, the default in `.env`), or yours through `DATABASE_URL`; no port on the host | `127.0.0.1:8080` (`HALTWATCH_PORT`) | None |

Both stacks start the same way: Postgres becomes healthy, a one-shot `migrate` service
upgrades the schema and loads the bundled prices and exchange rates, and then the API and
the worker start. The demo also runs a one-shot `seed` service that creates the demo
organization, its login file and an agent key. The API's health check calls `/readyz`; the
worker's checks that its heartbeat file is under 60 s old.

| Container | Memory limit |
| --- | --- |
| Postgres | 1 GB |
| API (2 processes, `HALTWATCH_API_WORKERS`) | 512 MB |
| Worker | 256 MB |
| Each demo agent | 256 MB |

The acceptance run records each container's peak memory over the whole run (T9).

**API workers.** Compose runs 2 API processes; `haltwatch api` outside Docker runs 1 unless
`HALTWATCH_API_WORKERS` says otherwise. Per-key throughput limits are per process; the
security limits are split across the processes ([section 1](#1-the-pieces-and-where-they-run)).

**Backup and restore.** A backup is a `pg_dump` in Postgres's custom format. The acceptance
run (`backup_restore` in `scripts/acceptance/measure.py`, run by
`test_t12_backup_and_restore` in `tests/acceptance/test_nfr.py`) dumps the running demo
stack's database, restores it with `pg_restore` into an empty `postgres:18` container, and
compares `count(*)` of every table in `public` on both sides: all 91 tables matched. For the
demo stack, from the repository root:

```bash
# Back up (the stack can keep running)
docker compose -f deploy/demo/compose.yaml -p haltwatch-demo exec -T postgres \
    pg_dump -U haltwatch -d haltwatch -Fc > haltwatch.dump

# Restore into an empty database, as the acceptance run does
docker exec -i <empty postgres:18 container> \
    pg_restore -U haltwatch -d haltwatch --no-owner --exit-on-error < haltwatch.dump
```

To restore over the stack's own database, stop everything that uses it first, then recreate
the database and restore into it. These steps use the same `pg_restore` command, but the
acceptance run doesn't exercise them:

```bash
compose="docker compose -f deploy/demo/compose.yaml -p haltwatch-demo"
$compose stop api worker
$compose exec -T postgres dropdb -U haltwatch haltwatch
$compose exec -T postgres createdb -U haltwatch haltwatch
$compose exec -T postgres pg_restore -U haltwatch -d haltwatch --no-owner --exit-on-error \
    < haltwatch.dump
$compose start api worker
```

For the self-hosted stack, run the same commands from the folder with its `compose.yaml` and
`.env`, with `compose="docker compose"`: the services have the same names (`postgres`, `api`,
`worker`). With your own Postgres, run `pg_dump` and `pg_restore` against that server.

**What isn't there:**

- **No reverse proxy and no HTTPS.** The API's port is published on 127.0.0.1 only. To expose it, put a
  proxy in front and set `HALTWATCH_TRUSTED_PROXIES`, so sign-in limits and the audit log see
  the real client address.
- **One machine.** Haltwatch runs as one Compose stack. Running the API on several machines
  hasn't been built or tested; the live-update hub and the rate limiters live in each
  process.
- **No scheduled backups.** The commands above are run by hand.
- **One alert channel.** Telegram only, over long polling; Slack comes later.
