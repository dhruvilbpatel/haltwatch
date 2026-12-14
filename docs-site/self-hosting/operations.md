# Upgrade, back up, restore

## Upgrade

Set `HALTWATCH_VERSION` in `.env` to the new release (or keep `latest`), then:

```bash
docker compose pull && docker compose up -d --wait
```

The `migrate` service upgrades the schema before the API starts. Read the
[changelog](../project/changelog.md) first.

## Back up and restore

For the bundled database, from bash or zsh:

```bash
# Back up (the stack can keep running)
docker compose exec -T postgres pg_dump -U haltwatch -d haltwatch -Fc > haltwatch.dump

# Restore
docker compose stop api worker
docker compose exec -T postgres pg_restore -U haltwatch -d haltwatch --clean --if-exists --no-owner < haltwatch.dump
docker compose start api worker
```

!!! warning "Windows PowerShell 5.1"
    PowerShell 5.1 re-encodes binary output, which corrupts the dump. Dump inside the
    container and copy the file out instead:

    ```powershell
    docker compose exec postgres pg_dump -U haltwatch -d haltwatch -Fc -f /tmp/haltwatch.dump
    docker compose cp postgres:/tmp/haltwatch.dump ./haltwatch.dump
    ```

With your own Postgres, use your usual backups.

## Data retention

Old data is dropped by daily partition: spans after 30 days, heartbeats and span contents
after 7 days. Stored approval previews are wiped 30 days after the decision.

## Health endpoint

`GET /readyz` answers 200 when the API is ready. The Compose health check uses it; point
your uptime monitor at it too.

## Logs

```bash
docker compose logs -f api worker
```
