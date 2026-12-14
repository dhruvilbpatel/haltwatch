# Builds the Haltwatch server image: API, worker and the dashboard's static files.
# Build context: the repo root.
FROM --platform=$BUILDPLATFORM node:24-slim AS dashboard
WORKDIR /dashboard
COPY apps/dashboard/package.json apps/dashboard/package-lock.json ./
RUN npm ci
COPY apps/dashboard ./
# The dashboard's type check covers a test that reads the server's shared tool-rule cases.
COPY apps/server/tests/data/tool_rule_cases.json /server/tests/data/tool_rule_cases.json
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.12.21 AS uv

FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY apps/server/pyproject.toml apps/server/pyproject.toml
COPY packages/sdk/pyproject.toml packages/sdk/pyproject.toml
RUN uv sync --locked --no-dev --package haltwatch-server --no-install-workspace
COPY apps/server apps/server
RUN uv sync --locked --no-dev --package haltwatch-server

FROM python:3.12-slim
RUN useradd --create-home --uid 1000 haltwatch
WORKDIR /app
COPY --from=build /app /app
COPY --from=dashboard /dashboard/dist /app/dashboard
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 HALTWATCH_DASHBOARD_DIST=/app/dashboard
# The demo's secrets volume mounts here; a new volume takes this directory's owner.
RUN mkdir -p /demo-secrets && chown haltwatch:haltwatch /demo-secrets
USER haltwatch
EXPOSE 8080
CMD ["haltwatch", "api"]
