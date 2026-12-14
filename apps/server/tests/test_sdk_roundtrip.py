"""The SDK's OTLP/JSON goes through the server's own parser and mapping unchanged, and a tool
call that needs approval waits for a decision made on the server."""

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import haltwatch
from conftest import DEFAULT_PASSWORD
from haltwatch import api as sdk_api
from haltwatch.fingerprint import fingerprint
from haltwatch.gate import Gate
from haltwatch.otlp import SpanRecord, encode_export
from haltwatch_server.api.app import create_app
from haltwatch_server.auth.api_keys import generate_api_key
from haltwatch_server.clock import utcnow
from haltwatch_server.config import Settings
from haltwatch_server.db.models import ApiKey, ApprovalRequest, User
from haltwatch_server.ingest.mapping import map_span
from haltwatch_server.ingest.otlp import parse_json
from haltwatch_server.onboarding import create_org
from haltwatch_server.policy.approvals import decide
from helpers import make_agent, make_rule, purge_org
from test_e2e_example import LoopbackTransport


class RecordingSink:
    def __init__(self) -> None:
        self.spans: list[SpanRecord] = []

    def start_run(self, trace_id: str, trigger: str | None, started_at: datetime) -> None:
        return None

    def add_span(self, record: SpanRecord) -> None:
        self.spans.append(record)


@pytest.fixture
def sink() -> Iterator[RecordingSink]:
    recording = RecordingSink()
    sdk_api._set_sink(recording, "rt-agent")
    yield recording
    sdk_api._set_sink(None)


def test_sdk_spans_map_as_the_server_expects(sink: RecordingSink) -> None:
    @haltwatch.tool
    def search(query: str) -> str:
        return query

    with haltwatch.run(trigger="t"):
        with haltwatch.model_call("openai", "gpt-4o") as call:
            call.set_usage(100, 20, cached_input_tokens=10)
        search("x")

    payload = encode_export(sink.spans, {"service.name": "rt-agent"}, scope_version="0.1.0")
    [resource] = parse_json(json.dumps(payload).encode())
    assert resource.invalid_spans == 0
    mapped = {span.kind: span for span in map(map_span, resource.spans)}
    assert set(mapped) == {"agent", "model", "tool"}
    assert mapped["agent"].is_root and mapped["agent"].status == "ok"
    model = mapped["model"]
    assert (model.provider, model.model) == ("openai", "gpt-4o")
    assert (model.tokens_in, model.tokens_out, model.cached_input_tokens) == (100, 20, 10)
    tool = mapped["tool"]
    assert tool.tool_name == "search"
    assert tool.tool_input_fp == fingerprint({"query": "x"})


async def test_a_tool_call_waits_for_an_approval_decided_on_the_server(
    committed_sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    suffix = uuid.uuid4().hex[:8]
    name = f"rt-mailer-{suffix}"
    async with committed_sessions() as db:
        org = await create_org(
            db,
            name=f"Roundtrip {suffix}",
            owner_email=f"rt{suffix}@example.com",
            workspace_name="Main",
            password=DEFAULT_PASSWORD,
        )
        new = generate_api_key()
        db.add(
            ApiKey(
                workspace_id=org.workspace_id,
                name="rt",
                prefix=new.prefix,
                key_hash=new.key_hash,
                created_by=org.owner_id,
            )
        )
        agent = await make_agent(db, org.workspace_id, name, connection="sdk")
        await make_rule(db, agent)  # send_email needs approval
        await db.commit()
    app = create_app(settings)
    ran: list[str] = []
    task: asyncio.Task[str] | None = None
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            transport = LoopbackTransport(client, asyncio.get_running_loop(), new.full_key)

            def mailer() -> str:
                haltwatch.init(name, api_key=new.full_key, transport=transport)
                sdk_api._gate = Gate(
                    sdk_api._controller,  # type: ignore[arg-type]
                    approval_poll=0.05,
                    approval_grace=0.1,
                )
                try:

                    @haltwatch.tool
                    def send_email(to: str) -> str:
                        ran.append(to)
                        return f"sent to {to}"

                    with haltwatch.run(trigger="roundtrip"):
                        return send_email("client@acme.com")
                finally:
                    haltwatch.shutdown(timeout=2)

            task = asyncio.create_task(asyncio.to_thread(mailer))
            request: ApprovalRequest | None = None
            for _ in range(200):
                async with committed_sessions() as db:
                    request = await db.scalar(
                        select(ApprovalRequest).where(ApprovalRequest.agent_id == agent.id)
                    )
                if request is not None or task.done():
                    break
                await asyncio.sleep(0.05)
            assert request is not None and request.status == "pending"
            assert request.preview == {"to": "client@acme.com"}
            assert ran == []
            async with committed_sessions() as db:
                owner = await db.get(User, org.owner_id)
                assert owner is not None
                decision = await decide(
                    db,
                    request.id,
                    "approved",
                    user=owner,
                    via="dashboard",
                    reason=None,
                    now=utcnow(),
                )
                await db.commit()
            assert decision.changed
            assert await asyncio.wait_for(task, timeout=20) == "sent to client@acme.com"
            assert ran == ["client@acme.com"]
    finally:
        # A failed test may leave the mailer waiting for a decision: disabling the SDK ends
        # the wait, so its thread doesn't outlive the test.
        if sdk_api._controller is not None:
            sdk_api._controller.disable()
        if task is not None:
            await asyncio.wait([task], timeout=20)
        await app.state.engine.dispose()
        async with committed_sessions() as db:
            await purge_org(db, org)
            await db.commit()
