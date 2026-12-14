# LangChain / LangGraph

```bash
pip install "haltwatch[langchain]"
```

## Agents built with `create_agent`

Add `HaltwatchMiddleware` **first** in the middleware list. The first middleware wraps the
others, so an error that leaves it ends the invocation.

```python
import haltwatch
from langchain.agents import create_agent
from haltwatch.adapters.langchain import HaltwatchMiddleware

haltwatch.init(agent="support-bot")
agent = create_agent(model, tools, middleware=[HaltwatchMiddleware()])  # list it first
agent.invoke({"messages": [{"role": "user", "content": "Where is order A1?"}]})
```

One invocation of the agent is one run.

## Hand-built LangGraph graphs

Pass `HaltwatchCallbackHandler()` in the config, and build the tool node with the Haltwatch
wrappers so a denied tool answers the model instead of stopping the run:

```python
import haltwatch
from langgraph.prebuilt import ToolNode
from haltwatch.adapters.langchain import (
    HaltwatchCallbackHandler,
    haltwatch_atool_wrapper,
    haltwatch_tool_wrapper,
)

haltwatch.init(agent="research-graph")

tool_node = ToolNode(
    tools,
    wrap_tool_call=haltwatch_tool_wrapper(),
    awrap_tool_call=haltwatch_atool_wrapper(),
)
# ... build your StateGraph with tool_node ...
graph.invoke(inputs, config={"callbacks": [HaltwatchCallbackHandler()]})
```

!!! warning "Use the middleware or the handler, not both"
    Each one reports every call; together every call would be counted twice.

## Interrupts

An `interrupt()` inside a tool isn't a failure.

- With the middleware, the invocation and its `Command(resume=...)` on the same thread are
  one run.
- With only the callback handler, the resume is a run of its own.

On resume, LangGraph runs the tool that called `interrupt()` again from the top, so loop
rules count that tool twice and an approval rule asks twice.

## What a stop looks like

The `HaltwatchStop` comes out of `invoke()` directly:

```python
try:
    agent.invoke(inputs)
except haltwatch.HaltwatchStop as stop:
    print(f"stopped: {stop}")
```

## Summaries

```python
HaltwatchMiddleware(summaries={"send_email": lambda to, subject, **_: f"Email to {to}: {subject}"})
```

See the [adapter API](../../reference/adapters.md#langchain-langgraph) for every option.
