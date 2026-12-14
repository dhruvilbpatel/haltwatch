"""An SDK agent asks; the owner gets the message, taps Approve; the agent's next status
poll says approved; the message is edited without buttons."""

import uuid

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeApiKey, MakeOrg
from haltwatch_server.notify.sender import Dispatcher, SenderConfig
from haltwatch_server.telegram.fake import FAKE_TOKEN
from haltwatch_server.telegram.poller import Poller
from helpers import make_agent, make_channel, make_rule
from telegram_helpers import SameSession, fake_channel


class Mono:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 2.0
        return self.t


async def _noop() -> None:
    return None


async def test_approve_from_telegram(
    client: httpx.AsyncClient, db: AsyncSession, make_org: MakeOrg, make_api_key: MakeApiKey
) -> None:
    org = await make_org()
    key = await make_api_key(org)
    headers = {"Authorization": f"Bearer {key}"}
    await make_channel(db, org.owner_id, chat_id=4343)
    agent = await make_agent(db, org.workspace_id, "mailer", connection="sdk")
    await make_rule(db, agent)
    created = await client.post(
        "/v1/control/approvals",
        json={
            "agent_id": str(agent.id),
            "tool_name": "send_email",
            "input_fp": "fp",
            "preview": {"to": "client@acme.com"},
            "call_key": str(uuid.uuid4()),
        },
        headers=headers,
    )
    request_id = created.json()["id"]
    async with fake_channel() as (fake, tg):
        sessions = SameSession(db)
        dispatcher = Dispatcher(sessions, tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono())
        poller = Poller(sessions, tg, on_poll=_noop)
        await dispatcher.pass_once()
        [message] = fake.sent("sendMessage")
        approve = next(
            b["callback_data"]
            for b in message["reply_markup"]["inline_keyboard"][0]
            if b["text"] == "Approve"
        )
        fake.push_callback(4343, 4343, approve, message_id=100)
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        assert fake.answers[-1]["text"] == "Approved. The agent will continue."
        status = await client.post(
            f"/v1/control/approvals/{request_id}", json={"agent_id": str(agent.id)}, headers=headers
        )
        assert status.json()["status"] == "approved"
        assert status.json()["decided_by"] == org.owner_email
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert "Approved by" in edit["text"] and "from Telegram" in edit["text"]
        assert not edit.get("reply_markup") or edit["reply_markup"]["inline_keyboard"] == []
