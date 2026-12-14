# Self-host

Haltwatch runs on your own machine or server. There is no hosted version: your agents' data
stays with you.

It runs as three containers from one image (`ghcr.io/dhruvilbpatel/haltwatch`, for
linux/amd64 and linux/arm64), plus Postgres:

| Service | What it does |
| --- | --- |
| `migrate` | Runs once at start: upgrades the database schema, then exits |
| `api` | The agent API, OTLP ingest and the dashboard, on port 8080 |
| `worker` | Health checks, lease expiry, price and exchange-rate refreshes, Telegram |
| `postgres` | Postgres 18, unless you bring your own |

Everything fits on one small machine next to your agents. All state lives in Postgres.

1. [Install with Docker](docker.md)
2. [HTTPS and reverse proxy](https.md): before agents on other machines connect.
3. [Configuration](configuration.md): every setting in `.env`.
4. [Upgrade, back up, restore](operations.md)
