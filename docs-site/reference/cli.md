# Server CLI

The server image ships a `haltwatch` command. With Compose, run it through the `api`
service:

```bash
docker compose run --rm api haltwatch <command>
```

| Command | What it does |
| --- | --- |
| `create-org --name NAME --owner-email EMAIL --workspace NAME [--password-stdin]` | Create an organization with its owner and first workspace. Prompts for the owner's password unless `--password-stdin` |
| `migrate` | Upgrade the database schema, then load bundled model prices if none exist. The `migrate` service runs it on every start |
| `api` | Run the API server (and the dashboard) |
| `worker` | Run the background worker |
| `demo-seed [--secrets-dir DIR]` | Create the demo organization, login, agent key and demo agents (used by the demo stack) |

Example, scripted:

```bash
printf '%s' "$OWNER_PASSWORD" | docker compose run --rm -T api \
  haltwatch create-org --name "Acme" --owner-email you@example.com --workspace Production --password-stdin
```

!!! note
    The `haltwatch` **command** belongs to the server image. The `haltwatch` **Python
    package** on PyPI is the SDK, and installs no command.
