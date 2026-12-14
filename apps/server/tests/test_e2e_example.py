"""The example agent, through the real SDK exporter thread, into the test app, read back
through the read APIs."""

import asyncio
import importlib.util
import threading
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

import haltwatch
from conftest import MakeApiKey, MakeOrg
from haltwatch.transport import Reply
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import ModelPrice
from helpers import sign_in

EXAMPLE = Path(__file__).resolve().parents[3] / "examples/demo-agents/plain_python/agent.py"


def load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("plain_python_example", EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LoopbackTransport:
    """Sends the SDK threads' requests to the in-process app on the test's loop."""

    def __init__(
        self, client: httpx.AsyncClient, loop: asyncio.AbstractEventLoop, api_key: str
    ) -> None:
        self._client = client
        self._loop = loop
        self._api_key = api_key
        self._lock = threading.Lock()

    def post(self, path: str, body: bytes, content_type: str = "application/json") -> Reply:
        headers = {"Content-Type": content_type, "Authorization": f"Bearer {self._api_key}"}
        with self._lock:  # the exporter and control threads share one test session
            future = asyncio.run_coroutine_threadsafe(
                self._client.post(path, content=body, headers=headers), self._loop
            )
            response = future.result(timeout=10)
        return Reply(response.status_code, dict(response.headers), response.content)

    def close(self) -> None:
        return None


async def test_the_example_agent_shows_up_through_the_read_apis(
    client: httpx.AsyncClient, make_org: MakeOrg, make_api_key: MakeApiKey, db: AsyncSession
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    db.add(
        ModelPrice(
            provider="openai",
            model="gpt-4o-mini",
            input_per_mtok_usd=Decimal("0.15"),
            output_per_mtok_usd=Decimal("0.6"),
            source="litellm",
            valid_from=utcnow() - timedelta(days=1),
        )
    )
    await db.flush()
    await sign_in(client, org.owner_email)

    example = load_example()
    transport = LoopbackTransport(client, asyncio.get_running_loop(), key)
    started = time.monotonic()
    try:
        await asyncio.to_thread(example.main, transport, key)
    finally:
        await asyncio.to_thread(haltwatch.shutdown, 1.0)
    assert time.monotonic() - started < 5  # visible within 5 seconds (F2)

    base = f"/api/workspaces/{org.workspace_id}"
    [agent] = (await client.get(f"{base}/agents")).json()["items"]
    assert (agent["name"], agent["connection"], agent["framework"]) == (
        "plain-python-demo",
        "sdk",
        "python",
    )
    runs = (await client.get(f"{base}/runs")).json()["items"]
    assert len(runs) == 2
    for run in runs:
        assert run["status"] == "succeeded"
        assert run["trigger"] == "demo"
        assert (run["model_calls"], run["tool_calls"]) == (2, 1)
        assert (run["tokens_in"], run["tokens_out"]) == (240, 60)
        # 240 * 0.15 + 60 * 0.6, per million
        assert Decimal(run["cost_usd"]) == Decimal("0.000072")
        assert run["unpriced_spans"] == 0
    detail = (await client.get(f"{base}/runs/{runs[0]['id']}")).json()
    kinds = [s["kind"] for s in detail["spans"]]
    if time.get_clock_info("time").resolution < 0.001:
        assert kinds == ["agent", "model", "tool", "model"]
    else:
        # A coarse clock (Windows: 15.6 ms) can give the tool call and the next model call the
        # same start and duration; nothing recorded tells which ran first.
        assert kinds[0] == "agent" and sorted(kinds) == ["agent", "model", "model", "tool"]
