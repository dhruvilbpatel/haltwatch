"""The demo runner: runs one demo agent on a timer, with the key from the seed."""

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

import pytest

RUNNER = Path(__file__).resolve().parents[3] / "deploy" / "demo" / "runner.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("demo_runner", RUNNER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner() -> ModuleType:
    return _load()


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    """Secrets with a key, one fake venv ("fake") and one fake sample ("fake")."""
    if os.name != "posix":
        # The runner only runs in the Linux demo containers: venvs/<name>/bin/python and
        # POSIX signals. Windows also needs admin rights for the symlink below.
        pytest.skip("the demo runner's venv layout and signals are POSIX-only")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "api_key").write_text("hwk_testkey\n")
    bindir = tmp_path / "venvs" / "fake" / "bin"
    bindir.mkdir(parents=True)
    (bindir / "python").symlink_to(sys.executable)
    sample = tmp_path / "samples" / "fake"
    sample.mkdir(parents=True)
    (sample / "agent.py").write_text(
        "import os, sys, time\n"
        "print('key=' + os.environ.get('HALTWATCH_API_KEY', ''), flush=True)\n"
        "print('pid=' + str(os.getpid()), flush=True)\n"
        "mode = sys.argv[1]\n"
        "if mode == 'sleep':\n"
        "    time.sleep(30)\n"
        "elif mode == 'count':\n"
        "    open(sys.argv[2], 'a').write('x')\n"
        "    sys.exit(0)\n"
        "else:\n"
        "    sys.exit(int(mode))\n"
    )
    return {
        "secrets": secrets,
        "venvs": tmp_path / "venvs",
        "samples": tmp_path / "samples",
        "tmp": tmp_path,
    }


def _argv(layout: dict[str, Path], *extra: str, child: tuple[str, ...]) -> list[str]:
    return [
        "--sample",
        "fake",
        "--secrets",
        str(layout["secrets"]),
        "--venvs",
        str(layout["venvs"]),
        "--samples",
        str(layout["samples"]),
        *extra,
        "--",
        *child,
    ]


def test_the_runner_passes_the_key_and_reports_the_exit(
    runner: ModuleType, layout: dict[str, Path], capfd: pytest.CaptureFixture[str]
) -> None:
    code = runner.main(_argv(layout, child=("3",)))
    out = capfd.readouterr().out
    assert code == 3
    assert "key=hwk_testkey" in out
    assert "exit 3 (stopped by Haltwatch)" in out


@pytest.mark.parametrize("content", [None, "  \n"])
def test_a_missing_or_empty_key_stops_with_2(
    runner: ModuleType,
    layout: dict[str, Path],
    capfd: pytest.CaptureFixture[str],
    content: str | None,
) -> None:
    key = layout["secrets"] / "api_key"
    if content is None:
        key.unlink()
    else:
        key.write_text(content)
    marker = layout["tmp"] / "ran"
    code = runner.main(_argv(layout, child=("count", str(marker))))
    out = capfd.readouterr().out
    assert code == 2
    assert f"no API key in {layout['secrets']}/api_key yet: is the seed finished?" in out
    assert not marker.exists()


def test_a_bad_setup_exit_stops_the_loop(
    runner: ModuleType, layout: dict[str, Path], capfd: pytest.CaptureFixture[str]
) -> None:
    code = runner.main(_argv(layout, "--every", "0.01", child=("2",)))
    out = capfd.readouterr().out
    assert code == 2
    assert out.count("exit 2 (bad setup)") == 1


def test_every_repeats(
    runner: ModuleType, layout: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = layout["tmp"] / "runs"
    calls = {"n": 0}

    def fake_sleep(_seconds: float) -> None:
        calls["n"] += 1
        if calls["n"] >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(runner.time, "sleep", fake_sleep)
    with pytest.raises(KeyboardInterrupt):
        runner.main(_argv(layout, "--every", "0.01", child=("count", str(marker))))
    assert marker.read_text() == "xxx"


def test_kill_after_kills_the_child(
    runner: ModuleType, layout: dict[str, Path], capfd: pytest.CaptureFixture[str]
) -> None:
    start = time.monotonic()
    code = runner.main(_argv(layout, "--kill-after", "0.5", child=("sleep",)))
    out = capfd.readouterr().out
    assert time.monotonic() - start < 3
    assert code == -9
    assert "exit -9 (killed after 0.5 s)" in out


def test_sigterm_stops_the_child(layout: dict[str, Path]) -> None:
    proc = subprocess.Popen(
        [sys.executable, str(RUNNER), *_argv(layout, child=("sleep",))],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().startswith("key=")
    pid = int(proc.stdout.readline().split("=")[1])
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=5) == 0
    deadline = time.monotonic() + 5
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, "the child is still running"
        time.sleep(0.05)


def test_a_missing_venv_stops_with_2(
    runner: ModuleType, layout: dict[str, Path], capfd: pytest.CaptureFixture[str]
) -> None:
    (layout["venvs"] / "fake" / "bin" / "python").unlink()
    code = runner.main(_argv(layout, "--every", "0.01", child=("0",)))
    out = capfd.readouterr().out
    assert code == 2
    assert out.count("\n") == 1
    assert f"{layout['venvs']}/fake/bin/python" in out


def test_a_missing_script_stops_with_2(
    runner: ModuleType, layout: dict[str, Path], capfd: pytest.CaptureFixture[str]
) -> None:
    (layout["samples"] / "fake" / "agent.py").unlink()
    code = runner.main(_argv(layout, "--every", "0.01", child=("0",)))
    out = capfd.readouterr().out
    assert code == 2
    assert out.count("\n") == 1
    assert f"{layout['samples']}/fake/agent.py" in out


def test_main_restores_the_signal_handlers(runner: ModuleType, layout: dict[str, Path]) -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    runner.main(_argv(layout, child=("0",)))
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_an_interpreter_that_cannot_start_stops_with_2(
    runner: ModuleType, layout: dict[str, Path], capfd: pytest.CaptureFixture[str]
) -> None:
    python = layout["venvs"] / "fake" / "bin" / "python"
    python.unlink()
    python.write_text("not a program\n")
    python.chmod(0o644)
    code = runner.main(_argv(layout, "--every", "0.01", child=("0",)))
    out = capfd.readouterr().out
    assert code == 2
    assert out.count("\n") == 1
    assert f"cannot start {python}" in out
