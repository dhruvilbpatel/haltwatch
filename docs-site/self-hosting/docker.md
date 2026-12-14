# Install with Docker

**You need** Docker with Compose 2.24 or newer.

## 1. Get the two files

Into an empty folder:

```bash
mkdir haltwatch && cd haltwatch
curl -fsSLO https://raw.githubusercontent.com/dhruvilbpatel/haltwatch/master/deploy/compose.yaml
curl -fsSL -o .env https://raw.githubusercontent.com/dhruvilbpatel/haltwatch/master/deploy/.env.example
```

## 2. Fill in `.env`

The only required value is `POSTGRES_PASSWORD`. Generate one:

```bash
openssl rand -hex 24
# or: python -c "import secrets; print(secrets.token_hex(24))"
```

Every other setting is documented in the file and in [Configuration](configuration.md). For
production, pin `HALTWATCH_VERSION` to a release such as `0.1.0` instead of `latest`.

## 3. Start it

```bash
docker compose up -d --wait
```

`migrate` creates the schema and exits; then `api` and `worker` start.

## 4. Create your organization

This creates the organization, its owner and the first workspace. It asks for the owner's
password:

```bash
docker compose run --rm api haltwatch create-org --name "Acme" --owner-email you@example.com --workspace Production
```

To script it, pipe the password in with `--password-stdin`.

## 5. Sign in and create an API key

Open <http://localhost:8080>, sign in, and create an API key under
**Settings → API keys**. Then [connect an agent](../getting-started/quickstart.md#3-install-the-sdk).

## Your own Postgres

Remove `COMPOSE_PROFILES=bundled-db` from `.env` and set `DATABASE_URL` to a Postgres 18 or
newer database whose role owns it (the schema uses `uuidv7()`, and migrations create tables
and partitions):

```bash
DATABASE_URL=postgresql+asyncpg://haltwatch:PASSWORD@db.example.com:5432/haltwatch
```

Set `POSTGRES_PASSWORD` to any value: Compose still checks it.

## Build from source

From a clone, with `deploy/.env` in place:

```bash
docker compose -f deploy/compose.yaml -f deploy/compose.build.yaml up -d --build --wait
```

## Agents in containers on the same host

The API binds to `127.0.0.1` only. An agent container can't reach that: attach it to the
stack's network (`haltwatch_default`) and use `HALTWATCH_URL=http://api:8080`.

```yaml
# your agent's compose.yaml
services:
  my-agent:
    image: my-agent
    environment:
      HALTWATCH_URL: http://api:8080
      HALTWATCH_API_KEY: ${HALTWATCH_API_KEY}
    networks: [haltwatch]
networks:
  haltwatch:
    name: haltwatch_default
    external: true
```
