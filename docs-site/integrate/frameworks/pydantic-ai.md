# Pydantic AI

```bash
pip install "haltwatch[pydantic-ai]"
```

Add `HaltwatchCapability()` to the agent's capabilities:

```python
import haltwatch
from pydantic_ai import Agent
from haltwatch.adapters.pydantic_ai import HaltwatchCapability

haltwatch.init(agent="support-bot")
agent = Agent("openai:gpt-4o-mini", capabilities=[HaltwatchCapability()])
result = agent.run_sync("Where is order A1?")
```

One agent run is one Haltwatch run. Model and tool calls are both checked
before they run.

!!! warning "Don't double-report"
    Don't also point Pydantic AI's own OpenTelemetry instrumentation at Haltwatch:
    every call would appear twice.

## What a stop looks like

The `HaltwatchStop` comes out of `run_sync()` directly:

```python
try:
    agent.run_sync("Where is order A1?")
except haltwatch.HaltwatchStop as stop:
    print(f"stopped: {stop}")
```

## Summaries

```python
HaltwatchCapability(
    summaries={"refund": lambda order_id, amount, **_: f"Refund {amount} on {order_id}"}
)
```

See the [adapter API](../../reference/adapters.md#pydantic-ai).
