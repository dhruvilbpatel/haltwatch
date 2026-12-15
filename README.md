<div align="center">

# Haltwatch

**Budgets, health checks and approvals for AI agents, whatever they're built with.**

![Haltwatch catching a loop, stopping a run at its budget and waiting for approval](assets/readme/demo.gif)

Haltwatch sits between your agents and their spend. It stops a run before it passes its
budget, notices when an agent dies or loops, and asks a person before a risky tool runs.
Self-hosted: one Docker Compose file, with Postgres included.

[![CI](https://github.com/dhruvilbpatel/haltwatch/actions/workflows/ci.yml/badge.svg)](https://github.com/dhruvilbpatel/haltwatch/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-dhruvilbpatel.github.io%2Fhaltwatch-blue)](https://dhruvilbpatel.github.io/haltwatch/)
[![PyPI](https://img.shields.io/pypi/v/haltwatch)](https://pypi.org/project/haltwatch/)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-green)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB)
![Status](https://img.shields.io/badge/status-pre--1.0-orange)

**[▶ Watch the launch video](https://www.youtube.com/watch?v=QMqWI3kG0wg)** ·
**[Documentation](https://dhruvilbpatel.github.io/haltwatch/)** ·
[Try the demo](#try-the-demo) ·
[Self-host](#self-host-with-docker) ·
[Connect an agent](#connect-an-agent) ·
[Frameworks](#framework-support) ·
[Security](#security-notes)

</div>

![The agents list](assets/readme/agents.png)

> **📖 Full documentation: [dhruvilbpatel.github.io/haltwatch](https://dhruvilbpatel.github.io/haltwatch/)**
>
> Quickstart, a guide for each framework, self-hosting, and the SDK API reference.

## Why Haltwatch

An agent that loops on a paid model, or waits forever on a dead tool, costs money before
anyone looks at a dashboard. Most tools tell you afterwards. Haltwatch checks **before** each
model and tool call, so the limit holds.

- **Hard budgets.** Per run, day or month, for a workspace or a single agent. A run budget
  stops that run; a day or month budget pauses or kills the agent.
- **Health checks.** Dead agents, stuck runs, missed schedules and tool loops open an incident.
- **Human approval.** Mark a tool *Needs approval*; the call waits for a yes on Telegram or in
  the dashboard, and no answer means no.
- **Pause, resume, kill.** From the dashboard or a Telegram button. Takes effect within seconds.
- **Six frameworks and plain Python,** or watch-only through OpenTelemetry.
- **Light on your agent.** The SDK never raises its own errors into your agent, and most checks
  run against a local allowance (p95 1.5 µs), not over the network.

## Contents

This README is the short version. The [documentation](https://dhruvilbpatel.github.io/haltwatch/) has the full guides.

- [Try the demo](#try-the-demo)
- [Self-host with Docker](#self-host-with-docker)
- [Connect an agent](#connect-an-agent)
- [How it works](#how-it-works)
- [Framework support](#framework-support)
- [Budgets and control](#budgets-and-control)
- [Health checks](#health-checks)
- [Tool rules and approvals](#tool-rules-and-approvals)
- [Configuration](#configuration)
- [Limits](#limits)
- [Security notes](#security-notes)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [Licence](#licence)

## Try the demo

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/getting-started/demo/)

Eight sample agents on fake models (no API keys, no cost) run against a local Haltwatch, so
you can see loops, budget stops, approvals and dead agents within a few minutes. The dashboard
lists 11: a scheduled agent that never runs (it shows a missed schedule), and two that start
only on demand. You need Docker with Compose 2.24 or newer, and git.

```bash
git clone https://github.com/dhruvilbpatel/haltwatch.git
cd haltwatch
./demo.sh up
```

Open <http://127.0.0.1:8180> and sign in with the email and password in
`deploy/demo/demo-login.txt` (`./demo.sh login` shows where it is). Runs show within a
minute; a loop, a budget stop, an approval and a dead agent within about 3 minutes.

`./demo.sh down` stops it and keeps its data, `./demo.sh reset` starts over, and
`./demo.sh run loop` (or `dead`, `stuck`, `budget`, `approval`, `video`) replays a scenario.
`./demo.sh up` downloads the published images; `./demo.sh up --build` builds them from your
checkout instead.

Without a POSIX shell (Windows PowerShell, for example), run the same with Compose. Start the
server first and wait for it, then the agents (some agents run once and exit, which `--wait`
would count as a failure):

```powershell
docker compose -f deploy/demo/compose.yaml -p haltwatch-demo pull
docker compose -f deploy/demo/compose.yaml -p haltwatch-demo up -d --wait postgres migrate seed api worker
docker compose -f deploy/demo/compose.yaml -p haltwatch-demo up -d
docker compose -f deploy/demo/compose.yaml -p haltwatch-demo cp seed:/demo-secrets/login.txt deploy/demo/demo-login.txt
```

A run that its budget stopped, with its timeline of model and tool calls:

![A run stopped by its run budget](assets/readme/run-budget-stop.png)

A tool call waiting for a person to approve it:

![An approval waiting for an answer](assets/readme/approval.png)

## Self-host with Docker

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/self-hosting/docker/)

Haltwatch runs as three containers from one image (`ghcr.io/dhruvilbpatel/haltwatch`, for
linux/amd64 and linux/arm64): a one-shot `migrate`, the `api` (which also serves the
dashboard) and a background `worker`, plus Postgres 18 unless you bring your own. It needs
Docker with Compose 2.24 or newer.

**1. Get the two files** into an empty folder:

```bash
mkdir haltwatch && cd haltwatch
curl -fsSLO https://raw.githubusercontent.com/dhruvilbpatel/haltwatch/master/deploy/compose.yaml
curl -fsSL -o .env https://raw.githubusercontent.com/dhruvilbpatel/haltwatch/master/deploy/.env.example
```

**2. Fill in `.env`.** The only required value is `POSTGRES_PASSWORD`; generate one with
`openssl rand -hex 24`. Every other setting is documented in the file.

**3. Start it:**

```bash
docker compose up -d --wait
```

**4. Create your organization,** its owner and the first workspace (it asks for the owner's
password):

```bash
docker compose run --rm api haltwatch create-org --name "Acme" --owner-email you@example.com --workspace Production
```

Open <http://localhost:8080>, sign in, and create an API key under **Settings → API keys**.

**HTTPS.** The API binds to `127.0.0.1` only. To reach it from other machines, put a reverse
proxy (Caddy, nginx, Traefik) in front of `127.0.0.1:8080`, then set
`HALTWATCH_COOKIE_SECURE=true`, `HALTWATCH_PUBLIC_URL=https://haltwatch.example.com` and
`HALTWATCH_TRUSTED_PROXIES` to the proxy's address.

**Your own Postgres.** Remove `COMPOSE_PROFILES=bundled-db` from `.env` and set
`DATABASE_URL` to a Postgres 18 or newer database whose role owns it. Set `POSTGRES_PASSWORD`
to any value: Compose still checks it.

**Upgrade.** Set `HALTWATCH_VERSION` to the new release (or keep `latest`), then
`docker compose pull && docker compose up -d --wait`. The `migrate` service upgrades the
schema before the API starts.

**Back up and restore** the bundled database (from bash or zsh; Windows PowerShell 5.1
re-encodes binary output, so dump inside the container and `docker compose cp` the file out):

```bash
docker compose exec -T postgres pg_dump -U haltwatch -d haltwatch -Fc > haltwatch.dump
docker compose stop api worker
docker compose exec -T postgres pg_restore -U haltwatch -d haltwatch --clean --if-exists --no-owner < haltwatch.dump
docker compose start api worker
```

To build the image from source instead, from a clone:
`docker compose -f deploy/compose.yaml -f deploy/compose.build.yaml up -d --build --wait`
(with `deploy/.env`).

## Connect an agent

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/getting-started/quickstart/)

Create an API key for a workspace in the dashboard (**Settings → API keys**), then connect
the agent in one of the two ways below.

Haltwatch stores what happened (names, tokens, cost, timing, status). Known prompt and output
attributes are removed from spans when they arrive.

### With the Python SDK

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/integrate/python-sdk/)

Install the SDK (Python 3.12 or newer; its only dependency is `httpx`):

```bash
pip install haltwatch          # or: uv add haltwatch
```

Point it at your Haltwatch and give it the key:

```bash
export HALTWATCH_URL=http://localhost:8080
export HALTWATCH_API_KEY=hwk_...
```

```python
import haltwatch

haltwatch.init(agent="invoice-bot")


@haltwatch.tool
def search(query: str) -> list[str]: ...


with haltwatch.run(trigger="cron"):
    with haltwatch.model_call(provider="openai", model="gpt-4o") as call:
        call.record(client.chat.completions.create(...))
    search("unpaid invoices")
```

The agent shows up on the dashboard with its run, tokens and cost. Using a framework? Pick
its [recipe](#recipes): each is a few lines.

An agent running in a container on the same host can't reach `127.0.0.1:8080`: attach it to
the stack's network (`haltwatch_default`) and use `HALTWATCH_URL=http://api:8080`.

The SDK never raises its own errors into your agent; without `HALTWATCH_API_KEY` it does
nothing. If it can't reach `HALTWATCH_URL` it logs one warning naming the address and keeps
retrying in the background. A missing or wrong API key turns Haltwatch off entirely: tools run
unchecked even with `failure_mode="fail_closed"` (or `HALTWATCH_FAILURE_MODE`). New threads
don't inherit the current run: start them with `contextvars.copy_context().run(...)` to keep
their calls inside it.

Limitations: generator functions are not traced, and in multiprocessing children call
`haltwatch.flush()` before the worker exits (`atexit` doesn't run on `os._exit`).

### With OpenTelemetry only

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/integrate/opentelemetry/)

Any exporter that speaks OTLP/HTTP works, with GenAI semantic-convention attributes:

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://localhost:8080/v1/traces
export OTEL_EXPORTER_OTLP_TRACES_HEADERS="Authorization=Bearer hwk_..."
export OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf
```

The agent is named after `gen_ai.agent.name` or `service.name`. Pydantic AI sets
`gen_ai.agent.name` on spans, not on the resource, so set `OTEL_SERVICE_NAME` to name the
agent. Each trace becomes a run. Haltwatch records these agents' runs, tokens and cost, but
can't pause them, stop them or ask for approvals: that needs the SDK.

## How it works

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/project/architecture/)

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

The SDK sits inside your agent and checks model and tool calls before they run (the Claude
Agent SDK's model calls are checked between turns; see [Limits](#limits)). It holds a small
budget allowance (a *lease*) per run, so most checks need no network call, and it checks in
with Haltwatch every 5 seconds to pick up pauses, kills and tool rules. In the background it
sends what happened (names, tokens, timing); Haltwatch removes known prompt and output
attributes, prices the calls and stores them. The worker looks for dead agents, stuck runs and
missed schedules, and sends Telegram alerts. The dashboard is served by the API.
[ARCHITECTURE.md](ARCHITECTURE.md) covers the design in depth.

## Framework support

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/integrate/frameworks/)

Every adapter goes through the same SDK gate as plain Python: pause, resume and kill, budget
leases, tool rules, approvals, loop fingerprints and the failure mode. Where a framework
can't block something, the table says so; the agent page's **Connection** card shows the same
limits for each agent.

<!-- framework-support:start -->
| Framework | Tested versions | Install | Model calls | Tool calls | Approvals | Limits |
| --- | --- | --- | --- | --- | --- | --- |
| Plain Python | — | `haltwatch` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | — |
| LangChain / LangGraph | langchain 1.4.6, langgraph 1.2.16 | `haltwatch[langchain]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | Hand-built graphs with only the callback handler: a denied tool stops the run |
| Pydantic AI | pydantic-ai-slim 2.57.0 | `haltwatch[pydantic-ai]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | — |
| OpenAI Agents SDK | openai-agents 0.24.0 | `haltwatch[openai-agents]` | ✓ Checked before each call | ✓ Function tools checked before each call | ✓ Telegram and dashboard | Hosted tools (web search, code interpreter) are not checked |
| Google ADK | 2.12.0 | `haltwatch[google-adk]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | Built-in tools that run on Google's side, such as Google Search grounding, are not checked. |
| CrewAI | 1.15.28 | `haltwatch[crewai]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | A stop that lands at a tool takes effect at the next model call. |
| Claude Agent SDK | 0.2.168 | `haltwatch[claude-agent]` | ! Checked between turns; query() is also capped by the SDK's budget limit | ✓ Checked before each call, including built-in tools | ✓ Telegram and dashboard | One long reply can slightly overshoot a run budget before the SDK's cap stops it. |
| OpenTelemetry only | — | — | ✗ Watch only | ✗ Watch only | ✗ Not available | Haltwatch records runs, tokens and cost; pause, kill, budgets and approvals need the SDK |
<!-- framework-support:end -->

Extras only add a minimum framework version; the adapters import their framework only when
you import them, and `import haltwatch` works with none installed. Install one with
`pip install "haltwatch[langchain]"` (or `langgraph`, the same thing, `pydantic-ai`,
`openai-agents`, `google-adk`, `crewai`, `claude-agent`).

In every framework a **denied tool** (a Deny rule, a Deny decision, an expired approval)
doesn't run: the model gets the reason as the tool's result and the run carries on. The one
exception is a hand-built LangGraph graph with only the callback handler, where a denied tool
stops the run (see below for the ToolNode wrappers that avoid it). A kill, an
exhausted budget, a pause past `pause_timeout` and a fail-closed refusal **stop the run**.
Some frameworks wrap our exceptions; `haltwatch.stopped_by(error)` finds the `HaltwatchStop`
inside:

```python
try:
    result = await Runner.run(agent, "...", hooks=HaltwatchHooks())
except Exception as error:
    stop = haltwatch.stopped_by(error)
    if stop is None:
        raise
    print(f"stopped: {stop}")
```

Approvers see a redacted preview of the tool's arguments; give a tool a one-line summary, or
share nothing, with `summaries` on any adapter:
`summaries={"send_email": lambda to, subject, **_: f"Email to {to}: {subject}", "charge_card": False}`.

One `haltwatch.init()` is one Haltwatch agent: a framework's sub-agents (handoffs, sub-graphs)
appear as labels on their spans in the run timeline.

### Recipes

Open your framework for the integration code, its caveats and what a stop looks like.

<details>
<summary><b>LangChain or LangGraph</b></summary>

```python
import haltwatch
from langchain.agents import create_agent
from haltwatch.adapters.langchain import HaltwatchMiddleware

haltwatch.init(agent="support-bot")
agent = create_agent(model, tools, middleware=[HaltwatchMiddleware()])  # list it first
agent.invoke({"messages": [{"role": "user", "content": "Where is order A1?"}]})
```

For a hand-built LangGraph graph, pass `HaltwatchCallbackHandler()` in
`config={"callbacks": [...]}` and build its tool node with
`ToolNode(tools, wrap_tool_call=haltwatch_tool_wrapper(), awrap_tool_call=haltwatch_atool_wrapper())`
so a denied tool answers the model instead of stopping the run. Use the middleware or the
handler, not both.

An `interrupt()` inside a tool isn't a failure. With the middleware, the invocation and its
`Command(resume=...)` on the same thread are one run; with only the callback handler, the
resume is a run of its own. On resume, LangGraph runs the tool that called `interrupt()` again
from the top, so loop rules count that tool twice and an approval rule asks twice.

</details>

<details>
<summary><b>Pydantic AI</b></summary>

```python
import haltwatch
from pydantic_ai import Agent
from haltwatch.adapters.pydantic_ai import HaltwatchCapability

haltwatch.init(agent="support-bot")
agent = Agent("openai:gpt-4o-mini", capabilities=[HaltwatchCapability()])
result = agent.run_sync("Where is order A1?")
```

Don't also point Pydantic AI's own OpenTelemetry at Haltwatch: every call would appear twice.

</details>

<details>
<summary><b>the OpenAI Agents SDK</b></summary>

```python
import asyncio

import haltwatch
from agents import Agent, Runner
from haltwatch.adapters.openai_agents import HaltwatchHooks

haltwatch.init(agent="support-bot")
agent = Agent(name="support", instructions="Answer order questions.", model="gpt-4o-mini")


async def main() -> None:
    result = await Runner.run(agent, "Where is order A1?", hooks=HaltwatchHooks())
    print(result.final_output)


asyncio.run(main())
```

Runs follow OpenAI's traces: one OpenAI trace is one Haltwatch run. Runner.run calls under one
outer `with trace(...)` are one Haltwatch run, so concurrent calls inside a shared `trace()`
merge into one run. With tracing turned off, create one `HaltwatchHooks()` per `Runner.run`.
If you set your own tracing processors, do it before creating `HaltwatchHooks()`: a later
`set_trace_processors()` replaces the list and removes Haltwatch's processor.

</details>

<details>
<summary><b>Google ADK</b></summary>

```python
import asyncio

import haltwatch
from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from haltwatch.adapters.google_adk import HaltwatchPlugin

haltwatch.init(agent="support-bot")
agent = LlmAgent(name="support", model="gemini-2.5-flash", instruction="Answer order questions.")
app = App(name="support", root_agent=agent, plugins=[HaltwatchPlugin()])
runner = Runner(app=app, session_service=InMemorySessionService())


async def main() -> None:
    session = await runner.session_service.create_session(app_name="support", user_id="u1")
    message = types.Content(role="user", parts=[types.Part(text="Where is order A1?")])
    try:
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=message
        ):
            if event.is_final_response() and event.content and event.content.parts:
                print(event.content.parts[0].text)
    except RuntimeError as err:
        stop = haltwatch.stopped_by(err)  # ADK wraps our stop in a RuntimeError
        if stop is None:
            raise
        print(f"stopped: {stop}")


asyncio.run(main())
```

Set `GOOGLE_API_KEY` (add it to `.env` in your editor). The plugin covers every agent the
runner drives, sub-agents included. `Runner(..., plugins=[...])` still works, but ADK 2.12
deprecates it. One `run_async` is one run. Built-in tools that run on Google's side, such as
Google Search grounding, are not checked.

</details>

<details>
<summary><b>CrewAI</b></summary>

```python
import haltwatch
from crewai import Agent, Crew, Task
from crewai.hooks import HookAborted
from haltwatch.adapters.crewai import install

haltwatch.init(agent="support-bot")
install()  # once, at startup

analyst = Agent(
    role="Support analyst",
    goal="Answer order questions",
    backstory="You know the order system.",
    llm="gpt-4o-mini",
)
task = Task(description="Where is order A1?", expected_output="A short answer", agent=analyst)
crew = Crew(agents=[analyst], tasks=[task])

try:
    print(crew.kickoff())
except HookAborted as err:
    stop = haltwatch.stopped_by(err)  # our stop is the error's __cause__
    if stop is None:
        raise
    print(f"stopped: {stop}")
```

Set `OPENAI_API_KEY` for the model above (add it to `.env` in your editor). One `kickoff()` is
one run.

- **Size.** CrewAI is about 770 MB installed, so give it its own environment.
- **Conflicts.** It can't share an environment with the OpenAI Agents SDK or with the
  Haltwatch server, so run your agent in its own environment (the same goes for Google ADK
  and the server).
- **Process-wide.** CrewAI's hooks apply to the whole process, so call `install()` once at
  startup. Calling it again only replaces `summaries`.
- **Telemetry.** Turn off CrewAI's own telemetry with `CREWAI_DISABLE_TELEMETRY=true`.
- **Stops at a tool.** A stop that lands at a tool skips it, and takes effect at the next
  model call.
- **Failing tools.** A failing tool's span has no error type, because CrewAI turns the
  exception into text before Haltwatch sees it.

</details>

<details>
<summary><b>the Claude Agent SDK</b></summary>

```python
import asyncio

import haltwatch
from claude_agent_sdk import ClaudeAgentOptions
from haltwatch.adapters.claude_agent import query

haltwatch.init(agent="support-bot")


async def main() -> None:
    try:
        async for message in query(
            prompt="Where is order A1?",
            options=ClaudeAgentOptions(allowed_tools=["Read"], max_turns=5),
        ):
            print(message)
    except haltwatch.HaltwatchStop as stop:  # our exceptions come out directly
        print(f"stopped: {stop}")


asyncio.run(main())
```

Set `ANTHROPIC_API_KEY` (add it to `.env` in your editor). For a long-lived session use
`HaltwatchClient` from the same module instead of `ClaudeSDKClient`.

- **Size.** The SDK bundles a Claude Code CLI of about 270 MB.
- **Between turns.** The SDK reports a model call only after it happens, so Haltwatch checks
  when the prompt is sent and before every tool call, built-in tools included. A kill, a
  pause, a spent budget or a fail-closed refusal stops the session there.
- **Budget backstop.** `query()` with the default transport also sets the SDK's
  `max_budget_usd` to the smaller of yours and the run budget left, so one long reply can
  slightly overshoot a run budget before the cap stops it (you get `BudgetExceeded`).
  `HaltwatchClient` and `query(transport=...)` are checked between turns only; there your
  own `max_budget_usd` stands.
- **Your hooks.** Haltwatch adds its hook matchers next to yours. Yours still run, and the
  most restrictive answer applies.

</details>

## Budgets and control

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/guides/budgets/)

Set budgets per run, day or month, for a whole workspace or one agent, on the **Budgets** page.
Haltwatch checks them before each model call:

- The SDK holds a small allowance (a *lease*) per run and checks calls against it locally.
  It asks Haltwatch for more when it runs out. Real spend is settled from the traces.
- A **run budget** that runs out stops that run only (or only alerts you, if you choose).
  The agent stays active, and its next run goes ahead.
- A **day or month budget** that runs out pauses the agent, kills it or only alerts you, as
  you choose.
- Each budget stop opens an incident on the **Incidents** page that names the budget and
  says how much was spent against it.
- Budget pauses end on their own when the next day or month starts. Pauses you send by hand,
  and kills, wait for you.

Pause, resume and kill any SDK agent from its page. A pause or kill reaches the agent at its
next check-in with Haltwatch (every 5 seconds), so it takes effect within a few seconds. In
the agent:

| What happens | What the agent sees |
| --- | --- |
| Paused | The next `model_call` or `tool` waits until you resume (it then carries on) or kill. `init(on_pause="raise")` raises `haltwatch.AgentPaused` instead; `pause_timeout` (default 30 minutes) bounds the wait |
| Killed | The next call raises `haltwatch.AgentKilled`; the run ends as stopped |
| A run budget runs out | The next model call raises `haltwatch.BudgetExceeded`; the run ends as stopped |
| Haltwatch is unreachable | Fail open (default): carry on within the allowance already held. Fail closed: calls raise `haltwatch.HaltwatchUnavailable`. Set this per agent on its page |

All four exceptions subclass `haltwatch.HaltwatchStop`; catch it to end your agent's work cleanly.
Agents connected only through OpenTelemetry are watch-only: their budgets alert, and they can't
be paused.
A missing or wrong API key turns all of this off; see "When Haltwatch is down as the agent
starts" under [Tool rules and approvals](#tool-rules-and-approvals).

Budgets use the workspace currency. Costs arrive in USD and are converted with daily ECB rates
(override them in **Settings → Control**).

How fast a lease comes back is under [Limits](#limits).

## Health checks

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/guides/health-checks/)

Haltwatch watches every agent and opens an incident when something looks wrong:

- **Dead:** an always-on agent stops checking in for longer than its dead-after time
  (default 120 seconds). The SDK checks in every 5 seconds. A clean shutdown (including
  Ctrl+C) shows the agent as *stopped* instead, with no incident. SIGTERM (a deploy or
  a process stop) counts as a clean shutdown too, unless your code installs its own handler.
  The check runs every 30 seconds, so the incident opens shortly after the dead-after time.
- **Stuck:** a run makes no progress for its stuck-after time (default 10 minutes). Runs of
  paused agents are skipped.
- **Missed schedule:** a scheduled agent doesn't start a run within its grace period after a
  cron time (UTC).
- **Loop:** a run calls the same tool with the same input too many times (default 5).
  Haltwatch pauses SDK agents; watch-only agents get an incident only. Resume from the
  agent's page or the incident.

Set an agent's lifecycle, schedule and thresholds on its page under **Health checks**, and
the workspace defaults under **Settings → Control → Health defaults**. Dead, stuck and
missed-schedule incidents resolve on their own when the problem clears; loop incidents
stay open until you resolve them.

### Telegram alerts

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/guides/telegram/)

Haltwatch sends each workspace owner an alert on Telegram when an incident opens, with buttons
that act on the agent: Resume and Kill when a budget or a loop paused it, Pause on budget
alerts, Kill on a stuck run, and Acknowledge. Kill asks for confirmation. Messages are edited
as the incident changes, and a reply arrives when it recovers or someone else acts.

1. Create a bot with [@BotFather](https://t.me/BotFather), put its token in
   `HALTWATCH_TELEGRAM_BOT_TOKEN` in `.env`, and run `docker compose up -d --wait` again. Only
   one Haltwatch server may use a bot token.
2. In the dashboard, open **Account → Link Telegram**, then scan the QR code or open the link
   and press Start.
3. Choose which incident types reach you under **Alert preferences**.

## Tool rules and approvals

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/guides/tool-rules/)

Give each SDK agent tool rules on its page under **Tool rules**: **Allow**, **Deny** or
**Needs approval**, for a tool name or a pattern such as `send_*`. A call that needs approval
waits until a workspace owner approves or denies it on Telegram or on the dashboard's
**Approvals** page; no answer within the rule's timeout (1–60 minutes, default 10) means deny.

The most specific rule wins (an exact name, then the pattern with the most letters); tools no
rule matches run as before. Rule changes reach a running agent within about 5 seconds.

To try it, give any tool a rule on your agent's page, run the agent, then approve or deny the waiting call from Telegram or the **Approvals** page. Approve and the tool runs; deny and the agent gets the reason.

In the SDK:

```python
@haltwatch.tool(summary=lambda to, subject, **_: f"Email to {to}: {subject}")
def send_email(to: str, subject: str, body: str) -> str: ...


@haltwatch.tool(summary=False)  # the approver sees no arguments at all
def rotate_keys(vault: str) -> None: ...


try:
    send_email("client@acme.com", "Invoice overdue", body)
except haltwatch.ToolDenied as exc:  # a deny rule, a denial or no answer in time
    log.info("not sent: %s", exc)
```

`haltwatch.ToolDenied` subclasses `haltwatch.HaltwatchStop`, so catch it first if you catch both.
A denial refuses only that call: the agent isn't paused or killed, and if you catch it inside
the run, the run carries on. If Haltwatch can't be reached while a call needs approval, the
call is denied.

Two identical calls (same agent, tool and arguments) waiting at the same moment share one
approval, and an agent restarted while it waits picks up the same request instead of asking
twice.

**Privacy.** By default the approver sees a redacted preview of the arguments built by the
SDK: values of secret-looking keys (`password`, `token`, `api_key`, …) are masked at any depth
and values are capped (about 1 KB in all). `summary=` replaces the preview with your own text;
`summary=False` sends none. The stored preview is wiped 30 days after the decision.

**When Haltwatch is down as the agent starts.** The SDK learns an agent's rules, and whether it
is fail-open or fail-closed, from Haltwatch. If Haltwatch can't be reached when an agent starts,
its tools run unchecked until it loads its rules, unless you tell the agent it is fail-closed:
`haltwatch.init(..., failure_mode="fail_closed")` or `HALTWATCH_FAILURE_MODE=fail_closed`. Then
it refuses tool calls with `haltwatch.HaltwatchUnavailable` until the rules load. Model calls
and runs carry on as before. Once the agent reaches Haltwatch, the failure mode set on the
dashboard wins: a fail-closed agent that couldn't load its rules yet refuses tool calls, and
it refuses model and tool calls once contact has been lost for 15 seconds.

A missing or wrong API key turns Haltwatch off for that process: the SDK sends nothing and checks nothing, so tools run even with `failure_mode="fail_closed"`. The fail-closed hint only covers "Haltwatch is unreachable" and "rules not loaded yet".
An invalid `failure_mode=` value (anything but `fail_open` or `fail_closed`) logs a warning,
and the SDK uses `HALTWATCH_FAILURE_MODE` instead.

## Configuration

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/self-hosting/configuration/)

**The server** reads its settings from `.env` next to `compose.yaml`;
[`deploy/.env.example`](deploy/.env.example) lists and explains every one.

**The SDK** reads these from the agent's environment, or from the arguments of
`haltwatch.init()`.

| Variable | Purpose |
| --- | --- |
| `HALTWATCH_URL` | Your Haltwatch's address. Default `http://localhost:8080` |
| `HALTWATCH_API_KEY` | A workspace API key (`hwk_...`). Without it the SDK does nothing |
| `HALTWATCH_FAILURE_MODE` | `fail_open` (default) or `fail_closed` when Haltwatch is unreachable |

## Limits

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/reference/limits/)

What Haltwatch can't do yet, or does differently from what you might expect:

- **Claude Agent SDK budgets are checked between turns.** The SDK reports a model call only
  after it happens, so one long reply can go a little over a run budget before Haltwatch
  stops the next turn.
- **The SDK's own budget cap backs this up only with `query()`.** With `HaltwatchClient` or
  `query(transport=...)` there is no cap; the between-turn checks still apply.
- **Agents connected only through OpenTelemetry are watch only.** Haltwatch records their
  runs, tokens and cost, but can't pause them, stop them or ask for approvals.
- **One Haltwatch agent per process.** Calling `haltwatch.init()` again replaces the first
  agent.
- **Fail open is the default.** If Haltwatch can't be reached, agents carry on within the
  allowance they already hold. A missing or wrong API key turns Haltwatch off for that
  process, even for a fail-closed agent.
- **LangGraph runs the tool that called `interrupt()` again on resume**, so loop rules count
  it twice and approval rules ask twice.
- **Two CrewAI kickoffs of the same crew object at the same moment share one run.** Use
  separate crew objects, or `kickoff_for_each`, for parallel work.
- **Getting a new lease from the server takes longer than the 20 ms target when many arrive
  at once.** Most checks are against the lease the SDK already holds and take microseconds
  (p95 1.5 µs). When the SDK does need a new lease, these are the measured p95 times with
  2,000 requests per shape:

  | Shape | Quiet system | Busy system |
  | --- | ---: | ---: |
  | One lease at a time | 20.8 ms | 22.0 ms |
  | One agent, 10 leases at once | 86 ms | 94.5 ms |
  | 10 agents, 1 lease each at once | 74 ms | 70.2 ms |

  Leases at the same moment wait their turn on the agent's lock and on the workspace's
  budget counter. That queueing is what keeps budgets exact. An agent asks for a lease about
  once per run, so it rarely waits like this.

## Security notes

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/project/security/)

- **API keys are stored hashed.** The full key is shown once, when you create it.
- **Approval previews are redacted.** Values of secret-looking keys are masked and the
  preview is capped at about 1 KB; the stored preview is wiped 30 days after the decision.
  See [Tool rules and approvals](#tool-rules-and-approvals).
- **Known prompt and output attributes are removed** from spans when they arrive, so
  Haltwatch keeps names, tokens, cost and timing, not the content of those attributes.

## Documentation

Everything above, in more depth, is at **[dhruvilbpatel.github.io/haltwatch](https://dhruvilbpatel.github.io/haltwatch/)**:

- [Quickstart](https://dhruvilbpatel.github.io/haltwatch/getting-started/quickstart/): from an empty machine to a guarded agent
- [Python SDK](https://dhruvilbpatel.github.io/haltwatch/integrate/python-sdk/) and [handling stops](https://dhruvilbpatel.github.io/haltwatch/integrate/handling-stops/)
- [Frameworks](https://dhruvilbpatel.github.io/haltwatch/integrate/frameworks/): LangChain / LangGraph, Pydantic AI, OpenAI Agents SDK, Google ADK, CrewAI, Claude Agent SDK
- [Self-hosting](https://dhruvilbpatel.github.io/haltwatch/self-hosting/): Docker, HTTPS, configuration, backups
- [SDK API reference](https://dhruvilbpatel.github.io/haltwatch/reference/sdk/), generated from the code
- [Troubleshooting](https://dhruvilbpatel.github.io/haltwatch/project/troubleshooting/) and [FAQ](https://dhruvilbpatel.github.io/haltwatch/project/faq/)

## Contributing

📖 [Full guide in the docs](https://dhruvilbpatel.github.io/haltwatch/project/contributing/)

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers the
development setup and the checks a pull request must pass. To report a vulnerability, see
[SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE). Built by Dhruvil Patel ([@dhruvilbpatel](https://github.com/dhruvilbpatel),
[LinkedIn](https://www.linkedin.com/in/dhruvilbpatel/)).
