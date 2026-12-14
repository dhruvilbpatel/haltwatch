---
hide:
  - navigation
---

# Haltwatch

**Budgets, health checks and approvals for AI agents, whatever they're built with.**

Haltwatch sits between your agents and their spend. It stops a run before it passes its
budget, notices when an agent dies or loops, and asks a person before a risky tool runs. It is
self-hosted: one Docker Compose file, with Postgres included.

[Get started in 5 minutes](getting-started/quickstart.md){ .md-button .md-button--primary }
[Try the demo](getting-started/demo.md){ .md-button }
[Connect your framework](integrate/frameworks/index.md){ .md-button }

```bash
pip install haltwatch
```

![The agents list in the Haltwatch dashboard](assets/images/agents.png)

## Why Haltwatch

An agent that loops on a paid model, or waits forever on a dead tool, costs money before
anyone looks at a dashboard. Most tools tell you afterwards. Haltwatch checks **before** each
model and tool call, so the limit holds.

<div class="grid cards" markdown>

-   :material-cash-lock:{ .lg .middle } **Hard budgets**

    ---

    Per run, day or month, for a workspace or a single agent. A run budget stops that run; a
    day or month budget pauses or kills the agent.

    [:octicons-arrow-right-24: Budgets](guides/budgets.md)

-   :material-heart-pulse:{ .lg .middle } **Health checks**

    ---

    Dead agents, stuck runs, missed schedules and tool loops open an incident.

    [:octicons-arrow-right-24: Health checks](guides/health-checks.md)

-   :material-account-check:{ .lg .middle } **Human approval**

    ---

    Mark a tool *Needs approval*; the call waits for a yes on Telegram or in the dashboard,
    and no answer means no.

    [:octicons-arrow-right-24: Tool rules and approvals](guides/tool-rules.md)

-   :material-pause-octagon:{ .lg .middle } **Pause, resume, kill**

    ---

    From the dashboard or a Telegram button. Takes effect within seconds.

    [:octicons-arrow-right-24: Control](guides/control.md)

-   :material-puzzle:{ .lg .middle } **Six frameworks and plain Python**

    ---

    LangChain/LangGraph, Pydantic AI, OpenAI Agents SDK, Google ADK, CrewAI and the Claude
    Agent SDK, or watch-only through OpenTelemetry.

    [:octicons-arrow-right-24: Frameworks](integrate/frameworks/index.md)

-   :material-feather:{ .lg .middle } **Light on your agent**

    ---

    The SDK never raises its own errors into your agent, and most checks run against a local
    allowance (p95 1.5 µs), not over the network.

    [:octicons-arrow-right-24: How it works](getting-started/concepts.md)

</div>

## Integrate in three lines

```python
import haltwatch

haltwatch.init(agent="invoice-bot")  # reads HALTWATCH_URL and HALTWATCH_API_KEY


@haltwatch.tool
def search(query: str) -> list[str]: ...


with haltwatch.run(trigger="cron"):
    with haltwatch.model_call(provider="openai", model="gpt-4o") as call:
        call.record(client.chat.completions.create(...))
    search("unpaid invoices")
```

The agent shows up on the dashboard with its run, tokens and cost.
[Follow the quickstart](getting-started/quickstart.md) for the full path, from an empty
machine to a guarded agent.

## Where to go next

| I want to… | Read |
| --- | --- |
| See it working without writing code | [Try the demo](getting-started/demo.md) |
| Run Haltwatch on my own server | [Install with Docker](self-hosting/docker.md) |
| Connect a plain Python agent | [Python SDK](integrate/python-sdk.md) |
| Connect a LangGraph, CrewAI, ADK… agent | [Frameworks](integrate/frameworks/index.md) |
| Only watch, without changing my agent | [OpenTelemetry only](integrate/opentelemetry.md) |
| Look up a function or exception | [SDK API reference](reference/sdk.md) |
| Know what it can't do yet | [Limits](reference/limits.md) |

!!! note "Status: pre-1.0"
    Haltwatch 0.1.0 is the first public release. The SDK's public API (everything in
    `haltwatch.__all__` and the adapter classes) is what these pages document; internal
    modules may change between versions.
