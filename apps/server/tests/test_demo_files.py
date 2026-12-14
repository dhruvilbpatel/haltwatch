"""The demo stack's files: deploy/demo/compose.yaml and demo.sh."""

import os
import shutil
import socket
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from haltwatch_server.demo.agents import DEMO_AGENTS

ROOT = Path(__file__).resolve().parents[3]
COMPOSE = ROOT / "deploy" / "demo" / "compose.yaml"
ACCEPT = ROOT / "deploy" / "demo" / "compose.accept.yaml"
DEMO_SH = ROOT / "demo.sh"
LOGIN = ROOT / "deploy" / "demo" / "demo-login.txt"
CORE = {"postgres", "migrate", "seed", "api", "worker"}

FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "{log}"
case "$*" in
  "info"*) exit {info_exit} ;;
  "compose version --short") echo "2.29.1"; exit 0 ;;
  "compose "*" build") exit {build_exit} ;;
  "image inspect "*) exit {inspect_exit} ;;
esac
exit 0
"""


def _compose() -> dict[str, Any]:
    data = yaml.safe_load(COMPOSE.read_text())
    assert isinstance(data, dict)
    return data


def _services() -> dict[str, dict[str, Any]]:
    services = _compose()["services"]
    assert isinstance(services, dict)
    return services


def _command(service: dict[str, Any]) -> list[str]:
    command = service["command"]
    return command.split() if isinstance(command, str) else [str(part) for part in command]


@pytest.fixture
def fake_docker(tmp_path: Path) -> "FakeDocker":
    if os.name != "posix":
        pytest.skip("runs demo.sh and a fake docker shell script, which need a POSIX shell")
    return FakeDocker(tmp_path)


class FakeDocker:
    def __init__(self, tmp_path: Path) -> None:
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.log = tmp_path / "docker.log"
        self.log.touch()
        self.write(info_exit=0)

    def write(self, *, info_exit: int, build_exit: int = 0, inspect_exit: int = 0) -> None:
        script = self.bin / "docker"
        script.write_text(
            FAKE_DOCKER.format(
                log=self.log,
                info_exit=info_exit,
                build_exit=build_exit,
                inspect_exit=inspect_exit,
            )
        )
        script.chmod(0o755)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        full_env = dict(os.environ)
        full_env["PATH"] = f"{self.bin}{os.pathsep}{full_env['PATH']}"
        full_env.pop("HALTWATCH_DEMO_PROJECT", None)
        full_env.pop("COMPOSE_FILE", None)
        full_env.update(env)
        return subprocess.run(
            [str(DEMO_SH), *args],
            cwd=ROOT,
            env=full_env,
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def kept_login(tmp_path: Path) -> Iterator[None]:
    """A real login from an earlier ./demo.sh up is moved aside and put back afterwards."""
    kept = tmp_path / "kept-login"
    if LOGIN.exists():
        shutil.move(LOGIN, kept)
    try:
        yield
    finally:
        LOGIN.unlink(missing_ok=True)
        if kept.exists():
            shutil.move(kept, LOGIN)


def test_the_demo_env_files_are_ignored() -> None:
    for path in ("deploy/demo/.env", "deploy/demo/demo-login.txt"):
        result = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT)
        assert result.returncode == 0, f"{path} is not git-ignored"


def test_demo_script_is_executable_in_git() -> None:
    # Windows checkouts ignore file modes, so a lost +x bit only shows up on Linux and macOS.
    staged = subprocess.run(
        ["git", "ls-files", "-s", "demo.sh"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert staged.startswith("100755"), f"demo.sh is not executable in git: {staged!r}"


def test_every_demo_agent_with_a_runner_has_a_service() -> None:
    services = _services()
    agents = {name: svc for name, svc in services.items() if name not in CORE}
    expected = {agent.name for agent in DEMO_AGENTS} - {"nightly-report"}
    assert set(agents) == expected
    for name, service in agents.items():
        command = _command(service)
        assert "--agent" in command, name
        assert command[command.index("--agent") + 1] == name


def test_the_demo_stack_is_self_contained() -> None:
    compose = _compose()
    services = _services()
    for section in ("networks", "volumes"):
        for name, item in (compose.get(section) or {}).items():
            assert not (item or {}).get("external"), f"{section} {name} is external"
    assert set(compose["volumes"]) == {"pgdata", "secrets"}
    assert "ports" not in services["postgres"]
    published = {name: svc["ports"] for name, svc in services.items() if svc.get("ports")}
    assert published == {"api": ["127.0.0.1:${HALTWATCH_DEMO_PORT:-8180}:8080"]}

    def limit(name: str) -> str | None:
        deploy = services[name].get("deploy") or {}
        value = ((deploy.get("resources") or {}).get("limits") or {}).get("memory")
        return None if value is None else str(value)

    assert limit("postgres") == "1g"
    assert limit("api") == "512m"
    assert limit("worker") == "256m"
    for name in set(services) - CORE:
        assert limit(name) == "256m", name


def test_the_demo_profiles() -> None:
    services = _services()
    assert services["runaway"].get("profiles") == ["video"]
    assert services["support-crewai"].get("profiles") == ["all"]
    for name in set(services) - {"runaway", "support-crewai"}:
        assert not services[name].get("profiles"), name


@pytest.mark.parametrize(
    ("version", "ok"),
    [
        ("v5.6.0", True),
        ("2.29.1-desktop.1", True),
        ("2.24.0", True),
        ("2.20.3", False),
        ("1.29.2", False),
        ("", False),
    ],
)
def test_compose_versions(fake_docker: FakeDocker, version: str, ok: bool) -> None:
    result = fake_docker.run("_compose-version-ok", version)
    assert (result.returncode == 0) is ok, result
    assert result.returncode in (0, 1)
    assert result.stdout == ""


def test_reset_refuses_a_foreign_project(fake_docker: FakeDocker) -> None:
    result = fake_docker.run("reset", "--yes", HALTWATCH_DEMO_PROJECT="haltwatch")
    assert result.returncode != 0
    assert "refusing" in (result.stdout + result.stderr)
    assert not any(" down" in call or call.startswith("down") for call in fake_docker.calls())


def test_login_prints_only_the_path(fake_docker: FakeDocker, tmp_path: Path) -> None:
    # A real login from an earlier ./demo.sh up is moved aside and put back afterwards.
    kept = tmp_path / "kept-login"
    if LOGIN.exists():
        shutil.move(LOGIN, kept)
    LOGIN.write_text("SECRET-MARKER\n")
    try:
        result = fake_docker.run("login")
    finally:
        LOGIN.unlink()
        if kept.exists():
            shutil.move(kept, LOGIN)
    output = result.stdout + result.stderr
    assert result.returncode == 0
    assert "deploy/demo/demo-login.txt" in output
    assert "SECRET-MARKER" not in output


def test_up_stops_when_docker_is_not_running(fake_docker: FakeDocker) -> None:
    fake_docker.write(info_exit=1)
    result = fake_docker.run("up")
    assert result.returncode != 0
    assert "Docker is not running" in (result.stdout + result.stderr)
    assert not any("compose" in call and " up" in call for call in fake_docker.calls())


def test_reset_gets_the_images_before_it_deletes(fake_docker: FakeDocker, kept_login: None) -> None:
    fake_docker.run("reset", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    calls = fake_docker.calls()
    pulls = [i for i, call in enumerate(calls) if " pull " in f"{call} "]
    downs = [i for i, call in enumerate(calls) if " down " in f"{call} "]
    assert pulls and downs, calls
    assert pulls[0] < downs[0], calls
    ups = [i for i, call in enumerate(calls) if " up " in f"{call} "]
    assert ups and downs[0] < ups[0], calls


def test_reset_keeps_the_data_when_the_build_fails(
    fake_docker: FakeDocker, kept_login: None
) -> None:
    LOGIN.write_text("KEPT\n")
    fake_docker.write(info_exit=0, build_exit=1)
    result = fake_docker.run("reset", "--build", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    assert result.returncode != 0
    assert "Building the demo images failed" in result.stderr
    calls = fake_docker.calls()
    assert any(call.endswith(" build") for call in calls), calls
    assert not any(" down " in f"{call} " for call in calls), calls
    assert LOGIN.read_text() == "KEPT\n"


def test_repeating_agents_restart_a_few_times_and_once_only_agents_never() -> None:
    # A runner exiting 2 (no API key yet, or a sample that cannot run) must end up exited,
    # not restarted forever.
    for name, service in _services().items():
        if name in CORE:
            continue
        expected = "on-failure:3" if "--every" in _command(service) else "no"
        assert service.get("restart") == expected, name


def test_a_core_service_waits_for_the_seed() -> None:
    # Without a dependent, `up --wait` can count the seed's exit 0 as a failure.
    services = _services()
    dependents = [
        name
        for name in CORE - {"seed"}
        if ((services[name].get("depends_on") or {}).get("seed") or {}).get("condition")
        == "service_completed_successfully"
    ]
    assert dependents, "no core service depends on the seed"


def test_the_acceptance_overlay_keeps_fake_telegram_before_the_worker() -> None:
    overlay = yaml.safe_load(ACCEPT.read_text())
    services = overlay["services"]
    assert "fake-telegram" in services
    worker_deps = services["worker"]["depends_on"]
    assert worker_deps["fake-telegram"]["condition"] == "service_started"


def test_demo_uses_published_images() -> None:
    data = _compose()
    assert (
        data["x-server"]["image"] == "ghcr.io/dhruvilbpatel/haltwatch:${HALTWATCH_VERSION:-latest}"
    )
    assert (
        data["x-agent"]["image"]
        == "ghcr.io/dhruvilbpatel/haltwatch-demo-agents:${HALTWATCH_VERSION:-latest}"
    )


def test_up_pulls_the_published_images_and_builds_nothing_it_got(
    fake_docker: FakeDocker, kept_login: None
) -> None:
    fake_docker.run("up", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    calls = fake_docker.calls()
    pulls = [call for call in calls if " pull " in f"{call} "]
    assert pulls and "--ignore-pull-failures" in pulls[0], calls
    assert not any(call.endswith(" build") for call in calls), calls


def test_up_shows_pull_progress(fake_docker: FakeDocker, kept_login: None) -> None:
    # The first pull downloads large images; hiding its progress makes the demo look frozen.
    fake_docker.run("up", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    pulls = [call for call in fake_docker.calls() if " pull " in f"{call} "]
    assert pulls and "--quiet" not in pulls[0], pulls


def test_up_builds_what_it_could_not_pull(fake_docker: FakeDocker, kept_login: None) -> None:
    fake_docker.write(info_exit=0, inspect_exit=1)  # the images aren't there after the pull
    fake_docker.run("up", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    assert any(call.endswith(" build") for call in fake_docker.calls())


def test_up_build_builds_from_source_and_pulls_nothing(
    fake_docker: FakeDocker, kept_login: None
) -> None:
    fake_docker.run("up", "--build", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    calls = fake_docker.calls()
    assert any(call.endswith(" build") for call in calls), calls
    assert not any(" pull " in f"{call} " for call in calls), calls


def test_up_all_builds_the_crewai_agents_image(fake_docker: FakeDocker, kept_login: None) -> None:
    # The published agents image has no CrewAI, so --all builds that one image locally.
    fake_docker.run("up", "--all", "--yes", HALTWATCH_DEMO_PORT=str(_free_port()))
    calls = fake_docker.calls()
    assert any(call.endswith(" build support-langgraph") for call in calls), calls
