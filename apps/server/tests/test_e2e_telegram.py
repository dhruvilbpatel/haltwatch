"""A budget pause reaches Telegram, a Resume tap resumes the agent, and the alert is edited.

Drives the real Dispatcher and Poller against the fake Bot API, in the test's session."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import MakeOrg
from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import Agent
from haltwatch_server.notify.sender import Dispatcher, SenderConfig
from haltwatch_server.policy.control import issue_command
from haltwatch_server.policy.incidents import open_incident
from haltwatch_server.telegram.fake import FAKE_TOKEN
from haltwatch_server.telegram.poller import Poller
from helpers import make_agent, make_channel
from telegram_helpers import SameSession, fake_channel


class Mono:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 2.0  # every call is past the per-chat pacing
        return self.t


async def _noop() -> None:
    return None


async def test_budget_alert_resume_tap_and_edit(db: AsyncSession, make_org: MakeOrg) -> None:
    org = await make_org()
    await make_channel(db, org.owner_id, chat_id=4242)
    agent = await make_agent(db, org.workspace_id, "spender", connection="sdk")
    incident, _ = await open_incident(
        db,
        workspace_id=org.workspace_id,
        type="budget_exceeded",
        severity="critical",
        summary="Daily agent budget ₹200.00 exhausted",
        details={"limit": "200.00", "spent": "201.40", "currency": "INR"},
        now=utcnow(),
        agent_id=agent.id,
    )
    await issue_command(
        db,
        agent,
        "pause",
        source="system",
        issued_by=None,
        reason=None,
        idempotency_key=None,
        now=utcnow(),
        incident_id=incident.id,
        cause="budget",
    )
    async with fake_channel() as (fake, tg):
        sessions = SameSession(db)
        dispatcher = Dispatcher(sessions, tg, SenderConfig(token=FAKE_TOKEN), monotonic=Mono())
        poller = Poller(sessions, tg, on_poll=_noop)
        await dispatcher.pass_once()
        [alert] = fake.sent("sendMessage")
        keyboard = alert["reply_markup"]["inline_keyboard"][0]
        assert [b["text"] for b in keyboard] == ["Resume", "Kill"]
        assert "Agent paused by Haltwatch" in alert["text"]
        resume = next(b["callback_data"] for b in keyboard if b["text"] == "Resume")
        fake.push_callback(4242, 4242, resume, message_id=100)
        for update in await tg.get_updates(None, 0):
            await poller.handle(update)
        assert fake.answers[-1]["text"].startswith("Resumed.")
        refreshed = await db.scalar(select(Agent).where(Agent.id == agent.id))
        assert refreshed is not None and refreshed.status == "active"
        await dispatcher.pass_once()
        [edit] = fake.sent("editMessageText")
        assert f"Resumed by {org.owner_email} from Telegram" in edit["text"]
        assert [b["text"] for b in edit["reply_markup"]["inline_keyboard"][0]] == ["Pause"]
