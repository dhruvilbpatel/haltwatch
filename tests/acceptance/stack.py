"""Talking to an acceptance stack: Compose commands, the demo login, and the fake Telegram.

Shared by `conftest.py` (the fixtures) and `scripts/acceptance/fresh_install.py` (which links
the demo owner to the fake Telegram before the checks run). Nothing here prints a secret.
"""

import importlib.util
import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
PROJECT_PREFIX = "haltwatch-accept-"
COMPOSE_FILES = ("deploy/demo/compose.yaml", "deploy/demo/compose.accept.yaml")
TELEGRAM_CHAT = 424242  # the fake chat, the same one the Playwright Telegram flow uses
PAGE = 200
# Idle pooled connections are dropped after 1 s, well before uvicorn closes them (5 s), so a
# request never goes out on a connection the server is closing at that moment (that race
# showed as "RemoteProtocolError: Server disconnected without sending a response").
LIMITS = httpx.Limits(keepalive_expiry=1.0)


def check_project(project: str) -> None:
    if not project.startswith(PROJECT_PREFIX) or project == PROJECT_PREFIX:
        raise ValueError(f"refusing: {project!r} is not an acceptance project ({PROJECT_PREFIX}*)")


def port_of(url: str) -> int:
    port = urlsplit(url).port
    if port is None:
        raise ValueError(f"{url} has no port")
    return port


@dataclass(frozen=True)
class Stack:
    """Where a running acceptance stack is, and how to reach its containers."""

    url: str
    project: str
    clone_dir: Path
    fake_telegram_url: str

    def compose_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["HALTWATCH_DEMO_PROJECT"] = self.project
        env["HALTWATCH_DEMO_PORT"] = str(port_of(self.url))
        env["HALTWATCH_ACCEPT_FAKE_PORT"] = str(port_of(self.fake_telegram_url))
        env["COMPOSE_FILE"] = ":".join(COMPOSE_FILES)
        return env

    def compose(self, *args: str) -> list[str]:
        check_project(self.project)
        files: list[str] = []
        for name in COMPOSE_FILES:
            files += ["-f", str(self.clone_dir / name)]
        return ["docker", "compose", "-p", self.project, *files, *args]

    def run_compose(
        self, *args: str, timeout: float = 600, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.compose(*args),
            cwd=self.clone_dir,
            env=self.compose_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=check,
        )


def _demo_timeline() -> ModuleType:
    """scripts/demo_timeline.py, for its login reader and sign-in (scripts/ isn't a package)."""
    path = REPO_ROOT / "scripts" / "demo_timeline.py"
    spec = importlib.util.spec_from_file_location("demo_timeline", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"can't load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_TIMELINE = _demo_timeline()


def read_login(path: Path) -> tuple[str, str]:
    """The email and password from the demo login file. Never printed."""
    email, password = _TIMELINE.read_login(path)
    return str(email), str(password)


DEMO_WORKSPACE = "Demo"  # the seed's workspace (haltwatch_server.demo.seed)


def sign_in(client: httpx.Client, login_file: Path) -> str:
    """Sign the client in as the demo owner; return the demo workspace's ID. Picked by name:
    the owner may have more workspaces (F1 makes one), in any order."""
    first = str(_TIMELINE.sign_in(client, login_file))
    me = client.get("/api/auth/me")
    me.raise_for_status()
    named = [w["id"] for w in me.json()["workspaces"] if w.get("name") == DEMO_WORKSPACE]
    return str(named[0]) if named else first


def items(client: httpx.Client, path: str, params: dict[str, Any] | None = None) -> Iterator[Any]:
    """Every item of a paged dashboard list."""
    cursor: str | None = None
    while True:
        page_params = {**(params or {}), "limit": PAGE, **({"cursor": cursor} if cursor else {})}
        reply = client.get(path, params=page_params)
        reply.raise_for_status()
        page = reply.json()
        yield from page["items"]
        cursor = page.get("next_cursor")
        if not cursor:
            return


class FakeTelegramClient:
    """The fake Bot API's /_fake/* routes, plus linking the demo owner to its chat."""

    def __init__(self, url: str, chat_id: int = TELEGRAM_CHAT) -> None:
        self.http = httpx.Client(base_url=url, timeout=10, limits=LIMITS)
        self.chat_id = chat_id

    def close(self) -> None:
        self.http.close()

    def send_text(self, text: str) -> None:
        reply = self.http.post(
            "/_fake/text", json={"chat_id": self.chat_id, "user_id": self.chat_id, "text": text}
        )
        reply.raise_for_status()

    def messages(self) -> list[dict[str, Any]]:
        reply = self.http.get("/_fake/messages")
        reply.raise_for_status()
        result: list[dict[str, Any]] = reply.json()
        return result

    def tap(self, callback_data: str) -> int:
        """Tap the newest button with this callback data; returns its message's ID."""
        for message in reversed(self.messages()):
            keyboard = (message.get("reply_markup") or {}).get("inline_keyboard") or []
            if any(b.get("callback_data") == callback_data for row in keyboard for b in row):
                reply = self.http.post(
                    "/_fake/callback",
                    json={
                        "chat_id": self.chat_id,
                        "user_id": self.chat_id,
                        "data": callback_data,
                        "message_id": message["message_id"],
                    },
                )
                reply.raise_for_status()
                return int(message["message_id"])
        raise LookupError(f"no fake Telegram message has a button {callback_data!r}")

    def link_owner(self, owner: httpx.Client, timeout: float = 90) -> float:
        """Link the signed-in owner's Telegram to the fake chat, the way the Account page does
        (a link code, then /start <code> from the chat). Returns the seconds it took; 0 if the
        owner was already linked."""
        started = time.monotonic()
        deadline = started + timeout

        def channels() -> dict[str, Any]:
            reply = owner.get("/api/me/channels")
            reply.raise_for_status()
            data: dict[str, Any] = reply.json()
            return data

        def linked(data: dict[str, Any]) -> bool:
            return any(
                c["type"] == "telegram" and c["verified_at"] is not None for c in data["channels"]
            )

        if linked(channels()):
            return 0.0
        while not channels()["bot"]["responding"]:  # the worker's first poll of the fake
            if time.monotonic() > deadline:
                raise TimeoutError("the worker never polled the fake Telegram")
            time.sleep(1)
        code = owner.post("/api/me/channels/telegram/link-code", json={})
        code.raise_for_status()
        self.send_text(f"/start {code.json()['code']}")
        while not linked(channels()):
            if time.monotonic() > deadline:
                raise TimeoutError("the fake chat's /start never linked the owner")
            time.sleep(0.5)
        return time.monotonic() - started
