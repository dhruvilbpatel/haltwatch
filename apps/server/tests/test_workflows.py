"""The GitHub workflows: CI runs on every push and pull request, and a release tag publishes."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"


def _load(name: str) -> dict[Any, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _env_name(job: dict[str, Any]) -> str | None:
    env = job.get("environment")
    if isinstance(env, dict):
        return str(env["name"])
    return env if isinstance(env, str) else None


def _release_version() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "release_version", ROOT / "scripts" / "release_version.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_ci_runs_on_push_and_pr() -> None:
    on = _load("ci.yml")[True]  # PyYAML reads the key `on` as True
    assert {"push", "pull_request", "workflow_call"} <= set(on)


def test_adapters_check_runs_weekly() -> None:
    on = _load("adapters-latest.yml")[True]
    assert on["schedule"] == [{"cron": "0 6 * * 1"}]


def test_release_runs_on_version_tags_after_the_checks() -> None:
    release = _load("release.yml")
    assert release[True] == {"push": {"tags": ["v*"]}}
    jobs = release["jobs"]
    assert jobs["checks"]["uses"] == "./.github/workflows/ci.yml"
    assert "checks" in jobs["images"]["needs"]


def test_release_runs_one_at_a_time_per_tag() -> None:
    # A second run of the same tag waits; a half-done publish is never cancelled.
    concurrency = _load("release.yml")["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_release_workflow_matches_pypi_publishers() -> None:
    jobs = _load("release.yml")["jobs"]
    by_env = {_env_name(job): job for job in jobs.values() if _env_name(job)}
    assert {"pypi", "testpypi"} <= by_env.keys()
    assert all(job["permissions"]["id-token"] == "write" for job in by_env.values())
    assert "test.pypi.org" in str(by_env["testpypi"]["steps"])
    assert "test.pypi.org" not in str(by_env["pypi"]["steps"])


def test_release_builds_both_platforms() -> None:
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "linux/amd64,linux/arm64" in text and "imagetools inspect" in text
    assert "ghcr.io/dhruvilbpatel/haltwatch" in text
    assert "ghcr.io/dhruvilbpatel/haltwatch-demo-agents" in text


@pytest.mark.parametrize(
    ("tag", "version", "rc"),
    [
        ("v0.1.0", "0.1.0", False),
        ("v0.1.0-rc.1", "0.1.0rc1", True),
        ("v2.10.3-rc.12", "2.10.3rc12", True),
    ],
)
def test_release_tag_maps_to_the_package_version(tag: str, version: str, rc: bool) -> None:
    assert _release_version().tag_version(tag) == (version, rc)


@pytest.mark.parametrize("tag", ["0.1.0", "v0.1", "v0.1.0-beta.1", "v0.1.0rc1", "vX"])
def test_release_rejects_a_malformed_tag(tag: str) -> None:
    with pytest.raises(ValueError):
        _release_version().tag_version(tag)


def test_release_checks_tag_matches_version(tmp_path: Path) -> None:
    module = _release_version()
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "haltwatch"\nversion = "0.1.0"\n')
    with pytest.raises(ValueError, match=r"0\.2\.0"):
        module.check(pyproject, "v0.2.0")
    assert module.check(pyproject, "v0.1.0") == "0.1.0"
    assert pyproject.read_text().count('version = "0.1.0"') == 1
    assert module.check(pyproject, "v0.1.0-rc.2") == "0.1.0rc2"
    assert 'version = "0.1.0rc2"' in pyproject.read_text()


def test_publish_jobs_can_read_the_private_repo() -> None:
    # A job-level permissions block drops every unlisted scope to none, checkout included.
    jobs = _load("release.yml")["jobs"]
    for name in ("pypi", "testpypi"):
        assert jobs[name]["permissions"] == {"contents": "read", "id-token": "write"}, name


def test_ci_jobs_sync_every_package_before_uv_run() -> None:
    # A bare `uv run` installs only the workspace root, without the server and SDK packages.
    for name, job in _load("ci.yml")["jobs"].items():
        runs = [str(step.get("run", "")) for step in job.get("steps", [])]
        first_uv_run = next((i for i, run in enumerate(runs) if "uv run" in run), None)
        if first_uv_run is None:
            continue
        synced = any("uv sync" in run or "matrix.sync" in run for run in runs[:first_uv_run])
        assert synced, f"job {name} runs `uv run` before any `uv sync`"


def test_setup_uv_is_pinned_to_an_exact_release() -> None:
    # setup-uv stopped moving its major tags after v7, so `@v10` resolves to nothing.
    import re

    for name in ("ci.yml", "release.yml"):
        for job in _load(name)["jobs"].values():
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if uses.startswith("astral-sh/setup-uv@"):
                    version = uses.split("@", 1)[1]
                    major = int(version.lstrip("v").split(".")[0])
                    assert major <= 7 or re.fullmatch(r"v\d+\.\d+\.\d+", version), (name, uses)
