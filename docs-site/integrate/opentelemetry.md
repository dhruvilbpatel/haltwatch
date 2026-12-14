# OpenTelemetry only

Any exporter that speaks **OTLP/HTTP** with the
[GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/) can send to
Haltwatch, from any language. Nothing in your agent has to change beyond its exporter
settings.

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://localhost:8080/v1/traces
export OTEL_EXPORTER_OTLP_TRACES_HEADERS="Authorization=Bearer hwk_..."
export OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf
```

- **Each trace becomes a run.**
- **The agent is named** after `gen_ai.agent.name` or `service.name`.
- Pydantic AI sets `gen_ai.agent.name` on spans, not on the resource, so set
  `OTEL_SERVICE_NAME` to name the agent.

## What you get, and what you don't

Haltwatch records these agents' runs, tokens and cost, and runs health checks from their
spans. It **can't pause them, stop them or ask for approvals**: that needs the
[SDK](python-sdk.md). Their budgets alert instead of blocking, and loop detection opens an
incident without pausing.

!!! tip "Already using OpenTelemetry and the SDK?"
    Don't send the same calls twice. The SDK sends its own spans; point only the framework's
    exporter **or** the SDK at Haltwatch, not both.

## Privacy

Known prompt and output attributes (for example `gen_ai.input.messages` and
`gen_ai.output.messages`) are removed from spans when they arrive. Haltwatch keeps names,
tokens, cost and timing.
