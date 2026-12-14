# Quickstart

From an empty machine to an agent whose spend Haltwatch guards, in about five minutes.

## 1. Start the server

Put the Compose file and its settings in an empty folder:

```bash
mkdir haltwatch && cd haltwatch
curl -fsSLO https://raw.githubusercontent.com/dhruvilbpatel/haltwatch/master/deploy/compose.yaml
curl -fsSL -o .env https://raw.githubusercontent.com/dhruvilbpatel/haltwatch/master/deploy/.env.example
```

Open `.env` and set `POSTGRES_PASSWORD`, the only required value:

```bash
openssl rand -hex 24   # paste the output after POSTGRES_PASSWORD=
```

Start it, and create your organization, its owner and the first workspace (it asks for the
owner's password):

```bash
docker compose up -d --wait
docker compose run --rm api haltwatch create-org --name "Acme" --owner-email you@example.com --workspace Production
```

More detail, including your own Postgres and HTTPS, is in
[Install with Docker](../self-hosting/docker.md).

## 2. Create an API key

Open <http://localhost:8080>, sign in, and create an API key under
**Settings → API keys**. Copy it now: the full key (`hwk_...`) is shown only once.

## 3. Install the SDK

```bash
pip install haltwatch          # or: uv add haltwatch
```

Point it at your Haltwatch and give it the key:

=== "macOS / Linux"

    ```bash
    export HALTWATCH_URL=http://localhost:8080
    export HALTWATCH_API_KEY=hwk_...
    ```

=== "Windows PowerShell"

    ```powershell
    $env:HALTWATCH_URL = "http://localhost:8080"
    $env:HALTWATCH_API_KEY = "hwk_..."
    ```

## 4. Connect your agent

=== "Plain Python"

    ```python
    import haltwatch
    from openai import OpenAI

    client = OpenAI()
    haltwatch.init(agent="invoice-bot")


    @haltwatch.tool
    def search(query: str) -> list[str]:
        return ["INV-001", "INV-007"]


    with haltwatch.run(trigger="manual"):
        with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
            call.record(
                client.chat.completions.create(
                    model="gpt-4o-mini",
                    messages=[{"role": "user", "content": "Find unpaid invoices"}],
                )
            )
        search("unpaid invoices")
    ```

=== "LangChain / LangGraph"

    ```python
    import haltwatch
    from langchain.agents import create_agent
    from haltwatch.adapters.langchain import HaltwatchMiddleware

    haltwatch.init(agent="support-bot")
    agent = create_agent(model, tools, middleware=[HaltwatchMiddleware()])  # list it first
    agent.invoke({"messages": [{"role": "user", "content": "Where is order A1?"}]})
    ```

=== "Pydantic AI"

    ```python
    import haltwatch
    from pydantic_ai import Agent
    from haltwatch.adapters.pydantic_ai import HaltwatchCapability

    haltwatch.init(agent="support-bot")
    agent = Agent("openai:gpt-4o-mini", capabilities=[HaltwatchCapability()])
    result = agent.run_sync("Where is order A1?")
    ```

=== "Other frameworks"

    OpenAI Agents SDK, Google ADK, CrewAI and the Claude Agent SDK each take a few lines too.
    See [Frameworks](../integrate/frameworks/index.md).

Run it. The agent appears on the dashboard's **Agents** page with its run, tokens and cost.

!!! tip "Nothing showing up?"
    Without `HALTWATCH_API_KEY` the SDK does nothing, on purpose. If it can't reach
    `HALTWATCH_URL` it logs one warning naming the address. See
    [Troubleshooting](../project/troubleshooting.md).

## 5. Put a limit on it

Now make Haltwatch do its job:

1. **Budget.** On the **Budgets** page, add a run budget for the agent, say 0.05 in your
   workspace currency. The next run that would pass it raises
   [`BudgetExceeded`](../reference/exceptions.md) before the model call goes out.
2. **Approval.** On the agent's page, under **Tool rules**, mark `search` as
   **Needs approval**. Run the agent again; the call waits on the **Approvals** page until
   you answer.
3. **Kill switch.** Press **Kill** on the agent's page. Within about 5 seconds the next call
   raises `AgentKilled`.

## Next

- Learn the [core concepts](concepts.md).
- Read the [Python SDK guide](../integrate/python-sdk.md) and
  [how to handle stops](../integrate/handling-stops.md).
- Before you go live, run through the [production checklist](../integrate/production.md).
