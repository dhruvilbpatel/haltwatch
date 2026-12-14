# Frameworks

Every adapter goes through the same SDK gate as plain Python: pause, resume and kill, budget
leases, tool rules, approvals, loop fingerprints and the failure mode. Where a framework
can't block something, the table says so; the agent page's **Connection** card in the
dashboard shows the same limits for each agent.

| Framework | Tested versions | Install | Model calls | Tool calls | Approvals | Limits |
| --- | --- | --- | --- | --- | --- | --- |
| [Plain Python](../python-sdk.md) | — | `haltwatch` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | — |
| [LangChain / LangGraph](langchain.md) | langchain 1.4.6, langgraph 1.2.16 | `haltwatch[langchain]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | Hand-built graphs with only the callback handler: a denied tool stops the run |
| [Pydantic AI](pydantic-ai.md) | pydantic-ai-slim 2.57.0 | `haltwatch[pydantic-ai]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | — |
| [OpenAI Agents SDK](openai-agents.md) | openai-agents 0.24.0 | `haltwatch[openai-agents]` | ✓ Checked before each call | ✓ Function tools checked before each call | ✓ Telegram and dashboard | Hosted tools (web search, code interpreter) are not checked |
| [Google ADK](google-adk.md) | 2.12.0 | `haltwatch[google-adk]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | Built-in tools that run on Google's side, such as Google Search grounding, are not checked |
| [CrewAI](crewai.md) | 1.15.28 | `haltwatch[crewai]` | ✓ Checked before each call | ✓ Checked before each call | ✓ Telegram and dashboard | A stop that lands at a tool takes effect at the next model call |
| [Claude Agent SDK](claude-agent.md) | 0.2.168 | `haltwatch[claude-agent]` | ! Checked between turns; `query()` is also capped by the SDK's budget limit | ✓ Checked before each call, including built-in tools | ✓ Telegram and dashboard | One long reply can slightly overshoot a run budget before the SDK's cap stops it |
| [OpenTelemetry only](../opentelemetry.md) | — | — | ✗ Watch only | ✗ Watch only | ✗ Not available | Haltwatch records runs, tokens and cost; pause, kill, budgets and approvals need the SDK |

## Installing an extra

Extras only add a minimum framework version. The adapters import their framework only when
you import them, and `import haltwatch` works with none installed.

```bash
pip install "haltwatch[langchain]"   # or langgraph (the same thing), pydantic-ai,
                                      # openai-agents, google-adk, crewai, claude-agent
```

## What every adapter has in common

- **Call `haltwatch.init(agent=...)` first**, exactly as in plain Python. One `init()` is one
  Haltwatch agent; a framework's sub-agents (handoffs, sub-graphs) appear as labels on their
  spans in the run timeline.
- **A denied tool doesn't run.** A Deny rule, a Deny decision or an expired approval gives the
  model the reason as the tool's result, and the run carries on.
- **A kill, an exhausted budget, a pause past `pause_timeout` and a fail-closed refusal stop
  the run.** Some frameworks wrap the exception; use
  [`haltwatch.stopped_by(error)`](../handling-stops.md#in-frameworks-stopped_by) to find it.
- **`summaries` on every adapter** controls what approvers see for each tool:

    ```python
    summaries = {
        "send_email": lambda to, subject, **_: f"Email to {to}: {subject}",
        "charge_card": False,   # share no arguments
    }
    ```

- **Inside an outer `haltwatch.run()`** a framework's invocation joins that run instead of
  starting its own.

Don't see your framework? Wrap its model and tool calls with the
[plain SDK](../python-sdk.md), or send its OpenTelemetry spans for
[watch-only](../opentelemetry.md) monitoring.
