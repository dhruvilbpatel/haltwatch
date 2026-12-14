"""HTTP to the Haltwatch API, behind a small protocol so tests can replace it."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from haltwatch._version import __version__

TIMEOUT = 5.0


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> Any:
        return json.loads(self.body) if self.body else None

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


class Transport(Protocol):
    def post(self, path: str, body: bytes, content_type: str = "application/json") -> Reply: ...

    def close(self) -> None: ...


class HttpxTransport:
    def __init__(self, base_url: str, api_key: str, timeout: float = TIMEOUT) -> None:
        self._client = httpx.Client(
            base_url=base_url,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": f"haltwatch-python/{__version__}",
            },
        )

    def post(self, path: str, body: bytes, content_type: str = "application/json") -> Reply:
        response = self._client.post(path, content=body, headers={"Content-Type": content_type})
        return Reply(response.status_code, dict(response.headers), response.content)

    def close(self) -> None:
        self._client.close()
