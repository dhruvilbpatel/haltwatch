# Integrate

There are two ways to connect an agent. Both start with an API key for a workspace, created
in the dashboard under **Settings → API keys**.

| | Python SDK | OpenTelemetry only |
| --- | --- | --- |
| Install | `pip install haltwatch` | Any OTLP/HTTP exporter |
| Runs, tokens, cost | ✓ | ✓ |
| Health checks | ✓ | ✓ (from spans) |
| Hard budgets | ✓ Checked before each model call | ✗ Budgets only alert |
| Pause, resume, kill | ✓ | ✗ |
| Tool rules and approvals | ✓ | ✗ |
| Loop detection | ✓ Pauses the agent | ✓ Incident only |
| Languages | Python 3.12+ | Any |

**Use the SDK** if you want Haltwatch to enforce limits. **Use OpenTelemetry** if you only
want to watch, or your agent isn't written in Python.

## The SDK path

1. [Python SDK](python-sdk.md): `init()`, runs, tools, model calls.
2. [Recording model calls](model-calls.md): getting tokens and cost right.
3. [Handling stops](handling-stops.md): what your agent sees when Haltwatch says no.
4. Using a framework? Skip the manual wrapping: [Frameworks](frameworks/index.md).
5. Before going live: the [production checklist](production.md).

## The watch-only path

[OpenTelemetry only](opentelemetry.md): three environment variables and nothing else.
