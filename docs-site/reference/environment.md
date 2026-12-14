# Environment variables

## SDK

Read by `haltwatch.init()`. An argument to `init()` wins over the variable.

| Variable | `init()` argument | Default | Purpose |
| --- | --- | --- | --- |
| `HALTWATCH_URL` | `url` | `http://localhost:8080` | Your Haltwatch's address |
| `HALTWATCH_API_KEY` | `api_key` | — | A workspace API key (`hwk_...`). Without it the SDK does nothing |
| `HALTWATCH_FAILURE_MODE` | `failure_mode` | `fail_open` | `fail_open` or `fail_closed`, assumed until the agent first reaches Haltwatch |

## OpenTelemetry (watch-only agents)

| Variable | Value |
| --- | --- |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | `https://your-haltwatch/v1/traces` |
| `OTEL_EXPORTER_OTLP_TRACES_HEADERS` | `Authorization=Bearer hwk_...` |
| `OTEL_EXPORTER_OTLP_TRACES_PROTOCOL` | `http/protobuf` |
| `OTEL_SERVICE_NAME` | The agent's name, if spans don't carry `gen_ai.agent.name` on the resource |

## Server

The server's settings live in `.env`: see [Configuration](../self-hosting/configuration.md).
