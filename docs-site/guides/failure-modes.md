# Failure modes

The first rule: **Haltwatch must never be the reason a healthy agent crashes.** The SDK
raises only its own stop exceptions on purpose, and catches and logs everything else.

What happens when Haltwatch itself has a problem is up to you, per agent. Each agent is
**fail-open** (the default) or **fail-closed**, set on its page in the dashboard.

## Choosing

- **Fail-open** keeps your agent working when Haltwatch is down, within the budget allowance
  it already holds. Good for most agents.
- **Fail-closed** refuses calls once Haltwatch has been out of reach for 15 seconds. Use it
  for agents whose tools spend money, send messages or change data, where an unchecked call
  is worse than a stopped one.

## Before the first contact

The dashboard's setting reaches the agent at its first check-in. Until then, the SDK uses a
hint from your code:

```python
haltwatch.init(agent="payments-bot", failure_mode="fail_closed")
```

or `HALTWATCH_FAILURE_MODE=fail_closed` in the environment. With the hint, tool calls are
refused with `HaltwatchUnavailable` until the agent's rules load. Once the agent reaches
Haltwatch, the dashboard's mode wins. An invalid value (anything but `fail_open` or
`fail_closed`) logs a warning and falls back to the environment variable.

## What happens when

| What fails | Fail-open agent | Fail-closed agent |
| --- | --- | --- |
| API unreachable, slow, or answering 429/503 | Model calls carry on within the run's lease. Spans wait in a queue of 10,000 (the oldest are dropped and counted when it is full) and are retried with backoff | After first contact, once the last contact is more than 15 s old, model and tool calls raise `HaltwatchUnavailable`. Run starts are never refused |
| The lease runs out (or expires) while unreachable | Model calls raise `HaltwatchUnavailable` ("budget unknown"); an unlimited lease carries on | Same |
| An approval is needed while unreachable | The tool is denied (`ToolDenied`); the agent can carry on with other work | Same |
| Unreachable when the agent starts | Tools run unchecked until the rules load | With the hint, tool calls raise `HaltwatchUnavailable` until the rules load |
| A missing or wrong API key | **Haltwatch is off** for the process: nothing is sent, nothing is checked | Same, even with the fail-closed hint |
| An internal error while checking a tool | The tool runs; after a Deny or Needs-approval rule matched, it is denied | The tool is denied |
| Postgres down | The API answers 503; the SDK treats it as unreachable | Same |
| Worker down | Leases, ingest, control and approvals keep working; health checks and Telegram wait until it restarts | Same |

!!! danger "A wrong API key turns everything off"
    Fail-closed protects against Haltwatch being **unreachable**, not against a
    misconfigured key. A 401 disables the SDK for the process so a typo can't take your
    agent down, which also means nothing is checked. Verify the agent appears on the
    dashboard after each deploy.
