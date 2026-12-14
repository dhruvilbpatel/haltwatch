"""The outbox loop: claim due rows, render, pace, send or edit, retry.

Runs only in the worker task that holds the bot lock, so one process sends per bot. Each
row goes through three steps: claim and render in a short transaction, call the channel
with no transaction open, then record the outcome in a second short transaction. Both
transactions lock in the system-wide order: the agent (FOR KEY SHARE), the incident or the
approval request (FOR NO KEY UPDATE), then the notification row. A failing row never
affects the others.

A crash between the call and the record can send a message twice once the claim lapses
(at-least-once delivery); that is preferred to holding row locks across an HTTP call."""

import asyncio
import contextlib
import dataclasses
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from haltwatch_server.clock import utcnow
from haltwatch_server.db.models import (
    Agent,
    ApprovalRequest,
    Incident,
    Notification,
    NotificationChannel,
    User,
)
from haltwatch_server.live.notify import notify_changes
from haltwatch_server.notify import tokens
from haltwatch_server.notify.alerts import note, skip_pending
from haltwatch_server.notify.approvals import load_approval_view
from haltwatch_server.notify.channel import (
    Channel,
    ChannelError,
    Message,
    MessageGone,
    PermanentError,
    RateLimited,
    RecipientUnreachable,
    Unauthorized,
)
from haltwatch_server.notify.digest import apply_digests
from haltwatch_server.notify.eligibility import can_act, can_receive
from haltwatch_server.notify.render import (
    approval_with_tokens,
    content_hash,
    draft_approval,
    draft_incident,
    load_view,
    public_link,
    with_tokens,
)
from haltwatch_server.telegram.redact import safe_error

log = structlog.get_logger(__name__)

BACKOFF_SECONDS = (5, 30, 120, 600, 1800)
MAX_ATTEMPTS = 5
CLAIM_SECONDS = 60  # a claimed row comes back after this if the process dies mid-call
Sessions = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True)
class SenderConfig:
    public_url: str | None = None
    token: str | None = field(default=None, repr=False)  # only for redacting errors
    per_chat_seconds: float = 1.0
    per_second: int = 25
    batch: int = 50
    idle_seconds: float = 5.0


@dataclass(frozen=True)
class _Call:
    """What phase A decided to send; carried across the HTTP call in local variables."""

    kind: Literal["send", "reply", "edit"]
    address: str
    msg: Message
    silent: bool
    target: str | None  # the parent message for a reply, the message to edit for an edit
    hash: str | None  # the rendered draft's content hash, for alerts
    claim_until: datetime | None = None  # an edit claim: the run_after phase A set


@dataclass(frozen=True)
class _Outcome:
    message_id: str | None = None
    error: ChannelError | None = None


class Dispatcher:
    def __init__(
        self,
        sessions: Sessions,
        channel: Channel,
        config: SenderConfig,
        *,
        clock: Callable[[], datetime] = utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions = sessions
        self._channel = channel
        self._config = config
        self._clock = clock
        self._mono = monotonic
        self._next_ok: dict[str, float] = {}
        self._recent: deque[float] = deque()
        self.wake = asyncio.Event()

    # --- pacing ---------------------------------------------------------------------

    def _ready_at(self, address: str) -> float:
        """The monotonic time from which this chat may get its next message."""
        now = self._mono()
        while self._recent and self._recent[0] <= now - 1.0:
            self._recent.popleft()
        overall = self._recent[0] + 1.0 if len(self._recent) >= self._config.per_second else 0.0
        return max(overall, self._next_ok.get(address, 0.0))

    def _sent(self, address: str) -> None:
        now = self._mono()
        self._recent.append(now)
        self._next_ok[address] = now + self._config.per_chat_seconds

    # --- the loop -------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            held: float | None = None
            try:
                done, held = await self._pass()
            except Unauthorized:
                raise
            except Exception as exc:
                # Exception texts can carry the bot token: log only the redacted text.
                log.error("sender_pass_failed", error=safe_error(exc, self._config.token))
                done = 0
            if done == 0:
                # Rows held back only by pacing are due again soon: don't idle past that.
                timeout = self._config.idle_seconds
                if held is not None:
                    timeout = min(timeout, max(0.0, held - self._mono()))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wait(stop), timeout=timeout)
                self.wake.clear()

    async def _wait(self, stop: asyncio.Event) -> None:
        waiters = [asyncio.ensure_future(self.wake.wait()), asyncio.ensure_future(stop.wait())]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def pass_once(self) -> int:
        """One pass over the due rows; returns how many were sent (or attempted)."""
        done, _ = await self._pass()
        return done

    async def _pass(self) -> tuple[int, float | None]:
        """A pass, plus the earliest monotonic time a row held back by pacing may go."""
        now = self._clock()
        async with self._sessions() as db:
            notes = await apply_digests(db, now)
            await db.commit()
            if notes:
                # After the commit: the digest locked notifications, the notes lock incidents
                # (in ID order). Losing them must not stop the sends.
                try:
                    for incident_id, message in sorted(notes):
                        await note(db, incident_id, message, now)
                    await db.commit()
                except Exception as exc:
                    log.error("digest_notes_failed", error=safe_error(exc, self._config.token))
                    await db.rollback()
            due = (
                await db.execute(
                    select(Notification.id, NotificationChannel.address)
                    .join(NotificationChannel, NotificationChannel.id == Notification.channel_id)
                    .where(
                        or_(Notification.status == "pending", Notification.sync_pending),
                        Notification.run_after <= now,
                    )
                    # New messages before edits due at the same time.
                    .order_by(
                        Notification.kind != "approval",  # approvals first
                        Notification.run_after,
                        Notification.status != "pending",
                        Notification.id,
                    )
                    .limit(self._config.batch)
                )
            ).all()
        done = 0
        held: float | None = None
        for notification_id, address in due:
            ready_at = self._ready_at(address)
            if ready_at > self._mono():
                held = ready_at if held is None else min(held, ready_at)
                continue
            if await self._process(notification_id, now):
                self._sent(address)
                done += 1
        return done, held

    async def _process(self, notification_id: uuid.UUID, now: datetime) -> bool:
        """Claim, call, record. True when the channel was called (or a call was attempted)."""
        async with self._sessions() as db:
            try:
                async with db.begin_nested():
                    call = await self._claim(db, notification_id, now)
                await db.commit()
            except Exception as exc:
                await self._fail(db, notification_id, exc, now)
                return True
            if call is None:
                return False
            # No transaction is open here: the HTTP call holds no row locks.
            try:
                outcome = await self._call(call)
                async with db.begin_nested():
                    await self._record(db, notification_id, call, outcome, now)
                await db.commit()
            except Unauthorized:
                # Nothing was written since the claim's commit. The claim lapses and the row is
                # due again (a pending send, or an edit whose sync_pending was kept); the runner
                # handles the channel status.
                await self._recover(db)
                raise
            except Exception as exc:
                await self._fail(db, notification_id, exc, now)
            return True

    @staticmethod
    async def _recover(db: AsyncSession) -> None:
        """Roll back only a transaction that can't continue (e.g. a failed commit or flush).

        A failure inside a phase is already undone by its savepoint; a full rollback then
        would only throw away the session's state."""
        transaction = db.get_transaction()
        if transaction is not None and not transaction.is_active:
            await db.rollback()

    async def _fail(
        self, db: AsyncSession, notification_id: uuid.UUID, exc: Exception, now: datetime
    ) -> None:
        """Log and count an unexpected failure. Never raises: the other rows go on."""
        self._log_failure(notification_id, exc)
        try:
            await self._recover(db)
            await self._count_failure(db, notification_id, exc, now)
        except Exception as again:
            log.error(
                "notification_failure_not_counted",
                notification_id=str(notification_id),
                error=safe_error(again, self._config.token),
            )
            with contextlib.suppress(Exception):
                await db.rollback()

    def _log_failure(self, notification_id: uuid.UUID, exc: Exception) -> None:
        log.error(
            "notification_failed",
            notification_id=str(notification_id),
            error=safe_error(exc, self._config.token),
        )

    async def _count_failure(
        self, db: AsyncSession, notification_id: uuid.UUID, exc: Exception, now: datetime
    ) -> None:
        row = await db.get(
            Notification, notification_id, populate_existing=True, with_for_update=True
        )
        if row is None:
            return
        self._retry(row, safe_error(exc, self._config.token), now)
        await db.commit()

    def _retry(self, row: Notification, error: str, now: datetime) -> bool:
        """Count a failed try. True when this was the last one."""
        row.attempts += 1
        row.last_error = error
        if row.attempts >= MAX_ATTEMPTS:
            if row.status == "pending":
                row.status = "failed"
            row.sync_pending = False
            return True
        row.run_after = now + timedelta(seconds=BACKOFF_SECONDS[row.attempts - 1])
        return False

    # --- locks ----------------------------------------------------------------------

    async def _lock(
        self, db: AsyncSession, notification_id: uuid.UUID, now: datetime, *, claim: bool
    ) -> Notification | None:
        """Lock agent → incident or approval request → notification. Claims skip a locked
        row and re-check that it is due; the record waits for it."""
        parents = (
            await db.execute(
                select(Notification.incident_id, Notification.approval_request_id).where(
                    Notification.id == notification_id
                )
            )
        ).first()
        incident_id, approval_id = parents if parents is not None else (None, None)
        if incident_id is not None:
            agent_id = await db.scalar(select(Incident.agent_id).where(Incident.id == incident_id))
            if agent_id is not None:
                await db.execute(
                    select(Agent.id)
                    .where(Agent.id == agent_id)
                    .with_for_update(read=True, key_share=True)
                )
            await db.execute(
                select(Incident.id)
                .where(Incident.id == incident_id)
                .with_for_update(key_share=True)
            )
        elif approval_id is not None:
            agent_id = await db.scalar(
                select(ApprovalRequest.agent_id).where(ApprovalRequest.id == approval_id)
            )
            if agent_id is not None:
                await db.execute(
                    select(Agent.id)
                    .where(Agent.id == agent_id)
                    .with_for_update(read=True, key_share=True)
                )
            await db.execute(
                select(ApprovalRequest.id)
                .where(ApprovalRequest.id == approval_id)
                .with_for_update(key_share=True)
            )
        stmt = select(Notification).where(Notification.id == notification_id)
        if claim:
            stmt = stmt.where(
                or_(Notification.status == "pending", Notification.sync_pending),
                Notification.run_after <= now,
            ).with_for_update(skip_locked=True)
        else:
            stmt = stmt.with_for_update()
        row = await db.scalar(stmt.execution_options(populate_existing=True))
        if row is None or row.incident_id != incident_id or row.approval_request_id != approval_id:
            return None
        return row

    # --- phase A: claim and render --------------------------------------------------

    async def _claim(
        self, db: AsyncSession, notification_id: uuid.UUID, now: datetime
    ) -> _Call | None:
        row = await self._lock(db, notification_id, now, claim=True)
        if row is None:
            return None
        channel = await db.get(NotificationChannel, row.channel_id, populate_existing=True)
        assert channel is not None
        if row.status == "pending":
            return await self._claim_send(db, row, channel, now)
        return await self._claim_sync(db, row, channel, now)

    @staticmethod
    async def _may_act(db: AsyncSession, row: Notification, channel: NotificationChannel) -> bool:
        """Whether the message's recipient may still act on its buttons (pausing alerts
        doesn't stop edits to messages already sent)."""
        return row.workspace_id is not None and await can_act(db, channel, row.workspace_id)

    def _linked(self, msg: Message) -> Message:
        """A stored message's path becomes a link when the public URL is set, as in alerts."""
        if msg.link is not None or msg.path is None:
            return msg
        link = public_link(self._config.public_url, msg.path)
        return dataclasses.replace(msg, link=link, path=None) if link is not None else msg

    async def _eligible(
        self, db: AsyncSession, row: Notification, channel: NotificationChannel
    ) -> bool:
        if row.kind == "system":
            return True
        if row.kind == "test":
            return channel.unlinked_at is None
        return row.workspace_id is not None and await can_receive(db, channel, row.workspace_id)

    async def _claim_send(
        self, db: AsyncSession, row: Notification, channel: NotificationChannel, now: datetime
    ) -> _Call | None:
        if not await self._eligible(db, row, channel):
            row.status, row.sync_pending = "skipped", False
            return None
        if row.kind == "approval":
            return await self._claim_send_approval(db, row, channel, now)
        silent = False
        digest: str | None = None
        if row.kind == "alert":
            view = await load_view(db, row, public_url=self._config.public_url, now=now)
            draft = draft_incident(view, now)
            silent = view.status == "resolved"
            msg = await with_tokens(db, draft, row.id, view, now)
            digest = content_hash(draft)
        else:
            msg = self._linked(Message.from_json(row.body or {}))
        parent_id: str | None = None
        if row.kind == "reply" and row.parent_id is not None:
            parent_id = await db.scalar(
                select(Notification.external_message_id).where(Notification.id == row.parent_id)
            )
        # Rendered from the current state, so earlier edit marks are covered; one raised
        # during the call sets sync_pending again and survives the record.
        row.run_after = now + timedelta(seconds=CLAIM_SECONDS)
        row.sync_pending = False
        if parent_id is not None:
            return _Call("reply", channel.address, msg, False, parent_id, digest)
        return _Call("send", channel.address, msg, silent, None, digest)

    async def _claim_send_approval(
        self, db: AsyncSession, row: Notification, channel: NotificationChannel, now: datetime
    ) -> _Call | None:
        view = await load_approval_view(db, row, public_url=self._config.public_url, now=now)
        if view.status != "pending":
            row.status, row.sync_pending = "skipped", False  # ended before it went out
            return None
        draft = draft_approval(view, now)
        msg = await approval_with_tokens(db, draft, row.id, view, now)
        row.run_after = now + timedelta(seconds=CLAIM_SECONDS)
        row.sync_pending = False
        return _Call("send", channel.address, msg, False, None, content_hash(draft))

    async def _claim_sync(
        self, db: AsyncSession, row: Notification, channel: NotificationChannel, now: datetime
    ) -> _Call | None:
        if row.kind == "approval":
            return await self._claim_sync_approval(db, row, channel, now)
        if row.kind != "alert" or row.status != "sent" or row.external_message_id is None:
            row.sync_pending = False
            return None
        if row.pending_confirm_until is not None and row.pending_confirm_until <= now:
            row.pending_confirm, row.pending_confirm_until = None, None
        view = await load_view(db, row, public_url=self._config.public_url, now=now)
        if not await self._may_act(db, row, channel):
            # Unlinked, or no longer an owner: one last edit takes the buttons away, then no
            # more edits. Open tokens or an unconfirmed edit (content_hash None) mean the
            # visible buttons may still be live.
            voided = await tokens.void_open(db, row.id, now)
            if not voided and row.content_hash is not None:
                row.sync_pending = False
                return None
            row.pending_confirm, row.pending_confirm_until = None, None
            msg = dataclasses.replace(
                draft_incident(dataclasses.replace(view, pending_confirm=None), now), actions=()
            )
            digest = content_hash(msg)
        else:
            draft = draft_incident(view, now)
            digest = content_hash(draft)
            if digest == row.content_hash:
                row.sync_pending = False
                self._await_confirm_expiry(row)
                return None
            msg = await with_tokens(db, draft, row.id, view, now)
        # The visible buttons' tokens are void from here: until the edit lands, the message
        # counts as stale, so a later state equal to the old one still edits.
        row.content_hash = None
        # sync_pending stays True: if the call never records (a crash, Unauthorized), the row
        # is due again once the claim lapses. A _mark_sync during the call moves run_after
        # off claim_until, which tells the record not to clear it.
        claim_until = now + timedelta(seconds=CLAIM_SECONDS)
        row.run_after = claim_until
        return _Call(
            "edit", channel.address, msg, False, row.external_message_id, digest, claim_until
        )

    async def _claim_sync_approval(
        self, db: AsyncSession, row: Notification, channel: NotificationChannel, now: datetime
    ) -> _Call | None:
        """Edits come only from an explicit mark (the request ended, or a resync): a pending
        message's countdown changes its hash over time, but time alone never edits it."""
        if row.status != "sent" or row.external_message_id is None:
            row.sync_pending = False
            return None
        view = await load_approval_view(db, row, public_url=self._config.public_url, now=now)
        draft = draft_approval(view, now)
        if not await self._may_act(db, row, channel):
            # As for alerts: one last edit takes the buttons away, then no more edits.
            voided = await tokens.void_open(db, row.id, now)
            if not voided and row.content_hash is not None:
                row.sync_pending = False
                return None
            msg = dataclasses.replace(draft, actions=())
            digest = content_hash(msg)
        else:
            digest = content_hash(draft)
            if digest == row.content_hash:
                row.sync_pending = False
                return None
            msg = (
                await approval_with_tokens(db, draft, row.id, view, now) if draft.actions else draft
            )
        row.content_hash = None
        claim_until = now + timedelta(seconds=CLAIM_SECONDS)
        row.run_after = claim_until
        return _Call(
            "edit", channel.address, msg, False, row.external_message_id, digest, claim_until
        )

    def _await_confirm_expiry(self, row: Notification) -> None:
        if row.pending_confirm is not None and row.pending_confirm_until is not None:
            # Come back when the confirmation runs out, to restore the normal buttons.
            row.sync_pending, row.run_after = True, row.pending_confirm_until

    # --- the call: no transaction open ------------------------------------------------

    async def _call(self, call: _Call) -> _Outcome:
        try:
            try:
                message_id = await self._invoke(call, call.msg)
            except PermanentError as exc:
                if call.msg.link is None:
                    raise
                # A self-hosted URL the channel won't take as a button: once more, as text.
                log.warning("link_button_rejected", error=safe_error(exc, self._config.token))
                message_id = await self._invoke(call, _link_as_text(call.msg))
        except Unauthorized:
            raise
        except ChannelError as exc:
            return _Outcome(error=exc)
        return _Outcome(message_id=message_id)

    async def _invoke(self, call: _Call, msg: Message) -> str | None:
        if call.kind == "edit":
            assert call.target is not None
            await self._channel.edit(call.address, call.target, msg)
            return None
        if call.kind == "reply":
            assert call.target is not None
            return await self._channel.reply(call.address, call.target, msg, silent=False)
        return await self._channel.send(call.address, msg, silent=call.silent)

    # --- phase B: record --------------------------------------------------------------

    async def _record(
        self,
        db: AsyncSession,
        notification_id: uuid.UUID,
        call: _Call,
        outcome: _Outcome,
        now: datetime,
    ) -> None:
        row = await self._lock(db, notification_id, now, claim=False)
        if row is None:
            return  # deleted with its incident meanwhile
        channel = await db.get(NotificationChannel, row.channel_id, populate_existing=True)
        assert channel is not None
        if call.kind == "edit":
            await self._record_edit(db, row, channel, call, outcome, now)
        else:
            await self._record_send(db, row, channel, call, outcome, now)

    async def _record_send(
        self,
        db: AsyncSession,
        row: Notification,
        channel: NotificationChannel,
        call: _Call,
        outcome: _Outcome,
        now: datetime,
    ) -> None:
        exc = outcome.error
        if isinstance(exc, RateLimited):
            row.run_after = now + timedelta(seconds=exc.retry_after)
            return
        if isinstance(exc, RecipientUnreachable):
            await self._unreachable(db, row, channel, safe_error(exc, self._config.token), now)
            return
        if isinstance(exc, PermanentError):
            error = safe_error(exc, self._config.token)
            row.status, row.last_error, row.sync_pending = "failed", error, False
            await self._failed_event(db, row, channel, error, now)
            return
        if exc is not None:
            error = safe_error(exc, self._config.token)
            if self._retry(row, error, now) and row.kind == "alert":
                await self._failed_event(db, row, channel, error, now)
            return
        row.status, row.sent_at, row.external_message_id = "sent", now, outcome.message_id
        row.attempts, row.last_error = 0, None
        row.run_after = now  # an edit marked during the call goes out promptly
        if call.hash is not None:
            row.content_hash = call.hash
        channel.delivery_error, channel.delivery_error_at = None, None
        if row.kind == "alert" and row.incident_id is not None:
            incident = await db.get(Incident, row.incident_id, populate_existing=True)
            assert incident is not None
            if incident.notified_at is None:
                incident.notified_at = now
            await note(
                db, incident.id, f"Alert sent to {await self._email(db, channel)} on Telegram", now
            )
            await notify_changes(db, incident.workspace_id, [], [], incident_ids=[incident.id])

    async def _record_edit(
        self,
        db: AsyncSession,
        row: Notification,
        channel: NotificationChannel,
        call: _Call,
        outcome: _Outcome,
        now: datetime,
    ) -> None:
        exc = outcome.error
        if isinstance(exc, RateLimited):
            row.run_after = now + timedelta(seconds=exc.retry_after)  # sync_pending stays True
            return
        if isinstance(exc, (MessageGone, PermanentError)):
            row.sync_pending, row.last_error = False, safe_error(exc, self._config.token)
            return
        if isinstance(exc, RecipientUnreachable):
            await self._unreachable(db, row, channel, safe_error(exc, self._config.token), now)
            row.sync_pending = False
            return
        if exc is not None:
            self._retry(row, safe_error(exc, self._config.token), now)
            return
        row.content_hash, row.edited_at, row.attempts = call.hash, now, 0
        channel.delivery_error, channel.delivery_error_at = None, None
        if row.run_after == call.claim_until:
            # No newer _mark_sync arrived during the call: this edit is the latest state.
            row.sync_pending, row.run_after = False, now
            self._await_confirm_expiry(row)
        # Otherwise sync_pending stays True with the newer run_after: edit again.

    async def _email(self, db: AsyncSession, channel: NotificationChannel) -> str:
        return await db.scalar(select(User.email).where(User.id == channel.user_id)) or "someone"

    async def _unreachable(
        self,
        db: AsyncSession,
        row: Notification,
        channel: NotificationChannel,
        error: str,
        now: datetime,
    ) -> None:
        channel.delivery_error, channel.delivery_error_at = error, now
        if row.status == "pending":
            row.status = "skipped"
        row.last_error = error
        await skip_pending(db, channel.id, exclude=row.id)

    async def _failed_event(
        self,
        db: AsyncSession,
        row: Notification,
        channel: NotificationChannel,
        error: str,
        now: datetime,
    ) -> None:
        if row.kind != "alert" or row.incident_id is None:
            return
        email = await self._email(db, channel)
        await note(db, row.incident_id, f"Telegram delivery failed for {email}: {error}", now)


def _link_as_text(msg: Message) -> Message:
    assert msg.link is not None
    line = f"{msg.link.label}: {msg.link.url}"
    return dataclasses.replace(msg, lines=(*msg.lines, line), link=None, path=None)
