# Health checks

Haltwatch watches every agent and opens an incident when something looks wrong. The check
runs every 30 seconds in the worker.

| Check | Opens an incident when | Closes on its own when |
| --- | --- | --- |
| **Dead** | An always-on agent stops checking in for longer than its dead-after time (default 120 s) | Check-ins resume |
| **Stuck** | A run makes no progress for its stuck-after time (default 10 min). Runs of paused agents, and runs waiting on an approval, are skipped | The run moves again or ends |
| **Missed schedule** | A scheduled agent doesn't start a run within its grace period (default 5 min) after a cron time (UTC) | A run starts |
| **Loop** | A run calls the same tool with the same input too many times (default 5). SDK agents are paused; watch-only agents get an incident only | Never: resolve it by hand |

## Dead or stopped?

The SDK checks in every 5 seconds. A **clean shutdown** shows the agent as *stopped*, with no
incident. That includes normal exit, Ctrl+C, and SIGTERM (a deploy or a process stop), unless
your code installs its own SIGTERM handler. A crash or a hang shows as *dead* after the
dead-after time.

## Setting it up

On each agent's page, under **Health checks**, set:

- **Lifecycle:** always-on (dead checks apply), scheduled (missed-schedule checks apply, with
  a cron expression in UTC), or on demand.
- **Thresholds:** dead-after, stuck-after, grace period, loop count.

Workspace defaults live under **Settings → Control → Health defaults**.

## Loops

Each tool call carries a fingerprint of its arguments. When one run repeats the same tool
with the same fingerprint past the threshold, Haltwatch pauses the agent and opens a loop
incident. Resume from the agent's page or from the incident (or the Telegram button).

!!! note "LangGraph interrupts"
    On resume, LangGraph runs the tool that called `interrupt()` again from the top, so loop
    rules count that tool twice.
