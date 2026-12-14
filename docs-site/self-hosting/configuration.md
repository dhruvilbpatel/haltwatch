# Configuration

The server reads its settings from `.env` next to `compose.yaml`. After a change, run
`docker compose up -d --wait` again. The file below is the full, commented list as shipped in
[`deploy/.env.example`](https://github.com/dhruvilbpatel/haltwatch/blob/master/deploy/.env.example).

```bash title=".env"
--8<-- "deploy/.env.example"
```

## At a glance

| Setting | Default | Purpose |
| --- | --- | --- |
| `HALTWATCH_VERSION` | `latest` | Image tag to run. Pin a release for production |
| `HALTWATCH_PORT` | `8080` | Port on this machine for the API and dashboard (bound to `127.0.0.1`) |
| `COMPOSE_PROFILES` | `bundled-db` | Remove to use your own Postgres |
| `POSTGRES_PASSWORD` | — | **Required.** The bundled Postgres password |
| `DATABASE_URL` | bundled | Your own Postgres 18+ (`postgresql+asyncpg://...`) |
| `HALTWATCH_COOKIE_SECURE` | `false` | `true` once the dashboard is served over HTTPS |
| `HALTWATCH_SESSION_TTL_HOURS` | `168` | How long a dashboard sign-in lasts |
| `HALTWATCH_PUBLIC_URL` | empty | The dashboard's public https address, for links in alerts |
| `HALTWATCH_TRUSTED_PROXIES` | empty | Proxies whose `X-Forwarded-For` is trusted |
| `HALTWATCH_TELEGRAM_BOT_TOKEN` | empty | Turns on [Telegram alerts](../guides/telegram.md) |
| `HALTWATCH_API_WORKERS` | `2` | API processes (1–16) |
| `HALTWATCH_CONTROL_RATE` | `20` | Control requests per second per API key, per API process |
| `HALTWATCH_APPROVAL_RATE` | `10` | Approval requests per second per API key, per API process |
| `HALTWATCH_INGEST_RATE` | `500` | Ingest requests per second per API key, per API process |
| `HALTWATCH_PRICES_URL` | LiteLLM's price list | Where the worker refreshes model prices from, daily |
| `HALTWATCH_FX_URL` | Frankfurter (ECB) | Where the worker refreshes USD exchange rates from, daily |
| `HALTWATCH_LOG_LEVEL` | `INFO` | Log level |
| `HALTWATCH_API_DOCS` | `true` | The interactive API docs at `/docs` |
| `HALTWATCH_SQL_TIMING` | `false` | Log every SQL statement's time (debug only) |

The rate limits are per API process, so two processes allow twice the rate.

## SDK settings

The agent side has its own three variables: see
[Environment variables](../reference/environment.md).
