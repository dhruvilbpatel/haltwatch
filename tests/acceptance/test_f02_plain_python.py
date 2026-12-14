"""F2: one install and two lines of setup connect a plain Python agent; runs, model calls and
tool calls appear in the dashboard within 5 seconds."""

import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import CheckStart, Owner
from stack import Stack

pytestmark = pytest.mark.acceptance
ID = "F2"
VISIBLE_WITHIN_S = 5.0
POLL_S = 0.25

# The whole agent. Its Haltwatch setup is the install plus two lines: haltwatch.init(...) and
# one `with haltwatch.run():`. The model is a stand-in that answers like the OpenAI client.
AGENT_SCRIPT = """\
import sys
from types import SimpleNamespace

import haltwatch

haltwatch.init(agent=sys.argv[1])


@haltwatch.tool
def lookup_order(order_id: str) -> dict[str, str]:
    return {"id": order_id, "status": "shipped"}


def fake_model(prompt: str) -> SimpleNamespace:
    usage = SimpleNamespace(prompt_tokens=120, completion_tokens=30)
    return SimpleNamespace(model="gpt-4o-mini", usage=usage, text=f"ok: {prompt}")


with haltwatch.run():
    with haltwatch.model_call(provider="openai", model="gpt-4o-mini") as call:
        call.record(fake_model("where is order A-1?"))
    print(lookup_order("A-1")["status"])
"""


def uv(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["uv", *args], cwd=cwd, capture_output=True, text=True, timeout=600, check=False
    )


def visible(owner: Owner, agent_name: str) -> dict[str, Any] | None:
    """The agent's finished run with its model and tool spans, once the dashboard API has
    all three; else None."""
    ws = f"/api/workspaces/{owner.workspace_id}"
    agents = owner.client.get(f"{ws}/agents", params={"limit": 200}).json()["items"]
    agent = next((a for a in agents if a["name"] == agent_name), None)
    if agent is None:
        return None
    runs = owner.client.get(f"{ws}/runs", params={"agent_id": agent["id"]}).json()["items"]
    if not runs or runs[0]["status"] != "succeeded":
        return None
    detail: dict[str, Any] = owner.client.get(f"{ws}/runs/{runs[0]['id']}").json()
    kinds = {span["kind"] for span in detail["spans"]}
    return detail if {"model", "tool"} <= kinds else None


def test_f2_plain_python_agent_visible_within_5_seconds(
    stack: Stack, owner: Owner, agent_key: str, check: CheckStart, tmp_path: Path
) -> None:
    clone = stack.clone_dir
    venv = clone / ".accept-f2-venv"
    python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")

    with check(
        ID, "A fresh `uv venv` in the clone, then `uv pip install <clone>/packages/sdk`"
    ) as c:
        made = uv("venv", "--python", "3.12", str(venv), cwd=clone)
        assert made.returncode == 0, made.stderr[-400:]
        installed = uv("pip", "install", "--python", str(python), "packages/sdk", cwd=clone)
        assert installed.returncode == 0, installed.stderr[-400:]
        version = subprocess.run(
            [str(python), "-c", "import haltwatch; print(haltwatch.__version__)"],
            capture_output=True, text=True, timeout=60, check=True,
        ).stdout.strip()  # fmt: skip
        c.evidence = f"haltwatch {version} installed from the clone into a new venv ({venv.name})"

    agent_name = f"accept-f2-{secrets.token_hex(3)}"
    script = tmp_path / "f2_agent.py"
    script.write_text(AGENT_SCRIPT)
    env = {"HALTWATCH_URL": stack.url, "HALTWATCH_API_KEY": agent_key, "PATH": "/usr/bin:/bin"}

    how = (
        "A script with haltwatch.init + one `with haltwatch.run():` makes a model and "
        "a tool call, then exits"
    )
    with check(ID, how) as c:
        ran = subprocess.run(
            [str(python), str(script), agent_name],
            env=env, capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
        ended = time.monotonic()
        assert ran.returncode == 0, f"exit {ran.returncode}: {ran.stderr[-400:]}"
        assert ran.stdout.strip() == "shipped"
        c.evidence = (
            f"agent {agent_name}: exit 0 with one model call (gpt-4o-mini) and one tool call"
        )

    how = (
        "The run, its model span and its tool span are readable through the "
        "dashboard API within 5 s of the script ending (polled every 250 ms)"
    )
    with check(ID, how) as c:
        detail = None
        while detail is None and time.monotonic() - ended < VISIBLE_WITHIN_S + 5:
            detail = visible(owner, agent_name)
            if detail is None:
                time.sleep(POLL_S)
        seconds = time.monotonic() - ended
        assert detail is not None, f"not visible after {seconds:.2f} s"
        run = detail["run"]
        c.evidence = (
            f"visible after {seconds:.2f} s (target < 5 s): run {run['id']} {run['status']}, "
            f"model_calls={run['model_calls']}, tool_calls={run['tool_calls']}, "
            f"spans {sorted(s['kind'] + ':' + s['name'] for s in detail['spans'])}"
        )
        assert seconds < VISIBLE_WITHIN_S, f"took {seconds:.2f} s"
        assert run["model_calls"] == 1 and run["tool_calls"] == 1
