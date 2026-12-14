# Core concepts

The words the rest of these docs use, and how the pieces fit.

## The pieces

```mermaid
flowchart LR
    subgraph agent["Your agent's process"]
        code["Agent code"] --> sdk["Haltwatch SDK"]
    end
    otel["Agent with OpenTelemetry only"]
    sdk -- "check-in every 5 s, budget leases" --> hw["Haltwatch API"]
    sdk -- "spans: model and tool calls" --> hw
    otel -- "spans" --> hw
    hw --- pg[("Postgres")]
    worker["Worker"] --- pg
    worker -- "alerts with buttons" --> tg["Telegram"]
    browser["Dashboard in your browser"] <--> hw
```

| Piece | What it does |
| --- | --- |
| **SDK** | Lives inside your agent. Checks runs, model calls and tool calls before they run, holds a budget lease per run, checks in every 5 seconds, and sends what happened in the background. It never raises its own errors into your agent. |
| **API** | Receives check-ins, lease requests and spans; serves the dashboard. |
| **Worker** | Looks for dead agents, stuck runs and missed schedules, and sends Telegram alerts. |
| **Postgres** | The only datastore. |

## Organizations and workspaces

An **organization** holds people and one or more **workspaces** (for example *Production* and
*Staging*). Agents, budgets, API keys and incidents belong to a workspace. Each workspace has
its own currency for budgets.

An **API key** (`hwk_...`) belongs to one workspace. Every agent that uses the key appears in
that workspace. Keys are stored hashed and shown once, when you create them.

## Agents

An **agent** is one `haltwatch.init(agent="name")`: one name, in one process. Every process
that calls `init()` with the same name and key reports as the same agent.

- One process is one Haltwatch agent. Calling `init()` again replaces the first.
- A framework's sub-agents (handoffs, sub-graphs) appear as labels on their spans in the run
  timeline, not as separate agents.
- An agent's **lifecycle** is *always-on* (it should check in all the time), *scheduled*
  (a cron schedule, in UTC) or *on demand*. Health checks use it.

## Runs, model calls and tool calls

A **run** is one piece of work: a request handled, a job done, a cron tick. Open one with
`with haltwatch.run():` or let a framework adapter do it (one `invoke`, one `kickoff`, one
`Runner.run`). Inside a run:

- a **model call** is one call to an LLM, with its tokens and cost;
- a **tool call** is one call to a function the agent uses.

Each one is a span in the run's timeline. A model call outside any run is a run of its own.

## Leases

Checking a budget over the network before every model call would be slow. Instead the server
gives each run a **lease**: a small slice of what is left of the budget (10% of what is left,
at least 1% of the limit). The SDK checks calls against the lease in memory, in about 1.5 µs,
and asks for a new lease when it runs out, is 4 minutes old, or the run uses a new model.
Real spend is settled later from the spans, so budgets stay exact.

## Control state

Every 5 seconds the SDK checks in. The reply carries the agent's **control state**: active,
paused or killed, its tool rules, and its failure mode. That is why a pause, a kill or a rule
change takes effect within a few seconds.

## Incidents

When something goes wrong Haltwatch opens an **incident**: a budget stop, a dead agent, a
stuck run, a missed schedule or a tool loop. Incidents appear on the **Incidents** page and,
if you link Telegram, arrive as alerts with buttons.

## Failure mode

Each agent is **fail-open** (the default) or **fail-closed**. It decides what happens when
Haltwatch can't be reached: carry on within the allowance already held, or refuse calls.
See [Failure modes](../guides/failure-modes.md).

## What Haltwatch stores

Names, tokens, cost, timing and status. Known prompt and output attributes are removed from
spans when they arrive, so the content of those attributes is not kept.
