"""Fixtures for the acceptance checks against a running stack.

`scripts/acceptance/fresh_install.py` starts the stack and runs this suite with the options
below. The suite is outside the default `pytest` run (testpaths), and without --stack-url every
check is skipped.
"""

import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from report import Check, CheckContext, Row, Secrets, append_row
from stack import (
    LIMITS,
    FakeTelegramClient,
    Stack,
    check_project,
    items,
    read_login,
    sign_in,
)

ROWS_ENV = "HALTWATCH_ACCEPT_ROWS"
AGENT_SERVICE = "support-langgraph"  # any agents-image service; run_sample only borrows it

ResultName = Literal["pass", "fail", "measured"]
Record = Callable[[str, str, ResultName, str], None]
RunSample = Callable[..., subprocess.CompletedProcess[str]]
Psql = Callable[[str], str]


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("acceptance", "the acceptance stack")
    group.addoption("--stack-url", help="the stack's API, e.g. http://127.0.0.1:41234")
    group.addoption("--project", help="its Compose project (haltwatch-accept-*)")
    group.addoption("--login-file", type=Path, help="the demo login file (never printed)")
    group.addoption("--api-key-file", type=Path, help="a file holding the demo agents' key")
    group.addoption("--fake-telegram-url", help="the fake Telegram's published URL")
    group.addoption("--clone-dir", type=Path, help="the fresh clone the stack runs from")
    group.addoption("--rows-file", type=Path, help=f"report rows (JSON lines); or ${ROWS_ENV}")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--stack-url"):
        return
    skip = pytest.mark.skip(reason="no --stack-url: run it through fresh_install.py")
    for item in items:
        item.add_marker(skip)


def _required(config: pytest.Config, name: str) -> Any:
    value = config.getoption(name)
    if value is None:
        pytest.fail(f"{name} is required for the acceptance checks")
    return value


@pytest.fixture(scope="session")
def stack(pytestconfig: pytest.Config) -> Stack:
    project: str = _required(pytestconfig, "--project")
    check_project(project)
    return Stack(
        url=str(_required(pytestconfig, "--stack-url")).rstrip("/"),
        project=project,
        clone_dir=_required(pytestconfig, "--clone-dir"),
        fake_telegram_url=str(_required(pytestconfig, "--fake-telegram-url")).rstrip("/"),
    )


@dataclass(frozen=True)
class Owner:
    client: httpx.Client
    workspace_id: str


@pytest.fixture(scope="session")
def owner(stack: Stack, pytestconfig: pytest.Config) -> Iterator[Owner]:
    """A dashboard client signed in as the demo owner, and the demo workspace's ID."""
    login: Path = _required(pytestconfig, "--login-file")
    with httpx.Client(base_url=stack.url, timeout=15, limits=LIMITS) as client:
        yield Owner(client=client, workspace_id=sign_in(client, login))


@pytest.fixture(scope="session")
def agent_key(pytestconfig: pytest.Config) -> str:
    """The demo agents' API key (workspace A). Never printed or recorded."""
    path: Path = _required(pytestconfig, "--api-key-file")
    key = path.read_text().strip()
    if not key:
        pytest.fail(f"{path} is empty")
    return key


@pytest.fixture(scope="session")
def fake_tg(stack: Stack, owner: Owner) -> Iterator["FakeTelegram"]:
    tg = FakeTelegram(stack.fake_telegram_url, owner)
    try:
        yield tg
    finally:
        tg.close()


class FakeTelegram(FakeTelegramClient):
    """The fake Telegram, bound to the demo owner: link_owner(), messages(), tap(data)."""

    def __init__(self, url: str, owner: Owner) -> None:
        super().__init__(url)
        self._owner = owner

    def link_owner(self, owner: httpx.Client | None = None, timeout: float = 90) -> float:
        return super().link_owner(owner or self._owner.client, timeout)

    def find(self, needle: str) -> dict[str, Any] | None:
        """The newest message whose text contains `needle` (an incident or approval ID)."""
        return next((m for m in reversed(self.messages()) if needle in m["text"]), None)

    def wait_message(
        self,
        needle: str,
        timeout: float,
        ready: Callable[[dict[str, Any]], bool] = lambda _: True,
    ) -> dict[str, Any]:
        """Wait for a message containing `needle` that is `ready` (e.g. has a button)."""

        def found() -> dict[str, Any] | None:
            message = self.find(needle)
            return message if message is not None and ready(message) else None

        message: dict[str, Any] = wait_for(found, timeout, 0.5, f"a Telegram message {needle}")
        return message

    def tap_label(self, needle: str, label: str, timeout: float = 30) -> dict[str, Any]:
        """Tap the button labelled `label` on the message containing `needle`, once it shows.
        Returns the message as it was when tapped."""
        message = self.wait_message(needle, timeout, lambda m: label in buttons(m))
        self.tap(buttons(message)[label])
        return message


def buttons(message: dict[str, Any]) -> dict[str, str]:
    """A fake Telegram message's buttons: label → callback data."""
    keyboard = (message.get("reply_markup") or {}).get("inline_keyboard") or []
    return {b["text"]: b["callback_data"] for row in keyboard for b in row if "callback_data" in b}


@pytest.fixture(scope="session")
def psql(stack: Stack) -> Psql:
    """Run one SQL statement in the stack's own Postgres; the unaligned, tuples-only output."""

    def run(sql: str) -> str:
        done = stack.run_compose(
            "exec", "-T", "postgres", "psql", "-U", "haltwatch", "-d", "haltwatch",
            "-v", "ON_ERROR_STOP=1", "-tAc", sql, timeout=60, check=False,
        )  # fmt: skip
        if done.returncode != 0:
            raise RuntimeError(f"psql failed ({done.returncode}): {done.stderr.strip()[-500:]}")
        return done.stdout.strip()

    return run


@pytest.fixture(scope="session")
def run_sample(stack: Stack) -> RunSample:
    """Run a demo sample once in the agents image, against the stack's API, with the demo key
    from the secrets volume (deploy/demo/runner.py). Arguments after "--" go to the sample."""

    def run(sample: str, *args: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        return stack.run_compose(
            "run", "--rm", "--no-deps", "-e", "HALTWATCH_URL=http://api:8080", AGENT_SERVICE,
            "python", "/demo/runner.py", "--sample", sample, *args,
            timeout=timeout, check=False,
        )  # fmt: skip

    return run


@pytest.fixture(scope="session")
def rows_file(pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory) -> Path:
    given: Path | None = pytestconfig.getoption("--rows-file")
    if given is not None:
        return given
    if env := os.environ.get(ROWS_ENV):
        return Path(env)
    return tmp_path_factory.mktemp("acceptance") / "rows.jsonl"


@pytest.fixture(scope="session")
def record(rows_file: Path, known_secrets: Secrets) -> Record:
    """Append one report row: record("F1", "how it was checked", "pass", "evidence").
    Known secrets and anything key-shaped are scrubbed first."""

    def add(criterion: str, how: str, result: ResultName, evidence: str) -> None:
        row = Row(criterion, known_secrets.scrub(how), result, known_secrets.scrub(evidence))
        append_row(rows_file, row)

    return add


CheckStart = Callable[[str, str], CheckContext]


@pytest.fixture(scope="session")
def known_secrets(pytestconfig: pytest.Config) -> Secrets:
    """Known secret values, scrubbed from every recorded row: the demo agents' key and the
    demo password. Checks add the keys they create (known_secrets.add(key))."""
    known = Secrets()
    key_file: Path | None = pytestconfig.getoption("--api-key-file")
    if key_file is not None and key_file.exists():
        known.add(key_file.read_text())
    login: Path | None = pytestconfig.getoption("--login-file")
    if login is not None and login.exists():
        known.add(read_login(login)[1])
    return known


@pytest.fixture(scope="session")
def check(record: Record, known_secrets: Secrets) -> CheckStart:
    """`with check("F1", "how") as c: ...; c.evidence = "..."` records one row: pass (or
    c.result) when the block finishes, fail with the (scrubbed) error when it raises."""

    def start(criterion: str, how: str) -> CheckContext:
        return CheckContext(record, criterion, how, known_secrets)

    return start


# --- helpers shared by the F3 and F7–F11 checks ------------------------------------------


def wait_for(
    predicate: Callable[[], Any], timeout: float, every: float = 0.5, what: str = "it"
) -> Any:
    """Call predicate until it returns something truthy; return that. TimeoutError after
    `timeout` seconds, naming `what`."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what} didn't happen within {timeout:g} s")
        time.sleep(every)


def at(value: str) -> datetime:
    """A timestamp from the API."""
    return datetime.fromisoformat(value)


class Dashboard:
    """The demo workspace through the dashboard API, as the demo owner; plus registering an
    agent with the demo agents' key, so its rules and budgets exist before its first run."""

    def __init__(self, stack: Stack, owner: Owner, agent_key: str) -> None:
        self.client = owner.client
        self.ws = f"/api/workspaces/{owner.workspace_id}"
        self._stack, self._key = stack, agent_key

    def _ok(self, reply: httpx.Response) -> Any:
        if reply.status_code >= 400:
            raise AssertionError(f"{reply.request.method} {reply.request.url.path}: "
                                 f"HTTP {reply.status_code} {reply.text[:300]}")  # fmt: skip
        return reply.json() if reply.content else None

    def get(self, path: str, **params: Any) -> Any:
        return self._ok(self.client.get(f"{self.ws}{path}", params=params))

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._ok(self.client.post(f"{self.ws}{path}", json=body))

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        return self._ok(self.client.patch(f"{self.ws}{path}", json=body))

    def register(self, name: str) -> str:
        """A new SDK agent with this name (POST /v1/agents with the demo key); its ID."""
        assert self.agent(name) is None, f"agent {name} already exists"
        headers = {"Authorization": f"Bearer {self._key}"}
        with httpx.Client(base_url=self._stack.url, headers=headers, timeout=15) as api:
            reply = api.post("/v1/agents", json={"name": name})
        if reply.status_code != 200:
            raise AssertionError(f"registering {name}: HTTP {reply.status_code}")
        return str(reply.json()["agent_id"])

    def agent(self, name: str) -> dict[str, Any] | None:
        found: dict[str, Any] | None = next(
            (a for a in items(self.client, f"{self.ws}/agents") if a["name"] == name), None
        )
        return found

    def agent_by_id(self, agent_id: str) -> dict[str, Any]:
        found: dict[str, Any] = self.get(f"/agents/{agent_id}")
        return found

    def runs(self, agent_id: str) -> list[dict[str, Any]]:
        """The agent's runs, newest first."""
        return list(items(self.client, f"{self.ws}/runs", {"agent_id": agent_id}))

    def run(self, run_id: str) -> dict[str, Any]:
        detail: dict[str, Any] = self.get(f"/runs/{run_id}")
        return detail

    def incidents(self, agent_id: str, kind: str) -> list[dict[str, Any]]:
        """The agent's incidents of this type, newest first, without budget soft alerts."""
        found = items(self.client, f"{self.ws}/incidents", {"agent_id": agent_id, "type": kind})
        return [i for i in found if i["severity"] != "info"]

    def incident(self, incident_id: str) -> dict[str, Any]:
        detail: dict[str, Any] = self.get(f"/incidents/{incident_id}")
        return detail

    def approvals(self, agent_id: str, status: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"agent_id": agent_id}
        if status:
            params["status"] = status
        return list(items(self.client, f"{self.ws}/approvals", params))

    def command(self, agent_id: str, kind: str) -> dict[str, Any]:
        """Pause, resume or kill from the dashboard, as its buttons do."""
        body = {"type": kind, "idempotency_key": uuid.uuid4().hex}
        done: dict[str, Any] = self.post(f"/agents/{agent_id}/commands", body)
        return done


@pytest.fixture(scope="session")
def dashboard(stack: Stack, owner: Owner, agent_key: str) -> Dashboard:
    return Dashboard(stack, owner, agent_key)


@dataclass(frozen=True)
class Line:
    at: datetime  # wall clock (UTC) when the line arrived, comparable with server times
    mono: float
    text: str


class LiveSample:
    """A demo sample running in the background (`docker compose run --rm`), its output read
    line by line as it arrives, each line with its arrival time."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str]) -> None:
        self.started = time.monotonic()
        self.lines: list[Line] = []
        self._proc = subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
        )  # fmt: skip
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._proc.stdout is not None
        for text in self._proc.stdout:
            self.lines.append(Line(datetime.now(UTC), time.monotonic(), text.rstrip("\n")))

    def line(self, needle: str) -> Line | None:
        return next((line for line in self.lines if needle in line.text), None)

    def wait_line(self, needle: str, timeout: float) -> Line:
        found: Line = wait_for(lambda: self.line(needle), timeout, 0.1, f"output {needle!r}")
        return found

    def wait(self, timeout: float = 300) -> int:
        try:
            code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.stop()
            raise TimeoutError(f"the sample was still running after {timeout:g} s") from None
        self._reader.join(timeout=10)
        return code

    @property
    def returncode(self) -> int | None:
        return self._proc.poll()

    def output(self, last: int = 15) -> str:
        return " | ".join(line.text for line in self.lines[-last:])

    def stop(self) -> None:
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self._proc.kill()


StartSample = Callable[..., LiveSample]


@pytest.fixture(scope="session")
def start_sample(stack: Stack) -> Iterator[StartSample]:
    """Like run_sample, but in the background: start_sample("langgraph", "--", ...) returns
    a LiveSample at once. Any still running at the end of the session are stopped."""
    started: list[LiveSample] = []

    def start(sample: str, *args: str) -> LiveSample:
        argv = stack.compose(
            "run", "--rm", "--no-deps", "-T", "-e", "HALTWATCH_URL=http://api:8080",
            AGENT_SERVICE, "python", "/demo/runner.py", "--sample", sample, *args,
        )  # fmt: skip
        live = LiveSample(argv, stack.clone_dir, stack.compose_env())
        started.append(live)
        return live

    yield start
    for live in started:
        live.stop()


class Rows:
    """Several report rows in one test: a failing row is recorded and the test goes on to
    the next; assert_all_passed() at the end fails the test if any row failed."""

    def __init__(self, check: CheckStart) -> None:
        self._check = check
        self.failed: list[str] = []

    @contextmanager
    def row(self, criterion: str, how: str) -> Iterator[Check]:
        try:
            with self._check(criterion, how) as c:
                yield c
        except Exception:  # CheckContext recorded it, with the (scrubbed) error
            self.failed.append(f"{criterion}: {how}")

    def assert_all_passed(self) -> None:
        assert not self.failed, "failed rows: " + "; ".join(self.failed)


@pytest.fixture
def rows(check: CheckStart) -> Rows:
    return Rows(check)


# --- the dashboard checks (F12, and the page-timing targets) ------------------

DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "apps" / "dashboard"
DEMO_CONFIG = "playwright.demo.config.ts"
ANSI = re.compile(r"\x1b\[[0-9;]*m")


@dataclass(frozen=True)
class PlaywrightTest:
    title: str
    status: str  # passed, failed, timedOut, skipped, interrupted
    duration_ms: float
    error: str
    annotations: list[dict[str, str]]


@dataclass(frozen=True)
class PlaywrightRun:
    code: int
    tests: list[PlaywrightTest]
    output: str  # the last of Playwright's own output, for a failure

    def test(self, title: str) -> PlaywrightTest | None:
        return next((t for t in self.tests if t.title == title), None)


RunPlaywright = Callable[..., PlaywrightRun]


def _playwright_tests(report: dict[str, Any]) -> list[PlaywrightTest]:
    found: list[PlaywrightTest] = []

    def walk(suite: dict[str, Any]) -> None:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                results = test.get("results") or [{}]
                last = results[-1]
                error = ANSI.sub("", str((last.get("error") or {}).get("message", "")))
                found.append(
                    PlaywrightTest(
                        spec["title"], last.get("status", "skipped"),
                        float(last.get("duration", 0)), str(error)[:600],
                        list(last.get("annotations") or test.get("annotations") or []),
                    )
                )  # fmt: skip
        for child in suite.get("suites", []):
            walk(child)

    for suite in report.get("suites", []):
        walk(suite)
    return found


@pytest.fixture(scope="session")
def run_playwright(
    stack: Stack, pytestconfig: pytest.Config, tmp_path_factory: pytest.TempPathFactory
) -> RunPlaywright:
    """Run apps/dashboard/e2e-demo specs against the stack (playwright.demo.config.ts), with
    the login file's path in DEMO_LOGIN_FILE (the specs read it; nothing prints it); the
    exit code and each test's result from the JSON reporter."""
    login: Path = _required(pytestconfig, "--login-file")

    def run(*args: str, timeout: float = 600) -> PlaywrightRun:
        report = tmp_path_factory.mktemp("playwright") / "report.json"
        env = dict(os.environ)
        env.update(
            DEMO_URL=stack.url,
            DEMO_LOGIN_FILE=str(login),
            PLAYWRIGHT_JSON_OUTPUT_NAME=str(report),
            CI="",
        )
        done = subprocess.run(
            ["npx", "playwright", "test", "-c", DEMO_CONFIG, "--reporter=json", *args],
            cwd=DASHBOARD_DIR, env=env, capture_output=True, text=True, timeout=timeout,
            check=False,
        )  # fmt: skip
        data: dict[str, Any] = {}
        if report.exists():
            data = json.loads(report.read_text())
        output = (done.stderr + done.stdout)[-800:] if not data else done.stderr[-800:]
        return PlaywrightRun(done.returncode, _playwright_tests(data), output)

    return run
