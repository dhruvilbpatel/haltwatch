# Budgets

Set budgets per **run**, **day** or **month**, for a whole **workspace** or **one agent**, on
the dashboard's **Budgets** page. Haltwatch checks them **before** each model call, so a
budget is a hard limit, not a report.

## What happens when a budget runs out

| Budget | When it runs out |
| --- | --- |
| **Run** | Stops that run only (or only alerts you, if you choose). The agent stays active and its next run goes ahead. |
| **Day or month** | Pauses the agent, kills it, or only alerts you, as you choose. A workspace budget applies to every SDK agent in the workspace. |

Each budget stop opens an incident on the **Incidents** page that names the budget and says
how much was spent against it. Budget pauses end on their own when the next day or month
starts; pauses you send by hand, and kills, wait for you.

In the agent, the next model call raises `haltwatch.BudgetExceeded` and the run ends as
*stopped*:

```python
try:
    with haltwatch.run():
        ...
except haltwatch.BudgetExceeded as stop:
    log.warning("budget: %s", stop)
```

## How it stays fast and exact

Checking a shared counter before every call would add a network round trip to each one.
Instead the server hands each run a **lease**, a slice of what is left:

- For each blocking budget the lease takes 10% of what is left, at least 1% of the limit and
  never more than is left, capped at the workspace's lease cap.
- The SDK checks calls against the lease in memory (p95 1.5 µs) and charges it with the
  tokens of each call, at the same prices the server uses.
- It asks for a new lease when the old one is spent, 4 minutes old, or the run calls a model
  the lease has no price for. A lease lasts 5 minutes.
- Real spend is settled from the spans when they arrive. Spend the SDK reported but ingest
  hasn't seen yet stays reserved, so a renewal can't free money that was already spent.

Concurrent lease requests queue on the agent's lock and the budget's counter. That queueing
is what keeps budgets exact; see [Limits](../reference/limits.md) for measured times.

## Currency

Budgets use the workspace currency. Costs arrive in USD and are converted with daily ECB
rates; you can override a rate under **Settings → Control**.

## Watch-only agents

Agents connected only through [OpenTelemetry](../integrate/opentelemetry.md) can't be
blocked: their budgets alert.
