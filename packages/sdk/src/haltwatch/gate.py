"""The check before each run, model call and tool call.

Order: a 401 makes the gate a no-op; killed raises; paused holds (or raises); fail-closed
refuses model and tool calls once contact is stale; a model call then needs a lease with
balance. The gate only raises HaltwatchStop subclasses on purpose; callers catch anything else.
"""

import asyncio
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from haltwatch.approval import RULES_UNKNOWN, ApprovalFlow, Outcome
from haltwatch.control import Controller, ControlState
from haltwatch.errors import (
    AgentKilled,
    AgentPaused,
    BudgetExceeded,
    HaltwatchStop,
    HaltwatchUnavailable,
    ToolDenied,
)
from haltwatch.lease import Lease, RecentModels, parse_lease
from haltwatch.otlp import AttributeValue
from haltwatch.rules import Rule

Kind = Literal["run", "model", "tool"]
Decision = Literal["go", "hold"]
OnPause = Literal["hold", "raise"]
PERIOD_WORD = {"run": "run", "day": "daily", "month": "monthly"}
ASYNC_HOLD_STEP = 0.25
FAIL_CLOSED_MESSAGE = "Haltwatch can't be reached and this agent is set to fail closed"
SAFE_DENY = "Haltwatch couldn't check this tool call; denied to be safe"


def _count_internal_error() -> None:
    from haltwatch import api  # late import: api imports this module

    api._internal_error()


def _with_reason(prefix: str, state: ControlState) -> str:
    return f"{prefix}: {state.reason}" if state.reason else prefix


def _budget_message(data: dict[str, Any]) -> str:
    budget = data.get("budget")
    if isinstance(budget, dict) and budget.get("period") in PERIOD_WORD:
        return (
            f"Stopped by Haltwatch: {PERIOD_WORD[budget['period']]} budget exhausted "
            f"({budget.get('spent')} of {budget.get('limit')} {budget.get('currency')})"
        )
    return "Stopped by Haltwatch: this run was stopped"


@dataclass(frozen=True)
class ToolVerdict:
    attributes: dict[str, AttributeValue]
    error: HaltwatchStop | None = None


ALLOW = ToolVerdict({})


class Gate:
    def __init__(
        self,
        controller: Controller,
        *,
        on_pause: OnPause = "hold",
        pause_timeout: float = 1800.0,
        first_contact_wait: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        approval_poll: float = 2.0,
        approval_grace: float = 10.0,
    ) -> None:
        self._controller = controller
        self._on_pause = on_pause
        self._pause_timeout = pause_timeout
        self._first_contact_wait = first_contact_wait
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()  # guards _leases, _renewing and every Lease in them
        self._leases: dict[str, Lease] = {}
        self._renewing: dict[str, threading.Lock] = {}  # one lease request per run at a time
        self._recent = RecentModels()
        self._waited = False
        self._approvals = ApprovalFlow(
            controller, poll=approval_poll, grace=approval_grace, clock=clock
        )

    # --- public -------------------------------------------------------------------------

    def check(
        self, kind: Kind, trace_id: str | None = None, model: str | None = None
    ) -> str | None:
        holding, deadline = False, 0.0
        try:
            while True:
                decision, lease_id = self._decide(kind, trace_id, model)
                if decision == "go":
                    return lease_id
                if not holding:
                    holding, deadline = True, self._clock() + self._pause_timeout
                    self._controller.begin_hold()
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise AgentPaused(self._paused_too_long())
                self._controller.wait_for_change(
                    min(remaining, self._controller.hold_poll_interval)
                )
        finally:
            if holding:
                self._controller.end_hold()

    async def acheck(
        self, kind: Kind, trace_id: str | None = None, model: str | None = None
    ) -> str | None:
        holding, deadline = False, 0.0
        try:
            while True:
                if self._may_block(kind):  # a first-contact wait or a lease request
                    decision, lease_id = await asyncio.to_thread(
                        self._decide, kind, trace_id, model
                    )
                else:
                    decision, lease_id = self._decide(kind, trace_id, model)
                if decision == "go":
                    return lease_id
                if not holding:
                    holding, deadline = True, self._clock() + self._pause_timeout
                    self._controller.begin_hold()
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise AgentPaused(self._paused_too_long())
                await asyncio.sleep(min(remaining, ASYNC_HOLD_STEP))
        finally:
            if holding:
                self._controller.end_hold()

    def after_model(
        self,
        trace_id: str,
        model: str | None,
        tokens_in: int | None,
        tokens_out: int | None,
        cached: int | None,
        *,
        requested: str | None = None,
        cache_write: int | None = None,
    ) -> None:
        """`model` is the reported model; `requested` the one asked for, priced in its place
        when the lease has no price for the reported one. `cache_write` tokens are counted in
        `tokens_in`, like `cached`."""
        self._recent.use(model)  # e.g. a dated response model: the next renewal names it
        with self._lock:
            lease = self._leases.get(trace_id)
            if lease is not None:
                lease.spend(
                    model,
                    tokens_in,
                    tokens_out,
                    cached,
                    requested=requested,
                    cache_write=cache_write,
                )

    def remaining_usd(self, trace_id: str) -> Decimal | None:
        """The run's budget left in USD: the newest lease's `remaining_usd` less what the run
        spent since it was granted, floored at 0. None without a lease or a run budget."""
        with self._lock:
            lease = self._leases.get(trace_id)
            if lease is None or lease.remaining_usd is None:
                return None
            return max(Decimal(0), lease.remaining_usd - lease.consumed_usd)

    def end_run(self, trace_id: str) -> None:
        with self._lock:
            lease = self._leases.pop(trace_id, None)
            self._renewing.pop(trace_id, None)
            if lease is None or not lease.lease_id:
                return
            lease_id, consumed = lease.lease_id, lease.consumed_usd
        self._controller.queue_release(lease_id, consumed)

    @staticmethod
    def _guarded(rule: Rule) -> ToolVerdict:
        """An internal error after a deny or approve rule matched: deny, never run."""
        _count_internal_error()
        return ToolVerdict(
            {"haltwatch.rule.action": rule.action, "haltwatch.rule.pattern": rule.pattern},
            ToolDenied(SAFE_DENY),
        )

    def verdict_on_error(self) -> ToolVerdict:
        """An internal error escaped the rule check: a fail-closed agent denies the tool, a
        fail-open one runs it. Counts the error; never raises."""
        try:
            _count_internal_error()
            if self._controller.state.failure_mode != "fail_closed":
                return ALLOW
        except Exception:
            pass
        return ToolVerdict({}, ToolDenied(SAFE_DENY))

    # --- tool rules -----------------------------------------------------------------

    def _rule_step(self, tool_name: str) -> ToolVerdict | Rule:
        """allow, deny or a rules-unknown refusal; an approve rule is returned to the caller."""
        controller = self._controller
        if controller.disabled:
            return ALLOW
        rules = controller.rules
        if rules is None:
            if controller.state.failure_mode == "fail_closed":
                return ToolVerdict({}, HaltwatchUnavailable(RULES_UNKNOWN))
            return ALLOW
        rule = rules.match(tool_name)
        if rule is None or rule.action == "allow":
            return ALLOW
        if rule.action == "deny":
            return ToolVerdict(
                {"haltwatch.rule.action": "deny", "haltwatch.rule.pattern": rule.pattern},
                ToolDenied(f"Blocked by Haltwatch: the rule '{rule.pattern}' denies {tool_name}"),
            )
        return rule

    @staticmethod
    def _payload(
        tool_name: str, trace_id: str | None, input_fp: str | None, preview: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "trace_id": trace_id,
            "tool_name": tool_name,
            # No fingerprint: a fresh value, so this call never attaches to another's request
            "input_fp": input_fp or uuid.uuid4().hex,
            "preview": preview,
        }

    @staticmethod
    def _after(outcome: Outcome) -> ToolVerdict:
        attributes: dict[str, AttributeValue] = {
            "haltwatch.approval.status": outcome.status,
            "haltwatch.approval.wait_ms": outcome.wait_ms,
        }
        if outcome.request_id:
            attributes["haltwatch.approval.id"] = outcome.request_id
        if outcome.status == "approved":
            return ToolVerdict(attributes)
        if outcome.killed:
            return ToolVerdict(
                attributes, AgentKilled("Killed by Haltwatch while waiting for approval")
            )
        if outcome.status == "expired" and not outcome.reason:
            return ToolVerdict(attributes, ToolDenied("No answer in time; denied by Haltwatch"))
        return ToolVerdict(attributes, ToolDenied(outcome.reason or "Denied by Haltwatch"))

    def tool_rule(
        self,
        tool_name: str,
        trace_id: str | None,
        input_fp: str | None,
        preview: Callable[[], dict[str, Any]],
    ) -> ToolVerdict:
        step = self._rule_step(tool_name)
        if isinstance(step, ToolVerdict):
            return step
        try:
            outcome = self._approvals.run(self._payload(tool_name, trace_id, input_fp, preview()))
            verdict = self._after(outcome)
            if verdict.error is None:
                try:
                    self.check("tool")  # a kill raises; a pause holds until resume
                except HaltwatchStop as exc:
                    return ToolVerdict(verdict.attributes, exc)
            return verdict
        except HaltwatchStop:
            raise
        except Exception:
            return self._guarded(step)

    async def atool_rule(
        self,
        tool_name: str,
        trace_id: str | None,
        input_fp: str | None,
        preview: Callable[[], dict[str, Any]],
    ) -> ToolVerdict:
        step = self._rule_step(tool_name)
        if isinstance(step, ToolVerdict):
            return step
        try:
            outcome = await self._approvals.arun(
                self._payload(tool_name, trace_id, input_fp, preview())
            )
            verdict = self._after(outcome)
            if verdict.error is None:
                try:
                    await self.acheck("tool")
                except HaltwatchStop as exc:
                    return ToolVerdict(verdict.attributes, exc)
            return verdict
        except HaltwatchStop:
            raise
        except Exception:
            return self._guarded(step)

    # --- deciding -----------------------------------------------------------------------

    def _may_block(self, kind: Kind) -> bool:
        controller = self._controller
        if controller.disabled:
            return False
        return kind == "model" or (not controller.contacted and not self._waited)

    def _paused_too_long(self) -> str:
        state = self._controller.state
        return _with_reason("Paused by Haltwatch", state) + " for too long (pause_timeout)"

    def _unreachable_and_closed(self, state: ControlState) -> bool:
        """Fail-closed refuses only after a first contact (until then the SDK is fail-open,
        and stale() is True) and once that contact is over 15 s old."""
        controller = self._controller
        return state.failure_mode == "fail_closed" and controller.contacted and controller.stale()

    def _stop_or_hold(self, state: ControlState) -> Decision | None:
        if state.status == "killed":
            raise AgentKilled(_with_reason("Killed by Haltwatch", state))
        if state.status == "paused":
            if self._on_pause == "raise":
                raise AgentPaused(_with_reason("Paused by Haltwatch", state))
            return "hold"
        return None

    def _decide(
        self, kind: Kind, trace_id: str | None, model: str | None
    ) -> tuple[Decision, str | None]:
        controller = self._controller
        if controller.disabled:  # a 401: no-op mode
            return "go", None
        if not controller.contacted and not self._waited:
            controller.wait_first_contact(self._first_contact_wait)
            self._waited = True
            if controller.disabled:
                return "go", None
        state = controller.state
        if self._stop_or_hold(state) == "hold":
            return "hold", None
        if kind == "run":
            return "go", None
        if self._unreachable_and_closed(state):
            raise HaltwatchUnavailable(FAIL_CLOSED_MESSAGE)
        if kind != "model" or trace_id is None:
            return "go", None
        self._recent.use(model)
        return self._lease_step(trace_id, model)

    def _lease_step(self, trace_id: str, model: str | None) -> tuple[Decision, str | None]:
        with self._lock:
            lease = self._leases.get(trace_id)
            if lease is not None and not lease.needs_renewal(self._clock(), model):
                return "go", lease.lease_id
            renewing = self._renewing.setdefault(trace_id, threading.Lock())
        with renewing:  # threads of one run wait for one renewal instead of each asking
            now = self._clock()
            with self._lock:
                lease = self._leases.get(trace_id)
                if lease is not None and not lease.needs_renewal(now, model):
                    return "go", lease.lease_id
                reported = lease.consumed_usd if lease is not None else None
            models = self._recent.latest()
            payload: dict[str, Any] = {"trace_id": trace_id, "models": models}
            if lease is not None and lease.lease_id and reported is not None:
                payload["release_lease_id"] = lease.lease_id
                payload["reported_consumed_usd"] = str(reported)
            data = self._controller.request_lease(payload)
            if data is None:
                return self._unreachable(lease, now)
            if data.get("verdict") == "allow":
                fresh = parse_lease(data, now=now, wall_now=self._wall_clock(), asked=models)
                with self._lock:
                    if lease is not None and reported is not None:
                        # Spent on the old lease after its release was reported: carry it over
                        # so the next renewal or release reports it.
                        fresh.consumed_usd += lease.consumed_usd - reported
                    self._leases[trace_id] = fresh
                return "go", fresh.lease_id
            with self._lock:
                self._leases.pop(trace_id, None)  # the server released it with the request
        current = self._controller.state
        if self._stop_or_hold(current) == "hold":
            return "hold", None
        raise BudgetExceeded(_budget_message(data))

    def _unreachable(self, lease: Lease | None, now: float) -> tuple[Decision, str | None]:
        """No answer: unreachable, timed out, backing off after a 429 or 503, or a server
        error. Fail-closed refuses once contact is stale; otherwise the lease's local hard cap
        applies, and without a lease the call carries on."""
        if self._unreachable_and_closed(self._controller.state):
            raise HaltwatchUnavailable(FAIL_CLOSED_MESSAGE)
        if lease is None:
            return "go", None
        with self._lock:
            balance = lease.balance
        if not lease.unlimited and (
            (balance is not None and balance <= 0) or now >= lease.expires_at
        ):
            raise HaltwatchUnavailable(
                "Haltwatch can't be reached and this run's allowance is used up (budget unknown)"
            )
        return "go", lease.lease_id
