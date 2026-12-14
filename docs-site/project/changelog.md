# Changelog

## 0.1.0 — 14 December 2026

The first public release.

- **Python SDK** on PyPI as [`haltwatch`](https://pypi.org/project/haltwatch/): runs, tools
  and model calls checked before they run; budget leases; pause, resume and kill; tool rules
  and approvals; fail-open and fail-closed modes.
- **Framework adapters** for LangChain / LangGraph, Pydantic AI, the OpenAI Agents SDK,
  Google ADK, CrewAI and the Claude Agent SDK.
- **OpenTelemetry ingest** (OTLP/HTTP, GenAI semantic conventions) for watch-only agents.
- **Server** image `ghcr.io/dhruvilbpatel/haltwatch` for linux/amd64 and linux/arm64: API,
  dashboard and worker, with a self-host Compose file.
- **Health checks** for dead agents, stuck runs, missed schedules and tool loops.
- **Telegram alerts** with action buttons.
- **Demo stack** with eight sample agents on fake models.
