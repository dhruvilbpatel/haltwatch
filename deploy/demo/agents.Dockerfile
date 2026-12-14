# The demo agents image: one virtual environment per sample, built from each sample's uv.lock.
# Build context: the repo root (deploy/demo/compose.yaml). CrewAI's environment is large, so it
# is only built with --build-arg WITH_CREWAI=1 (./demo.sh up --all).
FROM ghcr.io/astral-sh/uv:0.12.21 AS uv

FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
ARG WITH_CREWAI=0
# The samples' path sources point at ../../../packages/sdk, so keep the repo layout under /repo.
COPY packages/sdk /repo/packages/sdk
COPY examples/demo-agents/langgraph/pyproject.toml examples/demo-agents/langgraph/uv.lock /repo/examples/demo-agents/langgraph/
COPY examples/demo-agents/pydantic_ai/pyproject.toml examples/demo-agents/pydantic_ai/uv.lock /repo/examples/demo-agents/pydantic_ai/
COPY examples/demo-agents/openai_agents/pyproject.toml examples/demo-agents/openai_agents/uv.lock /repo/examples/demo-agents/openai_agents/
COPY examples/demo-agents/google_adk/pyproject.toml examples/demo-agents/google_adk/uv.lock /repo/examples/demo-agents/google_adk/
COPY examples/demo-agents/claude_agent/pyproject.toml examples/demo-agents/claude_agent/uv.lock /repo/examples/demo-agents/claude_agent/
COPY examples/demo-agents/crewai/pyproject.toml examples/demo-agents/crewai/uv.lock /repo/examples/demo-agents/crewai/
RUN --mount=type=cache,target=/root/.cache/uv \
    set -e; \
    samples="langgraph pydantic_ai openai_agents google_adk claude_agent"; \
    if [ "$WITH_CREWAI" = "1" ]; then samples="$samples crewai"; fi; \
    for s in $samples; do \
        UV_PROJECT_ENVIRONMENT=/venvs/$s uv sync --locked --no-dev --project /repo/examples/demo-agents/$s; \
    done

FROM python:3.12-slim
RUN useradd --create-home --uid 1000 demo \
    && mkdir -p /demo-secrets && chown demo:demo /demo-secrets
COPY --from=build /venvs /venvs
COPY packages/sdk /repo/packages/sdk
COPY examples/demo-agents /repo/examples/demo-agents
COPY deploy/demo/runner.py /demo/runner.py
ENV PYTHONUNBUFFERED=1
WORKDIR /demo
USER demo
CMD ["python", "/demo/runner.py", "--help"]
