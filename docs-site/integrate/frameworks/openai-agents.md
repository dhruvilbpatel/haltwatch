# OpenAI Agents SDK

```bash
pip install "haltwatch[openai-agents]"
```

Pass `HaltwatchHooks()` to `Runner.run`:

```python
import asyncio

import haltwatch
from agents import Agent, Runner
from haltwatch.adapters.openai_agents import HaltwatchHooks

haltwatch.init(agent="support-bot")
agent = Agent(name="support", instructions="Answer order questions.", model="gpt-4o-mini")


async def main() -> None:
    try:
        result = await Runner.run(agent, "Where is order A1?", hooks=HaltwatchHooks())
        print(result.final_output)
    except Exception as error:
        stop = haltwatch.stopped_by(error)   # a stop at a tool arrives wrapped in UserError
        if stop is None:
            raise
        print(f"stopped: {stop}")


asyncio.run(main())
```

## Runs follow OpenAI traces

- One OpenAI trace is one Haltwatch run.
- `Runner.run` calls under one outer `with trace(...)` are one Haltwatch run, so concurrent
  calls inside a shared `trace()` merge into one run (their model and tool calls keep their
  own spans).
- With tracing turned off, create one `HaltwatchHooks()` per `Runner.run`.
- If you set your own tracing processors, do it **before** creating `HaltwatchHooks()`: a
  later `set_trace_processors()` replaces the list and removes Haltwatch's processor.

## Limits

Hosted tools (web search, file search, code interpreter) run on OpenAI's servers and are not
checked. Function tools are checked before each call; handoffs appear as labels in the
timeline.

See the [adapter API](../../reference/adapters.md#openai-agents-sdk).
