# Contributing

Bug reports, fixes and new framework adapters are all welcome. For a large change,
[open an issue](https://github.com/dhruvilbpatel/haltwatch/issues) first so we can agree on
the approach before you write it.

## Development setup

You need [uv](https://docs.astral.sh/uv/), Node 24, Docker, and Postgres 18 or newer (the
schema uses `uuidv7()`).

```bash
git clone https://github.com/dhruvilbpatel/haltwatch.git
cd haltwatch
uv sync --all-packages
(cd apps/dashboard && npm ci)
```

Start a Postgres for development, with a second database for the tests:

```bash
docker run -d --name haltwatch-dev-db -p 127.0.0.1:5432:5432 \
    -e POSTGRES_USER=haltwatch -e POSTGRES_PASSWORD=haltwatch -e POSTGRES_DB=haltwatch postgres:18
docker exec haltwatch-dev-db createdb -U haltwatch haltwatch_test
```

Copy `.env.example` to `.env` and put that password in both URLs. Then:

```bash
uv run haltwatch migrate        # create the schema
uv run haltwatch create-org --name Dev --owner-email you@example.com --workspace Main
uv run haltwatch api            # http://localhost:8080
uv run haltwatch worker         # health checks and alerts, in a second terminal
(cd apps/dashboard && npm run dev)   # the dashboard with hot reload; /api goes to the API
```

`./demo.sh up --build` runs the whole demo from your checkout, which is the quickest way to
see a change end to end.

## Layout

| Path | What it is |
| --- | --- |
| `apps/server` | The API, worker and CLI (`haltwatch_server`): FastAPI, SQLAlchemy, Alembic |
| `apps/dashboard` | The dashboard: React, Vite, TypeScript |
| `packages/sdk` | The Python SDK published to PyPI as `haltwatch` |
| `examples/demo-agents` | The sample agents the demo runs, one per framework |
| `deploy` | The self-host Compose file, and the demo stack in `deploy/demo` |
| `tests/acceptance`, `scripts/acceptance` | The end-to-end acceptance run against a fresh demo |
| `docs-site`, `mkdocs.yml` | This documentation site |

## Checks

CI runs these on every pull request; run them before you push:

```bash
uv run ruff check
uv run ruff format --check
uv run mypy apps/server/src packages/sdk/src scripts/demo_timeline.py
shellcheck demo.sh
uv run pytest
cd apps/dashboard && npm run lint && npm run typecheck && npm test && npm run build
```

Database tests need `TEST_DATABASE_URL`, pointing at a database whose name ends in `_test`;
without it they are skipped.

## Working on these docs

```bash
pip install -r docs-site/requirements.txt
mkdocs serve          # http://127.0.0.1:8000, reloads as you edit
mkdocs build --strict # what CI runs
```

Pages live in `docs-site/`. The API reference is generated from the SDK's docstrings, so
improving a docstring improves the docs. Every push to `master` that touches the docs or the
SDK publishes the site.

## Pull requests

- One change per pull request, with a test that fails without it.
- Keep the SDK safe to embed: it must never raise its own errors into an agent.
- Update the README, ARCHITECTURE.md or these docs when you change behaviour they describe.
- Describe what changed and why, and how you checked it.

By contributing you agree that your work is released under the MIT licence.
