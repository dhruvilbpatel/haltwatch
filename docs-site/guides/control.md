# Pause, resume and kill

Pause, resume and kill any SDK agent from its page in the dashboard, or from the buttons on a
[Telegram alert](telegram.md). The SDK checks in every 5 seconds, so a command takes effect
within a few seconds.

| What happens | What the agent sees |
| --- | --- |
| **Paused** | The next run, `model_call` or `tool` waits until you resume (it then carries on) or kill. `init(on_pause="raise")` raises `haltwatch.AgentPaused` instead; `pause_timeout` (default 30 minutes) bounds the wait |
| **Killed** | The next call raises `haltwatch.AgentKilled`; the run ends as stopped. Nothing runs until an owner resumes it |
| **A run budget runs out** | The next model call raises `haltwatch.BudgetExceeded`; the run ends as stopped |
| **Haltwatch is unreachable** | Fail open (default): carry on within the allowance already held. Fail closed: calls raise `haltwatch.HaltwatchUnavailable` |

All four exceptions subclass `haltwatch.HaltwatchStop`; catch it to end your agent's work
cleanly. See [Handling stops](../integrate/handling-stops.md).

## Hold or raise?

```python
haltwatch.init(agent="nightly-batch")                      # hold: wait for a resume
haltwatch.init(agent="chat-api", on_pause="raise")         # raise AgentPaused at once
haltwatch.init(agent="worker", pause_timeout=300)           # hold up to 5 minutes
```

Holding suits background jobs: a pause becomes "wait here until someone looks". Raising suits
request handlers that must answer quickly.

## Who pauses an agent

- **You**, from the dashboard or Telegram. These pauses wait for you to resume.
- **A day or month budget**, if set to pause. It ends on its own when the next period starts.
- **Loop detection**, when a run repeats a tool call. Resume from the agent's page or the
  incident.

Agents connected only through OpenTelemetry are watch-only and can't be paused.
