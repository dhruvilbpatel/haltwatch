"""The self-host files people download: deploy/compose.yaml and deploy/.env.example."""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy" / "compose.yaml"
ENV_EXAMPLE = ROOT / "deploy" / ".env.example"
CONFIG = ROOT / "apps" / "server" / "src" / "haltwatch_server" / "config.py"
IMAGE = "ghcr.io/dhruvilbpatel/haltwatch:${HALTWATCH_VERSION:-latest}"
# Set by the image or the Compose file, or only used by tests: not for people to change.
INTERNAL = {
    "HALTWATCH_API_HOST",
    "HALTWATCH_API_PORT",
    "HALTWATCH_DASHBOARD_DIST",
    "HALTWATCH_WORKER_HEARTBEAT_FILE",
    "HALTWATCH_TELEGRAM_API_URL",
    "TEST_DATABASE_URL",
}


def _compose() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_selfhost_compose_is_portable() -> None:
    services = _compose()["services"]
    assert all("build" not in s for s in services.values())
    networks = _compose().get("networks") or {}
    assert not any((n or {}).get("external") for n in networks.values())
    for service in services.values():
        for volume in service.get("volumes", []):
            assert not str(volume).startswith(("/", ".", "~", "$")), volume  # named volumes only
    for name in ("migrate", "api", "worker"):
        assert services[name]["image"] == IMAGE
    assert services["api"]["ports"] == ["127.0.0.1:${HALTWATCH_PORT:-8080}:8080"]


def test_selfhost_compose_requires_secrets() -> None:
    assert "${POSTGRES_PASSWORD:?" in COMPOSE.read_text(encoding="utf-8")


def test_bundled_postgres_on_by_default_and_optional() -> None:
    services = _compose()["services"]
    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert services["postgres"]["profiles"] == ["bundled-db"]
    assert re.search(r"^COMPOSE_PROFILES=bundled-db$", env, re.M)
    assert services["migrate"]["depends_on"]["postgres"]["required"] is False


def test_env_example_documents_cookie_secure() -> None:
    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert re.search(r"^HALTWATCH_COOKIE_SECURE=false$", env, re.M)
    assert "https" in env.lower()


def test_env_example_covers_every_setting() -> None:
    env = ENV_EXAMPLE.read_text(encoding="utf-8")
    settings = set(re.findall(r'validation_alias="([A-Z_]+)"', CONFIG.read_text(encoding="utf-8")))
    missing = {s for s in settings - INTERNAL if not re.search(rf"^#? ?{s}=", env, re.M)}
    assert missing == set()


def test_env_example_promises_no_lan_access() -> None:
    # The port is bound to 127.0.0.1, so a LAN address can't reach it without a proxy.
    assert "LAN" not in (ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")


def test_dashboard_stage_builds_on_the_build_platform() -> None:
    # Its output is plain JS, so arm64 releases needn't run npm under emulation.
    dockerfile = (ROOT / "apps" / "server" / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM --platform=$BUILDPLATFORM node:24-slim AS dashboard" in dockerfile
