"""CrewAI adapter.

    from haltwatch.adapters.crewai import install
    install(summaries={"send_email": lambda to, subject, **_: f"Email to {to}: {subject}"})

CrewAI's hooks are process-wide, so `install()` is called once, at startup: it registers
before and after hooks for every LLM and tool call, plus handlers for the kickoff started,
completed and failed events. Calling it again only replaces `summaries`; `uninstall()` removes
exactly what it added.

One `crew.kickoff()` (or `kickoff_async()`) is one run, keyed by the crew's `id` and told
apart from the same crew's next kickoff by CrewAI's kickoff event id; `kickoff_for_each` copies
the crew per input, so each input is its own run. Inside an outer `haltwatch.run()` the kickoff
joins that run. A kickoff whose end never arrives is closed with RunEvicted once it has been
idle an hour, when too many runs are open, or (unfailed, when no call of its own is in flight)
when the same crew starts its next kickoff.

A stop leaves `kickoff()` as `crewai.hooks.HookAborted`, with the stop as its `__cause__`:
`haltwatch.stopped_by(error)` finds it. A denied tool is skipped and the model reads the reason.
A stop that lands at a tool (kill, budget, pause timeout, fail-closed) skips the tool, tells the
model "Stopped by Haltwatch: …", and takes effect at the next model call. Usage is the change in
the LLM's own token totals across each call.
"""

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

try:
    import crewai.hooks as crewai_hooks
    from crewai.events import (
        CrewKickoffCompletedEvent,
        CrewKickoffFailedEvent,
        CrewKickoffStartedEvent,
        crewai_event_bus,
    )
    from crewai.hooks import HookAborted
except ImportError as exc:  # pragma: no cover - exercised with the framework missing
    raise ImportError('The CrewAI adapter needs CrewAI: pip install "haltwatch[crewai]"') from exc

from haltwatch import api
from haltwatch.adapters import _kit as kit
from haltwatch.adapters._kit import RunEvicted
from haltwatch.errors import HaltwatchStop
from haltwatch.preview import Summary

FRAMEWORK = "crewai"
LABEL = "CrewAI"
STOPPED_TEXT = "Stopped by Haltwatch: {reason}"
HOOKS = (
    "register_before_llm_call_hook",
    "register_after_llm_call_hook",
    "register_before_tool_call_hook",
    "register_after_tool_call_hook",
    "unregister_before_llm_call_hook",
    "unregister_after_llm_call_hook",
    "unregister_before_tool_call_hook",
    "unregister_after_tool_call_hook",
)
USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cached_prompt_tokens", "cache_creation_tokens")
MAX_OPEN_RUNS = 1000  # runs whose end never came (a kickoff event that never arrived)
IDLE_LIMIT_S = 3600.0  # an open run with no activity this long is closed

_now: Callable[[], float] = time.monotonic  # tests patch it
log = logging.getLogger("haltwatch")
_unstamped_logged = False  # an event without a timestamp was logged once


class ModelCallFailed(Exception):
    """A model call that raised: CrewAI retried it, and no after-LLM hook reported back."""

    def __init__(self) -> None:
        super().__init__("The model call failed before it returned")


ToolKey = tuple[str, str, int]  # (agent role, tool name, a per-run counter)


@dataclass
class _Model:
    """An agent's model call in flight: one per (crew, agent role), since agents in a crew
    with async_execution tasks call their models at the same time."""

    handle: kit.ModelHandle
    usage_before: dict[str, int] | None


@dataclass
class _Crew:
    run: kit.RunHandle | None  # None for calls outside any crew: each is a run of its own
    seen: float
    kickoff: str | None = None  # CrewAI's id for this kickoff; None when it isn't known
    models: dict[str, _Model] = field(default_factory=dict)  # agent role -> call in flight
    # Set only in a crew's run: outside a crew each call is its own run, and asks the gate.
    stopping: HaltwatchStop | None = None
    tools: dict[ToolKey, kit.ToolHandle] = field(default_factory=dict)
    counter: int = 0
    texts: dict[ToolKey, str] = field(default_factory=dict)
    started_at: datetime | None = None  # when this kickoff's started event was created

    def close(self, error: BaseException | None) -> None:
        """Finish the calls left open, then end the run."""
        for model in self.models.values():
            model.handle.finish(error=error or ModelCallFailed())
        for handle in self.tools.values():
            handle.finish(error)
        if self.run is not None:
            self.run.close(error)


_lock = threading.Lock()
_crews: OrderedDict[str, _Crew] = OrderedDict()  # crew id -> state, least recently active first
_summaries: dict[str, Summary] = {}
_installed: list[Callable[[], object]] = []  # how to undo each registration we made
# Kickoffs whose run was closed when their crew's next kickoff began: their completed or
# failed event, handled late, is ignored. Oldest first, at most MAX_OPEN_RUNS.
_retired: OrderedDict[str, None] = OrderedDict()


# --- the run map --------------------------------------------------------------------------


def _key(context: Any) -> tuple[str, bool, str | None]:
    """The state key for a hook context, whether it belongs to a crew, and the crew's
    current kickoff id."""
    crew = getattr(context, "crew", None)
    if crew is not None:
        return str(crew.id), True, _kickoff(crew)
    # A call outside any crew (an Agent or LLM used directly): gated, but no run of its own.
    agent = getattr(context, "agent", None)
    return f"agent-{id(agent) if agent is not None else threading.get_ident()}", False, None


def _kickoff(crew: Any) -> str | None:
    """The id CrewAI gives each kickoff of a crew (set as the kickoff starts, and given back
    as the completed or failed event's started_event_id)."""
    kickoff = getattr(crew, "_kickoff_event_id", None)
    return kickoff if isinstance(kickoff, str) and kickoff else None


def _seen(key: str) -> _Crew | None:
    """The open state of a key, now marked active. Call with the lock held."""
    state = _crews.get(key)
    if state is not None:
        state.seen = _now()
        _crews.move_to_end(key)
    return state


def _admit(key: str, state: _Crew) -> list[_Crew]:
    """Add a run, removing runs idle longer than IDLE_LIMIT_S, then the least recently active
    while too many are open. Call with the lock held; close the returned runs outside it."""
    now = _now()
    evicted: list[_Crew] = []
    while _crews:
        oldest, open_state = next(iter(_crews.items()))
        if now - open_state.seen <= IDLE_LIMIT_S and len(_crews) < MAX_OPEN_RUNS:
            break
        evicted.append(_crews.pop(oldest))
    _crews[key] = state
    return evicted


def _state(
    key: str, in_crew: bool, kickoff: str | None = None, stamp: datetime | None = None
) -> tuple[_Crew, list[_Crew], list[_Crew]]:
    """The state of a key, opening its run when there is none. Call with the lock held.

    Returns the state, the runs to close with RunEvicted, and the runs to close unfailed: a
    crew's earlier kickoff, ended though its completed event isn't handled yet."""
    state = _seen(key)
    if state is not None and not _replaced(state, kickoff):
        if state.started_at is None:
            state.started_at = stamp  # a hook opened the run before the started event came
        return state, [], []
    ended: list[_Crew] = []
    evicted: list[_Crew] = []
    if state is not None:
        del _crews[key]
        if state.kickoff is not None:
            _retired[state.kickoff] = None
            while len(_retired) > MAX_OPEN_RUNS:
                _retired.popitem(last=False)
        # A crew runs one kickoff at a time, so the earlier one is over. A call it left in
        # flight never reported back: that run is closed as evicted, not as a success.
        (evicted if state.models or state.tools else ended).append(state)
    run = kit.open_run(FRAMEWORK) if in_crew else None
    state = _Crew(run, _now(), kickoff if in_crew else None, started_at=stamp)
    return state, [*evicted, *_admit(key, state)], ended


def _replaced(state: _Crew, kickoff: str | None) -> bool:
    """Whether a hook's kickoff id shows the open state belongs to an earlier kickoff."""
    return kickoff is not None and state.kickoff is not None and kickoff != state.kickoff


def _evict(evicted: list[_Crew], ended: list[_Crew] | None = None) -> None:
    for state in evicted:
        try:
            state.close(RunEvicted())
        except Exception:
            api._internal_error()
    for state in ended or ():
        try:
            state.close(state.stopping)
        except Exception:
            api._internal_error()


def _stamp(event: Any) -> datetime | None:
    """When CrewAI created the event (an aware UTC time, set just before it is emitted), so it
    orders events across threads and kickoffs even when their handlers run late. Not
    emission_sequence: that counter restarts at every top-level kickoff and in every thread.
    None when the event has no usable timestamp."""
    global _unstamped_logged
    stamp = getattr(event, "timestamp", None)
    if isinstance(stamp, datetime) and stamp.tzinfo is not None:
        return stamp
    if not _unstamped_logged:
        _unstamped_logged = True
        log.debug("CrewAI events carry no timestamp; late events matched by id only")
    return None


def _close(
    key: str, kickoff: str | None, error: BaseException | None, stamp: datetime | None
) -> None:
    """End a kickoff's run. The event of a kickoff whose run was already closed by the crew's
    next kickoff (handled late) leaves the open run alone.

    CrewAI's event bus sets `started_event_id` to the innermost open scope, which after a
    failure can be a task's rather than the kickoff's. So a known earlier kickoff is ignored,
    and so is an event emitted before the open run's kickoff started; any other event ends
    the crew's open run."""
    with _lock:
        if kickoff is not None and kickoff in _retired:
            del _retired[kickoff]
            return
        state = _crews.get(key)
        started = state.started_at if state is not None else None
        if started is not None and stamp is not None and stamp < started:
            return  # an earlier kickoff's event, handled late
        state = _crews.pop(key, None)
    if state is not None:
        state.close(state.stopping or error)


# --- kickoff events -----------------------------------------------------------------------


def _on_started(source: Any, event: CrewKickoffStartedEvent) -> None:
    try:
        with _lock:
            _, evicted, ended = _state(str(source.id), True, _kickoff(source), _stamp(event))
        _evict(evicted, ended)
    except Exception:
        api._internal_error()


def _started_id(event: Any) -> str | None:
    started = getattr(event, "started_event_id", None)
    return started if isinstance(started, str) and started else None


def _on_completed(source: Any, event: CrewKickoffCompletedEvent) -> None:
    try:
        _close(str(source.id), _started_id(event), None, _stamp(event))
    except Exception:
        api._internal_error()


def _on_failed(source: Any, event: CrewKickoffFailedEvent) -> None:
    try:
        error = event.error
        failure = error if isinstance(error, BaseException) else RuntimeError(error)
        _close(str(source.id), _started_id(event), failure, _stamp(event))
    except Exception:
        api._internal_error()


# --- model calls --------------------------------------------------------------------------


def _model(llm: Any) -> tuple[str, str]:
    model = getattr(llm, "model", None) or (llm if isinstance(llm, str) else "unknown")
    provider, name = kit.provider_for(str(model))
    own = getattr(llm, "provider", None)
    if provider == "unknown" and isinstance(own, str) and own:
        provider = own
    return provider, name


def _usage(llm: Any) -> dict[str, int] | None:
    totals = getattr(llm, "_token_usage", None)
    if not isinstance(totals, Mapping):
        return None
    return {k: v for k, v in totals.items() if isinstance(v, int)}


def _role(context: Any) -> str | None:
    role = getattr(getattr(context, "agent", None), "role", None)
    return str(role) if role else None


def _abort(stop: HaltwatchStop) -> HookAborted:
    aborted = HookAborted(str(stop))
    aborted.__cause__ = stop
    return aborted


def _before_llm(context: Any) -> None:
    try:
        key, in_crew, kickoff = _key(context)
        role = _role(context)
        with _lock:
            state, evicted, ended = _state(key, in_crew, kickoff)
            previous = state.models.pop(role or "", None)
            stopping = state.stopping if in_crew else None
            run = state.run
        _evict(evicted, ended)
        if previous is not None:  # this agent's previous call raised and was retried
            previous.handle.finish(error=ModelCallFailed())
        if stopping is not None:
            raise _abort(stopping)
        llm = context.llm
        usage_before = _usage(llm)
        provider, model = _model(llm)
        try:
            handle = kit.before_model(run, provider=provider, model=model, agent=role)
        except HaltwatchStop as stop:
            if in_crew:
                with _lock:
                    state.stopping = stop
            raise _abort(stop) from stop
        with _lock:
            state.models[role or ""] = _Model(handle, usage_before)
    except HookAborted:
        raise
    except Exception:
        api._internal_error()
    return None


def _delta(before: dict[str, int] | None, after: dict[str, int] | None, key: str) -> int | None:
    if before is None or after is None or key not in after:
        return None
    return after[key] - before.get(key, 0)


def _after_llm(context: Any) -> None:
    try:
        key, _, kickoff = _key(context)
        with _lock:
            state = _seen(key)
            if state is None or _replaced(state, kickoff):
                return None
            model = state.models.pop(_role(context) or "", None)
        if model is None:
            return None
        handle, before = model.handle, model.usage_before
        after = _usage(context.llm)
        tokens_in, tokens_out, cached, written = (_delta(before, after, k) for k in USAGE_KEYS)
        handle.finish(
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            cached_input_tokens=cached,
            cache_write_tokens=written,
        )
    except Exception:
        api._internal_error()
    return None


# --- tool calls ---------------------------------------------------------------------------


def _before_tool(context: Any) -> bool | None:
    try:
        key, in_crew, kickoff = _key(context)
        name = str(context.tool_name)
        with _lock:
            state, evicted, ended = _state(key, in_crew, kickoff)
            state.counter += 1
            call: ToolKey = (_role(context) or "", name, state.counter)
            run = state.run
        _evict(evicted, ended)
        try:
            handle = kit.before_tool(
                run,
                name,
                context.tool_input,
                summary=_summaries.get(name),
                agent=_role(context),
            )
        except HaltwatchStop as stop:
            with _lock:
                state.texts[call] = STOPPED_TEXT.format(reason=stop)
                if in_crew:
                    state.stopping = stop  # the next model call in this run raises it
            return False
        with _lock:
            if handle.denied is not None:
                state.texts[call] = handle.denied
            else:
                state.tools[call] = handle
        return False if handle.denied is not None else None
    except Exception:
        api._internal_error()
    return None


def _after_tool(context: Any) -> str | None:
    try:
        key, _, kickoff = _key(context)
        role, name = _role(context) or "", str(context.tool_name)
        with _lock:
            state = _seen(key)
            if state is None or _replaced(state, kickoff):
                return None
            # No call id: the oldest open call of this agent and tool is the one that ended.
            calls = [c for c in (*state.tools, *state.texts) if c[0] == role and c[1] == name]
            if not calls:
                return None
            call = min(calls, key=lambda c: c[2])
            text = state.texts.pop(call, None)
            handle = state.tools.pop(call, None)
        if text is not None:
            return text  # the denied or stopped call's span was finished by the gate
        if handle is not None:
            handle.finish()
    except Exception:
        api._internal_error()
    return None


def _refuse_degraded(context: Any) -> None:
    """Hooks this Haltwatch can't use: pass through, or refuse on a fail-closed agent."""
    try:
        kit.refuse_if_fail_closed()
    except HaltwatchStop as stop:
        raise _abort(stop) from stop
    except Exception:
        api._internal_error()
    return None


# --- install ------------------------------------------------------------------------------


def _hook(register: str, unregister: str, hook: Callable[[Any], Any]) -> None:
    """Register a hook, only when it can also be removed again."""
    add = getattr(crewai_hooks, register, None)
    remove = getattr(crewai_hooks, unregister, None)
    if not callable(add) or not callable(remove):
        return  # reported missing by install(): the adapter runs degraded
    add(hook)
    _installed.append(lambda: remove(hook))


def _handler(event_type: Any, handler: Callable[[Any, Any], None]) -> None:
    crewai_event_bus.register_handler(event_type, handler)
    _installed.append(lambda: crewai_event_bus.off(event_type, handler))


def install(*, summaries: Mapping[str, Summary] | None = None) -> None:
    """Gate every CrewAI model and tool call in this process. Calling it again
    only replaces `summaries`."""
    global _summaries
    _summaries = dict(summaries or {})
    with _lock:
        if _installed:
            return
        version = kit.installed_version("crewai")
        kit.register_framework(FRAMEWORK, version)
        missing = kit.missing_hooks(crewai_hooks, HOOKS)
        if missing:
            kit.report_degraded(LABEL, version, missing)
            _hook(
                "register_before_llm_call_hook", "unregister_before_llm_call_hook", _refuse_degraded
            )
            return
        _hook("register_before_llm_call_hook", "unregister_before_llm_call_hook", _before_llm)
        _hook("register_after_llm_call_hook", "unregister_after_llm_call_hook", _after_llm)
        _hook("register_before_tool_call_hook", "unregister_before_tool_call_hook", _before_tool)
        _hook("register_after_tool_call_hook", "unregister_after_tool_call_hook", _after_tool)
        _handler(CrewKickoffStartedEvent, _on_started)
        _handler(CrewKickoffCompletedEvent, _on_completed)
        _handler(CrewKickoffFailedEvent, _on_failed)


def uninstall() -> None:
    """Remove exactly the hooks and handlers install() added; other code's stay. Runs still
    open are closed with RunEvicted, since their end can no longer be seen."""
    with _lock:
        undo = list(_installed)
        _installed.clear()
        left = list(_crews.values())
        _crews.clear()
        _retired.clear()
    for remove in undo:
        try:
            remove()
        except Exception:
            api._internal_error()
    _evict(left)
