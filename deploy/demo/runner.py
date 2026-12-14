"""Runs one demo agent on a timer inside the agents container (standard library only).

    python runner.py --sample langgraph --every 120 -- --scenario normal
    python runner.py --sample plain_python:looper --every 600 --kill-after 20

The sample's script is <samples>/<NAME>/agent.py; plain_python:<script> runs
<samples>/plain_python/<script>.py in the pydantic_ai environment. Everything after
"--" goes to the sample. Exit code 2 (bad setup) stops the loop, so a broken demo
fails loudly instead of restarting forever. SIGTERM and SIGINT are passed to the
child, then the runner exits 0.
"""

import argparse
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType

_stopping = False
_child: subprocess.Popen[bytes] | None = None


def _forward(signum: int, _frame: FrameType | None) -> None:
    global _stopping
    _stopping = True
    child = _child
    if child is not None and child.poll() is None:
        child.send_signal(signum)


def _meaning(code: int, kill_after: float | None) -> str:
    if code == 0:
        return "finished"
    if code == 2:
        return "bad setup"
    if code == 3:
        return "stopped by Haltwatch"
    if code == 4:
        return "denied"
    if code < 0 and kill_after is not None and code == -signal.SIGKILL:
        return f"killed after {kill_after:g} s"
    return "failed"


def run_once(cmd: list[str], env: dict[str, str], kill_after: float | None) -> int:
    """Run the command once; kill it if it outlives kill_after. Returns its exit code."""
    global _child
    proc = subprocess.Popen(cmd, env=env)
    _child = proc
    try:
        if _stopping:  # a signal arrived before the child existed
            proc.terminate()
        try:
            return proc.wait(timeout=kill_after)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()
    finally:
        _child = None


def _say(agent: str, code: int, kill_after: float | None) -> None:
    stamp = time.strftime("%H:%M:%S")
    print(f"{stamp} {agent} exit {code} ({_meaning(code, kill_after)})", flush=True)


def main(argv: list[str] | None = None) -> int:
    global _stopping
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0] if __doc__ else None)
    parser.add_argument("--sample", required=True)
    parser.add_argument("--every", type=float, default=None, help="seconds between runs")
    parser.add_argument("--kill-after", type=float, default=None, help="kill a run after N s")
    parser.add_argument("--secrets", default="/demo-secrets")
    parser.add_argument("--venvs", default="/venvs")
    parser.add_argument("--samples", default="/repo/examples/demo-agents")
    parser.add_argument("sample_args", nargs="*")
    args = parser.parse_args(argv)

    name, _, script = args.sample.partition(":")
    if name == "plain_python":
        env_name, path = "pydantic_ai", Path(args.samples) / name / f"{script or 'agent'}.py"
    else:
        env_name, path = name, Path(args.samples) / name / "agent.py"
    python = Path(args.venvs) / env_name / "bin" / "python"

    key_file = Path(args.secrets) / "api_key"
    try:
        key = key_file.read_text().strip()
    except OSError:
        key = ""
    if not key:
        print(f"no API key in {key_file} yet: is the seed finished?", flush=True)
        return 2

    env = dict(os.environ)
    env["HALTWATCH_API_KEY"] = key
    env.setdefault("HALTWATCH_URL", "http://api:8080")
    for missing in (python, path):
        if not missing.is_file():
            print(f"{missing} is missing: is the demo image built?", flush=True)
            return 2
    cmd = [str(python), str(path), *args.sample_args]

    _stopping = False
    old_term = signal.signal(signal.SIGTERM, _forward)
    old_int = signal.signal(signal.SIGINT, _forward)
    try:
        return _loop(args.sample, cmd, env, args.every, args.kill_after)
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)


def _loop(
    agent: str, cmd: list[str], env: dict[str, str], every: float | None, kill_after: float | None
) -> int:
    while True:
        try:
            code = run_once(cmd, env, kill_after)
        except OSError as exc:
            print(f"cannot start {cmd[0]}: {exc}", flush=True)
            return 2
        _say(agent, code, kill_after)
        if _stopping:
            return 0
        if code == 2 or every is None:
            return code
        # Sleep in slices of at most half a second so a signal ends the wait quickly.
        slices = max(1, math.ceil(every / 0.5))
        for _ in range(slices):
            if _stopping:
                break
            time.sleep(every / slices)
        if _stopping:
            return 0


if __name__ == "__main__":
    sys.exit(main())
