# Get started

Haltwatch has two halves:

1. **The server**: an API with a dashboard, a background worker and Postgres. You run it
   yourself with Docker Compose.
2. **The SDK**: a small Python package (`pip install haltwatch`) that lives inside each agent
   and checks its model and tool calls before they run.

Pick the path that suits you:

<div class="grid cards" markdown>

-   :material-play-circle:{ .lg .middle } **Try the demo**

    ---

    Eight sample agents on fake models, against a local Haltwatch. No API keys, no cost,
    nothing to write.

    [:octicons-arrow-right-24: Try the demo](demo.md)

-   :material-rocket-launch:{ .lg .middle } **Quickstart**

    ---

    Start a server, create an API key and connect your own agent in about five minutes.

    [:octicons-arrow-right-24: Quickstart](quickstart.md)

-   :material-lightbulb-on:{ .lg .middle } **Core concepts**

    ---

    Agents, runs, workspaces, leases, incidents: the words the rest of these docs use.

    [:octicons-arrow-right-24: Core concepts](concepts.md)

</div>

## Requirements

| For | You need |
| --- | --- |
| The server | Docker with Compose 2.24 or newer. Postgres 18 is bundled, or bring your own |
| The SDK | Python 3.12 or newer. Its only dependency is `httpx` |
| Telegram alerts (optional) | A bot token from [@BotFather](https://t.me/BotFather) |
