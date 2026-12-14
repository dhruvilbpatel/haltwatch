# Claude Agent SDK

```bash
pip install "haltwatch[claude-agent]"
```

Import `query` (or `HaltwatchClient`) from the Haltwatch adapter instead of from
`claude_agent_sdk`. Both are drop-ins with the SDK's own signatures, plus `summaries`.

=== "query()"

    ```python
    import asyncio

    import haltwatch
    from claude_agent_sdk import ClaudeAgentOptions
    from haltwatch.adapters.claude_agent import query

    haltwatch.init(agent="support-bot")


    async def main() -> None:
        try:
            async for message in query(
                prompt="Where is order A1?",
                options=ClaudeAgentOptions(allowed_tools=["Read"], max_turns=5),
            ):
                print(message)
        except haltwatch.HaltwatchStop as stop:  # our exceptions come out directly
            print(f"stopped: {stop}")


    asyncio.run(main())
    ```

=== "HaltwatchClient (long-lived session)"

    ```python
    from claude_agent_sdk import ClaudeAgentOptions
    from haltwatch.adapters.claude_agent import HaltwatchClient

    async with HaltwatchClient(options=ClaudeAgentOptions(max_turns=5)) as client:
        await client.query("Where is order A1?")
        async for message in client.receive_response():
            print(message)
    ```

Set `ANTHROPIC_API_KEY`. One prompt is one run.

## How checks work here

- **Between turns.** The Claude Agent SDK reports a model call only after it happens, so
  Haltwatch checks when the prompt is sent and before every tool call, **built-in tools
  included**. A kill, a pause, a spent budget or a fail-closed refusal stops the session
  there.
- **Budget backstop.** `query()` with the default transport also sets the SDK's
  `max_budget_usd` to the smaller of yours and the run budget left, so one long reply can
  slightly overshoot a run budget before the cap stops it (you get `BudgetExceeded`).
  `HaltwatchClient` and `query(transport=...)` are checked between turns only; there your own
  `max_budget_usd` stands.
- **Your hooks.** Haltwatch adds its hook matchers next to yours. Yours still run, and the
  most restrictive answer applies.
- **Size.** The SDK bundles a Claude Code CLI of about 270 MB.

See the [adapter API](../../reference/adapters.md#claude-agent-sdk).
