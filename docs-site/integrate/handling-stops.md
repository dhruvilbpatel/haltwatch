# Handling stops

The SDK raises only its own, deliberate exceptions into your code. All of them subclass
`haltwatch.HaltwatchStop`.

| Exception | Raised when | Where |
| --- | --- | --- |
| `AgentKilled` | The agent was killed from the dashboard or Telegram | The next run, model or tool call |
| `AgentPaused` | The agent is paused and `on_pause="raise"`, or the pause lasted longer than `pause_timeout` | The next run, model or tool call |
| `BudgetExceeded` | A budget refused this run's next model call | Entering `model_call()` |
| `HaltwatchUnavailable` | Haltwatch can't be reached and the failure mode or the lease says stop | A model or tool call |
| `ToolDenied` | A Deny rule, a Deny decision, or no answer to an approval in time | Calling a `@tool` |

## Catch the base class at the edge

End the run cleanly when Haltwatch stops it, and let everything else behave as before:

```python
try:
    with haltwatch.run(trigger="cron"):
        do_the_work()
except haltwatch.HaltwatchStop as stop:
    log.info("Haltwatch stopped the run: %s", stop)
```

A run that ends with a `HaltwatchStop` is recorded as **stopped**, with the reason.

## Catch `ToolDenied` near the tool

A denial refuses only that call. The agent isn't paused or killed and, if you catch it
inside the run, the run carries on:

```python
try:
    send_email("client@acme.com", "Invoice overdue", body)
except haltwatch.ToolDenied as denied:   # catch it before HaltwatchStop
    log.info("not sent: %s", denied)
```

Because `ToolDenied` subclasses `HaltwatchStop`, put its `except` first when you catch both.

## In frameworks: `stopped_by()`

Some frameworks wrap exceptions raised in callbacks. `haltwatch.stopped_by(error)` follows
`__cause__` and `__context__` (up to 10 levels) and returns the `HaltwatchStop` inside, or
`None`:

```python
try:
    result = await Runner.run(agent, "...", hooks=HaltwatchHooks())
except Exception as error:
    stop = haltwatch.stopped_by(error)
    if stop is None:
        raise
    print(f"stopped: {stop}")
```

| Framework | What comes out |
| --- | --- |
| LangChain / LangGraph, Pydantic AI, Claude Agent SDK | The `HaltwatchStop` itself |
| OpenAI Agents SDK | A `UserError` around it, when the stop happened at a tool |
| Google ADK | A `RuntimeError("Error in plugin …")` around it |
| CrewAI | A `HookAborted` whose `__cause__` is the stop |

In every framework a **denied tool** doesn't raise at all: the model gets the reason as the
tool's result and the run carries on (except a hand-built LangGraph graph with only the
callback handler; see [LangChain](frameworks/langchain.md)).

## Pauses

By default a paused agent **holds**: the next run, model or tool call waits until you resume
(then carries on) or kill (then raises `AgentKilled`). After `pause_timeout` seconds
(default 30 minutes) it raises `AgentPaused`. For a web server where a request must not hang,
raise straight away instead:

```python
haltwatch.init(agent="api-bot", on_pause="raise")
```
