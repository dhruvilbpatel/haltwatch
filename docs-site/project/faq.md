# FAQ

**Is there a hosted version?**
No. Haltwatch is self-hosted: one Docker Compose file, with Postgres included. Your data
stays with you.

**Does it slow my agent down?**
Barely. Most checks run against a lease held in memory (p95 1.5 µs). The SDK sends data in a
background thread and asks the server for a new lease about once per run.

**What if Haltwatch goes down?**
By default agents carry on within the budget allowance they already hold. Agents you mark
fail-closed refuse calls instead. See [Failure modes](../guides/failure-modes.md).

**Can it crash my agent?**
The SDK never raises its own errors into your agent. The only exceptions it raises are the
deliberate stops (`HaltwatchStop` and its subclasses).

**Does Haltwatch see my prompts?**
Known prompt and output attributes are removed from spans when they arrive. Approval
previews of tool arguments are redacted and capped, and you can turn them off per tool. See
[Security](security.md).

**Which languages are supported?**
The SDK, with enforcement, is Python 3.12+. Any language can send OpenTelemetry spans for
watch-only monitoring.

**Which model providers?**
Any. `record()` reads usage from OpenAI, Anthropic and LiteLLM responses; for others use
`set_usage()`. Prices come from a public price list the worker refreshes daily.

**Can one process run several agents?**
No: one `init()` per process is one agent. A framework's sub-agents appear as labels in the
run timeline.

**Do I need Telegram?**
No. Everything, including approvals, is on the dashboard too. Telegram adds alerts with
buttons on your phone.

**What does it cost?**
Nothing. It's MIT-licensed.
