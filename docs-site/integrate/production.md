# Production checklist

Before an agent with Haltwatch goes live:

- [ ] **One key per workspace and environment.** Production agents use a key from the
      production workspace. Keys are shown once, so store them in your secret manager.
- [ ] **`HALTWATCH_URL` points at HTTPS.** Put a reverse proxy in front of the API
      ([HTTPS and reverse proxy](../self-hosting/https.md)).
- [ ] **The key is really set.** A missing or wrong `HALTWATCH_API_KEY` turns Haltwatch
      **off** for the process, even for a fail-closed agent. Check the agent appears on the
      dashboard after a deploy.
- [ ] **Choose the failure mode.** Fail-open (default) keeps the agent running if Haltwatch
      is down. For agents whose tools can cost money or do damage, choose fail-closed on the
      agent's page **and** start them with `HALTWATCH_FAILURE_MODE=fail_closed`, so tools are
      refused even before the first contact. See [Failure modes](../guides/failure-modes.md).
- [ ] **Catch `HaltwatchStop`** at the edge of each run and `ToolDenied` near risky tools
      ([Handling stops](handling-stops.md)).
- [ ] **`on_pause`.** Request handlers that must not hang: `on_pause="raise"`. Background
      workers: keep the default `"hold"`.
- [ ] **Budgets.** At least a run budget per agent and a day or month budget per workspace
      ([Budgets](../guides/budgets.md)).
- [ ] **Tool rules.** `Needs approval` for anything that sends, pays or deletes
      ([Tool rules and approvals](../guides/tool-rules.md)).
- [ ] **Health thresholds.** Set the lifecycle (always-on, scheduled, on demand) and
      schedule on each agent's page ([Health checks](../guides/health-checks.md)).
- [ ] **Telegram linked** for every workspace owner who should get alerts
      ([Telegram alerts](../guides/telegram.md)).
- [ ] **Multiprocessing workers call `haltwatch.flush()`** before they exit.
- [ ] **Back up** the database ([Upgrade, back up, restore](../self-hosting/operations.md)).
