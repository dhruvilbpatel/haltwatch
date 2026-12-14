"""The fresh-install acceptance run.

    uv run python scripts/acceptance/fresh_install.py [--ref HEAD] [--cold] [--keep]
        [--report PATH] [--only F1,F2,...]

Clones --ref into a temporary directory, starts the one-command demo there under a throwaway
Compose project (haltwatch-accept-<6 hex>, free ports, empty volumes) with a fake Telegram,
links the demo owner to it, runs tests/acceptance from THIS checkout against the stack, writes
the report, and tears everything down (images stay, as cache). It never touches the `haltwatch`
or `haltwatch-demo` projects or port 8080, and it prints no key or password.

Exit code: 0 when every check passed and the stack is gone; 1 otherwise; 2 when it refused to
start (a leftover haltwatch-accept-* container or volume, or a bad option).
"""

import argparse
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
ACCEPTANCE = REPO / "tests" / "acceptance"
sys.path.insert(0, str(ACCEPTANCE))

import measure  # noqa: E402  (scripts/acceptance/measure.py)

import report  # noqa: E402  (tests/acceptance isn't a package)
from stack import (  # noqa: E402
    COMPOSE_FILES,
    PROJECT_PREFIX,
    FakeTelegramClient,
    Stack,
    check_project,
    read_login,
    sign_in,
)

FIRST_RUN_TIMEOUT_S = 300


@dataclass
class Run:
    """What happened, for the report."""

    project: str
    ref: str
    commit: str = "?"
    started: datetime = field(default_factory=lambda: datetime.now(UTC))
    notes: list[str] = field(default_factory=list)
    header: list[tuple[str, str]] = field(default_factory=list)
    pytest_code: int | None = None
    teardown_ok: bool | None = None


def say(text: str) -> None:
    print(f"[accept] {text}", flush=True)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def docker_lines(*args: str) -> list[str]:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=True)
    return [line for line in done.stdout.splitlines() if line.strip()]


def leftovers(prefix: str) -> list[str]:
    """Containers, volumes and networks whose name starts with the prefix."""
    found = [f"container {n}" for n in docker_lines("ps", "-a", "--format", "{{.Names}}")] + [
        f"volume {n}" for n in docker_lines("volume", "ls", "--format", "{{.Name}}")
    ]
    found += [f"network {n}" for n in docker_lines("network", "ls", "--format", "{{.Name}}")]
    return [item for item in found if item.split(" ", 1)[1].startswith(prefix)]


def stream(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log: Path,
    secrets: report.Secrets | None = None,
) -> int:
    """Run a command, copying its output to the terminal and the log (scrubbed of known
    secrets, and of anything key-shaped)."""
    scrub = (secrets or report.Secrets()).scrub
    with log.open("a") as handle:
        handle.write(f"\n$ {' '.join(cmd)}\n")
        handle.flush()
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = scrub(raw)
            sys.stdout.write(line)
            handle.write(line)
        return proc.wait()


def first_run_seconds(stack: Stack, login: Path, t0: float) -> tuple[float, str]:
    """Seconds from t0 until the API lists a run; and that run's agent and status."""
    deadline = time.monotonic() + FIRST_RUN_TIMEOUT_S
    with httpx.Client(base_url=stack.url, timeout=10) as client:
        workspace = sign_in(client, login)
        while True:
            runs = client.get(f"/api/workspaces/{workspace}/runs", params={"limit": 1})
            runs.raise_for_status()
            if runs.json()["items"]:
                first = runs.json()["items"][0]
                return time.monotonic() - t0, f"run {first['id']} ({first['status']})"
            if time.monotonic() > deadline:
                raise TimeoutError(f"no run in the API {FIRST_RUN_TIMEOUT_S} s after up")
            time.sleep(0.5)


def first_agent_seconds(stack: Stack, login: Path, t0: float) -> tuple[float, int]:
    """Seconds from t0 until the API lists an agent (doc 02's "fresh install to first agent
    visible"); and how many it lists then."""
    deadline = time.monotonic() + FIRST_RUN_TIMEOUT_S
    with httpx.Client(base_url=stack.url, timeout=10) as client:
        workspace = sign_in(client, login)
        while True:
            agents = client.get(f"/api/workspaces/{workspace}/agents", params={"limit": 200})
            agents.raise_for_status()
            if listed := agents.json()["items"]:
                return time.monotonic() - t0, len(listed)
            if time.monotonic() > deadline:
                raise TimeoutError(f"no agent in the API {FIRST_RUN_TIMEOUT_S} s after up")
            time.sleep(0.5)


def link_telegram(stack: Stack, login: Path) -> float:
    fake = FakeTelegramClient(stack.fake_telegram_url)
    try:
        with httpx.Client(base_url=stack.url, timeout=10) as client:
            sign_in(client, login)
            return fake.link_owner(client)
    finally:
        fake.close()


NFR = ACCEPTANCE / "test_nfr.py"
# F6 runs after F11, so its pricing and rollup checks cover every run the other checks made
# (F7's and F10's refused calls among them); the performance-target file runs last, because
# it adds load and synthetic history to the stack.
LATE = ("test_f06_", "test_f12_")


def test_files(only: str | None) -> list[str]:
    """The check files in run order; `--only F1,F2,T` picks criteria (T: performance targets)."""
    every = sorted(ACCEPTANCE.glob("test_f[0-9][0-9]_*.py"))
    ordered = [f for f in every if not f.name.startswith(LATE)]
    ordered += [f for prefix in LATE for f in every if f.name.startswith(prefix)]
    if not only:
        return [str(f) for f in [*ordered, NFR]]
    wanted: set[Path] = set()
    for name in (n.strip().upper() for n in only.split(",") if n.strip()):
        if name == "T":
            wanted.add(NFR)
            continue
        if not name.startswith("F") or not name[1:].isdigit():
            raise ValueError(f"--only takes criterion IDs like F1,F2 (or T); not {name!r}")
        matches = [f for f in every if f.name.startswith(f"test_f{int(name[1:]):02d}_")]
        if not matches:
            raise ValueError(f"no acceptance check for {name} yet")
        wanted.update(matches)
    return [str(f) for f in [*ordered, NFR] if f in wanted]


MEMORY_LIMITS_MIB = {"postgres": 1024, "api": 512, "worker": 256}  # agents: 256 each
AGENT_LIMIT_MIB = 256
INFRA = ("postgres", "api", "worker", "migrate", "seed", "fake-telegram")


def record_memory(rows_file: Path, memory: measure.MemoryPeaks, project: str) -> None:
    """T9 (memory limits): the peak per container from `docker stats`, every 5 s for
    the whole run, against the limits; and any OOM kill or restart."""
    services = memory.services
    if not services:
        return
    parts = []
    over = []
    for name in sorted(services, key=lambda n: (n not in INFRA, n)):
        used = services[name]
        target = MEMORY_LIMITS_MIB.get(name, AGENT_LIMIT_MIB if name not in INFRA else 0)
        parts.append(
            f"{name} {used.peak_mib:.0f} MiB (limit {used.limit_mib:.0f}"
            + (f", target {target}" if target else "")
            + ")"
        )
        if target and used.peak_mib > target:
            over.append(name)
    states = measure.oom_and_restarts(project)
    oom = [n for n, (killed, _) in states.items() if killed]
    restarted = [f"{n} ×{count}" for n, (_, count) in states.items() if count]
    evidence = (
        f"{memory.samples} samples: " + "; ".join(parts)
        + f". Over target: {', '.join(over) or 'none'}. OOM-killed: {', '.join(oom) or 'none'}; "
        + f"restarted: {', '.join(restarted) or 'none'}"
    )  # fmt: skip
    how = (
        "Memory limits (Postgres 1 GB, API 512 MB, worker 256 MB, agents 256 MB each): the peak "
        "per Compose service from `docker stats --no-stream`, sampled every 5 s from `up` to "
        "the end of the checks"
    )
    report.append_row(rows_file, report.Row("T9", how, "measured", evidence))


def write_report(path: Path, rows_file: Path, run: Run) -> None:
    header = [
        ("Date", run.started.strftime("%Y-%m-%d %H:%M UTC")),
        ("Ref", f"{run.ref} → {run.commit}"),
        ("Project", run.project),
        *run.header,
        ("Checks (pytest exit code)", str(run.pytest_code)),
        (
            "Teardown",
            "not run yet" if run.teardown_ok is None else "clean" if run.teardown_ok else "FAILED",
        ),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report.render(report.read_rows(rows_file), header, run.notes))


def demo_down(stack: Stack, env: dict[str, str], log: Path, rows_file: Path) -> None:
    """T10's other half: `./demo.sh down` (one command) stops everything; the data volumes
    stay, as demo.sh says, until teardown's `down -v`."""
    say("Stopping the demo: ./demo.sh down ...")
    started = time.monotonic()
    code = stream(["sh", "demo.sh", "down"], cwd=stack.clone_dir, env=env, log=log)
    seconds = time.monotonic() - started
    left = [i for i in leftovers(stack.project) if i.startswith("container ")]
    how = "One command stops everything: `./demo.sh down` from the clone"
    evidence = f"exit {code} after {seconds:.0f} s; containers left: {', '.join(left) or 'none'}"
    result: report.Result = "pass" if code == 0 and not left else "fail"
    report.append_row(rows_file, report.Row("T10", how, result, evidence))


def teardown(stack: Stack, env: dict[str, str], log: Path, run: Run) -> None:
    say(f"Tearing down {stack.project} (down -v --remove-orphans)...")
    code = stream(
        stack.compose("--profile", "video", "--profile", "all", "down", "-v", "--remove-orphans"),
        cwd=stack.clone_dir,
        env=env,
        log=log,
    )
    left = leftovers(stack.project)
    run.teardown_ok = code == 0 and not left
    run.notes.append(
        f"Teardown: `down -v --remove-orphans` exit {code}; "
        + (
            f"left behind: {', '.join(left)}"
            if left
            else f"no {stack.project} container, volume or network left"
        )  # fmt: skip
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--ref", default="HEAD", help="the git ref to clone (default: HEAD)")
    parser.add_argument("--cold", action="store_true", help="build with --no-cache --pull")
    parser.add_argument("--keep", action="store_true", help="leave the stack up afterwards")
    parser.add_argument("--report", type=Path, help="where to write the report")
    parser.add_argument("--only", help="only these criteria, e.g. F1,F2,F4,F6")
    parser.add_argument("--project", help=argparse.SUPPRESS)  # tests of the safety check
    args = parser.parse_args(argv)

    project = args.project or f"{PROJECT_PREFIX}{secrets.token_hex(3)}"
    try:
        check_project(project)
        files = test_files(args.only)
        commit = git("rev-parse", "--verify", f"{args.ref}^{{commit}}")
    except (ValueError, subprocess.CalledProcessError) as exc:
        say(f"refusing: {exc}")
        return 2
    if left := leftovers(PROJECT_PREFIX):
        say(f"refusing: Docker already has acceptance leftovers: {', '.join(left)}")
        say("Remove them first: docker compose -p <project> down -v --remove-orphans")
        return 2

    run = Run(project=project, ref=args.ref, commit=commit[:12])
    work = Path(tempfile.mkdtemp(prefix=f"{project}-"))
    clone = work / "haltwatch"
    log = work / "run.log"
    rows_file = work / "rows.jsonl"
    report_path = args.report or (
        REPO / "acceptance-reports" / f"{run.started:%Y-%m-%d}-{commit[:7]}.md"
    )
    port, fake_port = free_port(), free_port()
    stack = Stack(
        url=f"http://127.0.0.1:{port}",
        project=project,
        clone_dir=clone,
        fake_telegram_url=f"http://127.0.0.1:{fake_port}",
    )
    env = stack.compose_env()
    env.pop("HALTWATCH_DEMO_WITH_CREWAI", None)
    memory = measure.MemoryPeaks(project)
    say(f"project {project}, API port {port}, fake Telegram port {fake_port}, work dir {work}")
    try:
        say(f"Cloning {REPO} at {args.ref} ({commit[:12]})...")
        subprocess.run(["git", "clone", "--quiet", "--no-local", str(REPO), str(clone)], check=True)
        git("checkout", "--quiet", "--detach", commit, cwd=clone)
        run.header.append(("Clone", f"`git clone --no-local`, checked out {commit[:12]}"))
        compose_version = docker_lines("compose", "version", "--short")[0]
        run.header.append(("Docker Compose", compose_version))

        memory.start()  # the memory peaks, from `up` to the end of the checks
        t0 = time.monotonic()
        if args.cold:
            say("Cold build: docker compose build --no-cache --pull ...")
            cold_env = env | {"HALTWATCH_DEMO_WITH_CREWAI": "1"}
            code = stream(
                stack.compose("--profile", "all", "build", "--no-cache", "--pull"),
                cwd=clone, env=cold_env, log=log,
            )  # fmt: skip
            if code != 0:
                raise RuntimeError(f"the cold build failed (exit {code}); see {log}")
        say("Starting the demo: ./demo.sh up --build --all --yes ...")
        code = stream(
            ["sh", "demo.sh", "up", "--build", "--all", "--yes"], cwd=clone, env=env, log=log
        )
        up_seconds = time.monotonic() - t0
        if code != 0:
            raise RuntimeError(f"./demo.sh up failed (exit {code}); see {log}")
        login = clone / "deploy/demo/demo-login.txt"
        agent_seconds, agent_count = first_agent_seconds(stack, login, t0)
        seconds, first = first_run_seconds(stack, login, t0)
        mode = "cold (--no-cache --pull)" if args.cold else "warm (build cache allowed)"
        run.header += [
            ("Build", mode),
            ("`./demo.sh up --build --all --yes`", f"exit 0 after {up_seconds:.0f} s"),
            (
                "Start to first agent visible in the API",
                f"{agent_seconds:.1f} s ({agent_count} agents; the API is polled once `up` "
                "has exited and written the login file)"
                + (" — doc 02's fresh-install goal is < 10 min" if args.cold else ""),
            ),
            ("Start to first run visible in the API", f"{seconds:.1f} s ({first})"),
        ]
        say(f"First run visible {seconds:.1f} s after the start")

        key_file = work / "api_key"
        stack.run_compose("cp", "seed:/demo-secrets/api_key", str(key_file), timeout=60)
        key_file.chmod(0o600)
        known = report.Secrets([key_file.read_text(), read_login(login)[1]])

        say("Linking the demo owner to the fake Telegram...")
        linked = link_telegram(stack, login)
        run.header.append(("Telegram", f"owner linked to the fake chat in {linked:.1f} s"))

        say(f"Running the checks: {' '.join(Path(f).name for f in files)}")
        code = stream(
            [
                sys.executable, "-m", "pytest", "-m", "acceptance", *files,
                "-p", "no:cacheprovider", "-v",
                "--stack-url", stack.url, "--project", project, "--login-file", str(login),
                "--api-key-file", str(key_file), "--fake-telegram-url", stack.fake_telegram_url,
                "--clone-dir", str(clone), "--rows-file", str(rows_file),
            ],
            cwd=REPO, env=dict(os.environ), log=log, secrets=known,
        )  # fmt: skip
        run.pytest_code = code
        memory.stop()
        record_memory(rows_file, memory, project)
    except (RuntimeError, TimeoutError, OSError, ValueError, httpx.HTTPError) as exc:
        run.notes.append(f"The run stopped early: {type(exc).__name__}: {exc}")
        say(f"stopped: {exc}")
    except subprocess.CalledProcessError as exc:
        run.notes.append(f"The run stopped early: {exc}")
        say(f"stopped: {exc}")
    finally:
        try:
            if args.keep:
                run.notes.append(f"--keep: the stack {project} was left up")
                files_arg = " ".join(f"-f {clone / f}" for f in COMPOSE_FILES)
                say("--keep: the stack is still up. Remove it with:")
                say(
                    f"  HALTWATCH_DEMO_PORT={port} HALTWATCH_ACCEPT_FAKE_PORT={fake_port} "
                    f"docker compose -p {project} {files_arg} --profile video --profile all "
                    f"down -v --remove-orphans && rm -rf {work}"
                )
            elif clone.exists():
                memory.stop()
                if run.pytest_code is not None:
                    demo_down(stack, env, log, rows_file)
                teardown(stack, env, log, run)
            write_report(report_path, rows_file, run)
            if log.exists():
                shutil.copyfile(log, report_path.with_suffix(".log"))
            say(f"Report: {report_path} (its log: {report_path.with_suffix('.log').name})")
        finally:
            if not args.keep:
                shutil.rmtree(work, ignore_errors=True)
    ok = run.pytest_code == 0 and (args.keep or run.teardown_ok is True)
    say("PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
