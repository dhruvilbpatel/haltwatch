# Limits

What Haltwatch can't do yet, or does differently from what you might expect.

- **Claude Agent SDK budgets are checked between turns.** The SDK reports a model call only
  after it happens, so one long reply can go a little over a run budget before Haltwatch
  stops the next turn.
- **The SDK's own budget cap backs this up only with `query()`.** With `HaltwatchClient` or
  `query(transport=...)` there is no cap; the between-turn checks still apply.
- **Agents connected only through OpenTelemetry are watch only.** Haltwatch records their
  runs, tokens and cost, but can't pause them, stop them or ask for approvals.
- **One Haltwatch agent per process.** Calling `haltwatch.init()` again replaces the first
  agent.
- **Fail open is the default.** If Haltwatch can't be reached, agents carry on within the
  allowance they already hold. A missing or wrong API key turns Haltwatch off for that
  process, even for a fail-closed agent.
- **LangGraph runs the tool that called `interrupt()` again on resume**, so loop rules count
  it twice and approval rules ask twice.
- **Two CrewAI kickoffs of the same crew object at the same moment share one run.** Use
  separate crew objects, or `kickoff_for_each`, for parallel work.
- **Generator functions are not traced** by `@haltwatch.run` and `@haltwatch.tool`.
- **New threads don't inherit the current run.** Use `contextvars.copy_context().run(...)`.
- **Telegram is the only alert channel** for now.
- **Getting a new lease from the server takes longer than the 20 ms target when many arrive
  at once.** Most checks are against the lease the SDK already holds and take microseconds
  (p95 1.5 µs). When the SDK does need a new lease, these are the measured p95 times with
  2,000 requests per shape:

  | Shape | Quiet system | Busy system |
  | --- | ---: | ---: |
  | One lease at a time | 20.8 ms | 22.0 ms |
  | One agent, 10 leases at once | 86 ms | 94.5 ms |
  | 10 agents, 1 lease each at once | 74 ms | 70.2 ms |

  Leases at the same moment wait their turn on the agent's lock and on the workspace's
  budget counter. That queueing is what keeps budgets exact. An agent asks for a lease about
  once per run, so it rarely waits like this.
