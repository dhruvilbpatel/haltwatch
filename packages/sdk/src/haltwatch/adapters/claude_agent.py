"""Claude Agent SDK adapter.

    from claude_agent_sdk import ClaudeAgentOptions
    from haltwatch.adapters.claude_agent import HaltwatchClient, query

    async for message in query(prompt="Where is order A1?", options=ClaudeAgentOptions(...)):
        ...

    async with HaltwatchClient(options=ClaudeAgentOptions(...)) as client:
        await client.query("Where is order A1?")
        async for message in client.receive_response():
            ...

Both are drop-ins for the SDK's own, with its signatures plus `summaries`. One prompt is one
run (inside an outer `haltwatch.run()` it joins that run). The SDK reports a model call only
after it happened, so Haltwatch checks between turns: when the prompt is sent and before every
tool call, built-in tools included. A kill, pause, spent budget or fail-closed refusal stops
the session there, and the stop (`AgentKilled`, `BudgetExceeded`, ...) is raised once the
response ends. A denied tool is skipped and Claude reads the reason.

As a backstop for one long reply with no tool calls, `query()` sets the SDK's own
`max_budget_usd` to the smaller of yours and the run budget left; when it stops the session you
get `BudgetExceeded`, not the SDK's `ResultError`, so one reply can slightly overshoot a run
budget. The cap applies to `query()` with the default transport only: HaltwatchClient and
query(transport=...) are checked between turns only; the SDK's budget cap is a CLI flag set at
spawn, so there your own `max_budget_usd` stands.

Haltwatch adds its hook matchers next to yours; the SDK runs the matchers of one event at the
same time, and the most restrictive answer applies.
"""

import dataclasses
import re
import threading
from collections import deque
from collections.abc import AsyncIterable, AsyncIterator, Callable, Mapping
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Any

try:
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        HookMatcher,
        Message,
        ResultError,
        ResultMessage,
        ToolUseBlock,
    )
    from claude_agent_sdk import query as sdk_query
except ImportError as exc:  # pragma: no cover - exercised with the framework missing
    raise ImportError(
        "The Claude Agent SDK adapter needs the Claude Agent SDK: "
        'pip install "haltwatch[claude-agent]"'
    ) from exc

if TYPE_CHECKING:
    from claude_agent_sdk import Transport

from haltwatch import api
from haltwatch.adapters import _kit as kit
from haltwatch.errors import BudgetExceeded, HaltwatchStop
from haltwatch.preview import Summary

FRAMEWORK = "claude-agent"
LABEL = "Claude Agent SDK"
HOOK_EVENTS = (
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "SubagentStart",
    "SubagentStop",
)
# What the adapter needs from the SDK; a version without them runs ungated (or refuses when the
# agent fails closed).
CLIENT_METHODS = ("connect", "query", "receive_messages", "receive_response", "disconnect")
OPTION_FIELDS = ("hooks", "max_budget_usd", "model")
BUDGET_CAP_SUBTYPE = "error_max_budget_usd"
BUDGET_CAP_TEXT = "Stopped by Haltwatch: run budget exhausted (the SDK's budget limit)"
NO_BUDGET_TEXT = "Stopped by Haltwatch: run budget exhausted"
DEFAULT_APPROVAL_TIMEOUT_S = 600
_ERROR_TYPE = re.compile(r"\s*(?:Error:\s*)?([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception))\b")

_reported: set[tuple[str, ...]] = set()


class ToolFailed(Exception):
    """A tool the CLI ran failed; the span's error type is the one its error text names."""


@lru_cache(maxsize=64)
def _failure_type(name: str) -> type[ToolFailed]:
    return type(name, (ToolFailed,), {"__qualname__": name})


def _tool_error(text: object) -> ToolFailed:
    match = _ERROR_TYPE.match(str(text or ""))
    return _failure_type(match.group(1))() if match else ToolFailed()


def _missing() -> list[str]:
    missing = kit.missing_hooks(ClaudeSDKClient, CLIENT_METHODS)
    fields = {f.name for f in dataclasses.fields(ClaudeAgentOptions)}
    missing += [name for name in OPTION_FIELDS if name not in fields]
    if missing and tuple(missing) not in _reported:
        _reported.add(tuple(missing))
        kit.report_degraded(LABEL, kit.installed_version("claude-agent-sdk"), missing)
    return missing


def _approval_timeout_s() -> int:
    """The longest approval wait the loaded rules allow (600 s when none is loaded)."""
    controller = api._controller
    rules = controller.rules if controller is not None else None
    timeouts = [r.timeout_s for r in rules.items if r.action == "approve"] if rules else []
    return max(timeouts, default=DEFAULT_APPROVAL_TIMEOUT_S)


def _tokens(usage: Mapping[str, Any], key: str) -> int | None:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _stop_output(stop: HaltwatchStop) -> dict[str, Any]:
    return {"continue_": False, "stopReason": str(stop)}


def _tool_stop_output(stop: HaltwatchStop) -> dict[str, Any]:
    """A stop at a tool call also denies the tool, whatever the CLI does with continue:false."""
    return {**_stop_output(stop), **_deny_output(str(stop))}


def _deny_output(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


# --- one run ----------------------------------------------------------------------------------


@dataclasses.dataclass
class _Reply:
    """A reply seen on the stream and not yet recorded: later frames of it (one message id)
    may carry a larger usage snapshot."""

    message_id: str
    handle: kit.ModelHandle | None
    provider: str
    model: str
    agent: str | None
    tokens_in: int | None
    tokens_out: int | None
    cached: int | None
    written: int | None

    def size(self) -> tuple[int, int]:
        return (self.tokens_out or 0), (self.tokens_in or 0) + (self.tokens_out or 0)


class _Session:
    """One prompt's run: its pending model turns, open tool calls and sub-agent labels.

    Hooks run in tasks the SDK spawns, alongside the task reading the stream. Every handle
    leaves the shared state under `_lock` before it is used, so a pending handle is either
    recorded (stream) or finished empty (hook or close), never both; and a reply is recorded
    under the same lock that close() takes, so nothing is recorded after the run closed.

    A reply may come as several frames with one message id, each with a usage snapshot. The
    newest reply is held, with the largest snapshot seen, and recorded when a frame of another
    reply arrives, at the next turn boundary (so the check sees its spend), or at close."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.run: kit.RunHandle | None = None
        self._provider, self._model = "anthropic", "claude"
        self._pending: deque[kit.ModelHandle] = deque()
        self._tool_uses: set[str] = set()  # tool_use ids of the replies recorded so far
        self._replies: set[str] = set()  # message ids seen (one reply may be split)
        self._held: _Reply | None = None  # the newest reply, recorded once it's complete
        self._tools: dict[str, kit.ToolHandle] = {}
        self._agents: dict[str, str] = {}  # running sub-agents: agent_id -> agent_type
        self.stop: HaltwatchStop | None = None
        self.closed = False

    async def open(self, model: str | None) -> None:
        """Start the run and check it for the first model turn. A refusal closes the run as
        stopped and raises, before anything reaches the CLI."""
        kit.register_framework(FRAMEWORK, kit.installed_version("claude-agent-sdk"))
        self.run = kit.open_run(FRAMEWORK)
        if model:
            self._provider, self._model = kit.provider_for(model)
        try:
            handle = await kit.acheck_run(self.run, provider=self._provider, model=self._model)
        except HaltwatchStop as stop:
            self.close(stop)
            raise
        self._add_pending(handle)

    def cap(self, user_cap: float | None) -> float | None:
        """The SDK's max_budget_usd: the smaller of the user's and the run budget left. With no
        run budget the user's value stands; a spent budget refuses the run (never a 0 cap)."""
        remaining = kit.remaining_budget_usd(self.run)
        if remaining is None:
            return user_cap
        try:
            cap = remaining if user_cap is None else min(Decimal(str(user_cap)), remaining)
            spent = cap <= 0
        except Exception:
            api._internal_error()
            return user_cap
        if spent:
            stop = BudgetExceeded(NO_BUDGET_TEXT)
            self.close(stop)
            raise stop
        return float(cap)

    def remember(self, stop: HaltwatchStop) -> HaltwatchStop:
        with self._lock:
            if self.stop is None:
                self.stop = stop
            return self.stop

    def _add_pending(self, handle: kit.ModelHandle) -> None:
        with self._lock:
            if not self.closed:
                self._pending.append(handle)
                return
        handle.finish()  # the run ended while the check ran

    async def next_turn(self, tool_use_id: str | None = None) -> HaltwatchStop | None:
        """A turn boundary: record the reply held so far (so the check sees its spend), finish
        pending turns that never came, then check the run for the next one. At a tool call
        whose reply the stream hasn't delivered yet, the oldest pending turn is that reply's
        and is kept."""
        with self._lock:
            if not self.closed:
                self._record_held()
            keep = None
            if tool_use_id is not None and tool_use_id not in self._tool_uses and self._pending:
                keep = self._pending.popleft()
            stale = list(self._pending)
            self._pending.clear()
            if keep is not None:
                self._pending.append(keep)
        for handle in stale:
            handle.finish()
        try:
            handle = await kit.acheck_run(self.run, provider=self._provider, model=self._model)
        except HaltwatchStop as stop:
            return self.remember(stop)
        self._add_pending(handle)
        return None

    def agent(self) -> str | None:
        with self._lock:
            return next(reversed(self._agents.values()), None)

    def agent_started(self, agent_id: str, agent_type: str) -> None:
        with self._lock:
            self._agents.pop(agent_id, None)
            self._agents[agent_id] = agent_type

    def agent_stopped(self, agent_id: str) -> None:
        with self._lock:
            self._agents.pop(agent_id, None)

    def add_tool(self, key: str, handle: kit.ToolHandle) -> None:
        with self._lock:
            if not self.closed:
                previous = self._tools.pop(key, None)
                self._tools[key] = handle
                handle = previous if previous is not None else kit.ToolHandle()
        handle.finish()  # a duplicate id, or the run already ended

    def finish_tool(self, key: str, error: BaseException | None) -> None:
        with self._lock:
            handle = self._tools.pop(key, None)
        if handle is not None:
            handle.finish(error)

    # --- the stream ---------------------------------------------------------------------------

    def observe(self, message: Message) -> None:
        try:
            if isinstance(message, AssistantMessage):
                self._reply(message)
            elif isinstance(message, ResultMessage):
                self._result(message)
        except Exception:
            api._internal_error()

    def _reply(self, message: AssistantMessage) -> None:
        usage = message.usage if isinstance(message.usage, Mapping) else {}
        cached = _tokens(usage, "cache_read_input_tokens")
        written = _tokens(usage, "cache_creation_input_tokens")
        tokens_in = _tokens(usage, "input_tokens")
        if tokens_in is not None:
            tokens_in += (cached or 0) + (written or 0)
        tokens_out = _tokens(usage, "output_tokens")
        provider, model = kit.provider_for(str(message.model or self._model))
        message_id = message.message_id or ""
        with self._lock:
            if self.closed:
                return  # a reply after the run closed is not recorded
            self._tool_uses.update(b.id for b in message.content if isinstance(b, ToolUseBlock))
            held = self._held
            if message_id and held is not None and held.message_id == message_id:
                # Another frame of the held reply: keep the largest usage snapshot.
                frame = dataclasses.replace(
                    held,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cached=cached,
                    written=written,
                )
                if frame.size() > held.size():
                    self._held = frame
                return
            if message_id in self._replies:
                return  # a frame of a reply already recorded (at a turn boundary)
            self._record_held()  # a new reply: the one before it is complete
            if message_id:
                self._replies.add(message_id)
            self._held = _Reply(
                message_id,
                self._pending.popleft() if self._pending else None,
                provider,
                model,
                next(reversed(self._agents.values()), None),
                tokens_in,
                tokens_out,
                cached,
                written,
            )
            if not message_id:
                self._record_held()  # no id: no later frame can be matched to it

    def _record_held(self) -> None:
        """Record the held reply and charge it to the run's lease. Call with the lock held,
        before the run is marked closed."""
        held, self._held = self._held, None
        if held is None:
            return
        kit.record_model(
            held.handle,
            self.run,
            provider=held.provider,
            model=held.model,
            input_tokens=held.tokens_in,
            output_tokens=held.tokens_out,
            cached_input_tokens=held.cached,
            cache_write_tokens=held.written,
            agent=held.agent,
        )

    def _result(self, message: ResultMessage) -> None:
        self._mark("haltwatch.claude.total_cost_usd", message.total_cost_usd)
        self._mark("haltwatch.claude.session_id", message.session_id)
        if self.stop is not None:
            self.close(self.stop)
        elif message.subtype == BUDGET_CAP_SUBTYPE:
            self.close(self.remember(BudgetExceeded(BUDGET_CAP_TEXT)))
        elif message.is_error:
            self.close(
                ResultError(
                    f"Claude Code returned an error result: {message.subtype}",
                    data={"subtype": message.subtype, "session_id": message.session_id},
                )
            )
        else:
            self.close(None)

    def _mark(self, key: str, value: object) -> None:
        root = self.run._root if self.run is not None else None
        if root is not None and isinstance(value, str | int | float) and not self.closed:
            root.attributes[key] = value

    def fail(self, error: BaseException) -> BaseException:
        """What the caller sees when the stream raised `error`: our stop if a hook stopped the
        session or the SDK's budget cap ended it, else `error` unchanged. Closes the run."""
        if (
            self.stop is None
            and isinstance(error, ResultError)
            and error.subtype == BUDGET_CAP_SUBTYPE
        ):
            self.remember(BudgetExceeded(BUDGET_CAP_TEXT))
        stop = self.stop
        self.close(stop if stop is not None else error)
        return stop if stop is not None else error

    def close(self, error: BaseException | None) -> None:
        """End the run once: pending turns that never came record nothing, open tool calls
        end with `error`, and the root closes."""
        with self._lock:
            if self.closed:
                return
            self._record_held()  # the last reply seen, before the run closes
            self.closed = True
            pending, tools = list(self._pending), list(self._tools.values())
            self._pending.clear()
            self._tools.clear()
        for handle in pending:
            handle.finish()
        for tool in tools:
            tool.finish(error)
        if self.run is not None:
            self.run.close(error)


# --- hooks ------------------------------------------------------------------------------------


class _Hooks:
    """Our hook callbacks. They act on whichever run is current, so one client connection
    serves a run per prompt. Each counts its own errors and answers {} rather than fail."""

    def __init__(
        self, current: Callable[[], _Session | None], summaries: Mapping[str, Summary]
    ) -> None:
        self._current = current
        self._summaries = summaries

    def _open(self) -> _Session | None:
        session = self._current()
        return session if session is not None and not session.closed else None

    def merged(self, options: ClaudeAgentOptions) -> dict[Any, list[HookMatcher]]:
        timeout = max(60, _approval_timeout_s() + 30)
        callbacks: dict[str, Any] = {
            "UserPromptSubmit": self.user_prompt_submit,
            "PreToolUse": self.pre_tool_use,
            "PostToolUse": self.post_tool_use,
            "PostToolUseFailure": self.post_tool_use_failure,
            "SubagentStart": self.subagent_start,
            "SubagentStop": self.subagent_stop,
        }
        hooks: dict[Any, list[HookMatcher]] = {
            event: list(matchers) for event, matchers in (options.hooks or {}).items()
        }
        for event in HOOK_EVENTS:
            hooks.setdefault(event, []).append(
                HookMatcher(matcher=None, hooks=[callbacks[event]], timeout=timeout)
            )
        return hooks

    async def user_prompt_submit(
        self, data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            session = self._open()
            if session is None:
                return {}
            stop = await session.next_turn()
            return _stop_output(stop) if stop is not None else {}
        except Exception:
            api._internal_error()
            return {}

    async def pre_tool_use(
        self, data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            session = self._open()
            key = str(tool_use_id or data.get("tool_use_id") or "")
            if session is not None:
                stop = await session.next_turn(key or None)
                if stop is not None:
                    return _tool_stop_output(stop)
            name = str(data.get("tool_name", ""))
            agent = data.get("agent_type") or (session.agent() if session else None)
            try:
                handle = await kit.abefore_tool(
                    session.run if session is not None else None,
                    name,
                    data.get("tool_input") or {},
                    summary=self._summaries.get(name),
                    agent=agent,
                )
            except HaltwatchStop as stop:
                return _tool_stop_output(session.remember(stop) if session is not None else stop)
            if handle.denied is not None:
                return _deny_output(handle.denied)
            if session is not None:
                session.add_tool(key, handle)
            else:
                handle.finish()  # no run to match its end to
        except Exception:
            api._internal_error()
        return {}

    def _finish_tool(self, data: Any, tool_use_id: str | None, error: BaseException | None) -> None:
        session = self._current()
        if session is not None:
            session.finish_tool(str(tool_use_id or data.get("tool_use_id") or ""), error)

    async def post_tool_use(
        self, data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            self._finish_tool(data, tool_use_id, None)
        except Exception:
            api._internal_error()
        return {}

    async def post_tool_use_failure(
        self, data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            self._finish_tool(data, tool_use_id, _tool_error(data.get("error")))
        except Exception:
            api._internal_error()
        return {}

    async def subagent_start(
        self, data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            session = self._open()
            agent_type = data.get("agent_type") or data.get("agent_name")
            if session is not None and agent_type:
                session.agent_started(str(data.get("agent_id") or agent_type), str(agent_type))
        except Exception:
            api._internal_error()
        return {}

    async def subagent_stop(
        self, data: Any, tool_use_id: str | None, context: Any
    ) -> dict[str, Any]:
        try:
            session = self._current()
            if session is not None:
                session.agent_stopped(str(data.get("agent_id") or data.get("agent_type") or ""))
        except Exception:
            api._internal_error()
        return {}


# --- query ------------------------------------------------------------------------------------


async def query(
    *,
    prompt: str | AsyncIterable[dict[str, Any]],
    options: ClaudeAgentOptions | None = None,
    transport: "Transport | None" = None,
    summaries: Mapping[str, Summary] | None = None,
) -> AsyncIterator[Message]:
    """`claude_agent_sdk.query`, as one Haltwatch run (see the module docstring)."""
    options = options if options is not None else ClaudeAgentOptions()
    if _missing():
        kit.refuse_if_fail_closed()
        async for message in sdk_query(prompt=prompt, options=options, transport=transport):
            yield message
        return
    session = _Session()
    await session.open(options.model)
    try:
        hooks = _Hooks(lambda: session, dict(summaries or {}))
        configured = dataclasses.replace(
            options, hooks=hooks.merged(options), max_budget_usd=session.cap(options.max_budget_usd)
        )
    except HaltwatchStop:
        raise
    except Exception:
        api._internal_error()
        configured = options
    stream = sdk_query(prompt=prompt, options=configured, transport=transport)
    try:
        async for message in stream:
            session.observe(message)
            yield message
    except GeneratorExit:
        session.close(None)  # the caller stopped reading
        raise
    except Exception as exc:
        failure = session.fail(exc)
        if failure is exc:
            raise
        raise failure from exc
    except BaseException as exc:
        session.close(exc)
        raise
    finally:
        await stream.aclose()  # type: ignore[attr-defined, unused-ignore]  # an async generator
    session.close(session.stop)  # no ResultMessage closed it: stopped if a hook stopped it
    if session.stop is not None:
        raise session.stop


# --- the client -------------------------------------------------------------------------------


# ClaudeSDKClient is Any when the SDK isn't installed (the framework-free mypy run).
class HaltwatchClient(ClaudeSDKClient):  # type: ignore[misc, unused-ignore]
    """`claude_agent_sdk.ClaudeSDKClient`, with one Haltwatch run per prompt: `query()` opens
    and checks the run, and `receive_response()` closes it at the ResultMessage (raising our
    stop, if a hook stopped the session)."""

    def __init__(
        self,
        options: ClaudeAgentOptions | None = None,
        transport: "Transport | None" = None,
        *,
        summaries: Mapping[str, Summary] | None = None,
    ) -> None:
        options = options if options is not None else ClaudeAgentOptions()
        super().__init__(options, transport)
        self._haltwatch_options = options  # the caller's; connect() adds our hooks to a copy
        self._haltwatch_session: _Session | None = None
        self._haltwatch_hooks = _Hooks(lambda: self._haltwatch_session, dict(summaries or {}))
        self._haltwatch_degraded = False
        self._haltwatch_connecting = False  # the SDK's connect() disconnects when it fails

    async def connect(self, prompt: str | AsyncIterable[dict[str, Any]] | None = None) -> None:
        self._haltwatch_degraded = bool(_missing())
        if self._haltwatch_degraded:
            kit.refuse_if_fail_closed()
        else:
            try:
                base = self._haltwatch_options
                self.options = dataclasses.replace(base, hooks=self._haltwatch_hooks.merged(base))
            except Exception:
                api._internal_error()
            if prompt is not None:
                await self._begin()
        self._haltwatch_connecting = True
        try:
            await super().connect(prompt)
        except BaseException as exc:
            session = self._haltwatch_session
            if session is not None:
                session.close(exc)  # the run opened for the prompt never started
            raise
        finally:
            self._haltwatch_connecting = False

    async def _begin(self) -> None:
        previous = self._haltwatch_session
        if previous is not None:
            previous.close(None)  # a new prompt before the last response was read
        session = _Session()
        self._haltwatch_session = session
        await session.open(self.options.model)

    async def query(
        self, prompt: str | AsyncIterable[dict[str, Any]], session_id: str = "default"
    ) -> None:
        if not self._haltwatch_degraded:
            await self._begin()
        try:
            await super().query(prompt, session_id)
        except Exception as exc:
            session = self._haltwatch_session
            if session is not None:
                session.close(exc)
            raise

    async def receive_messages(self) -> AsyncIterator[Message]:
        try:
            async for message in super().receive_messages():
                session = self._haltwatch_session
                if session is not None:
                    session.observe(message)
                yield message
        except GeneratorExit:
            raise
        except Exception as exc:
            session = self._haltwatch_session
            if session is None:
                raise
            failure = session.fail(exc)
            if failure is exc:
                raise
            raise failure from exc

    async def receive_response(self) -> AsyncIterator[Message]:
        session = self._haltwatch_session
        stream = super().receive_response()
        try:
            async for message in stream:
                yield message
        except GeneratorExit:
            if session is not None:
                session.close(None)
            raise
        finally:
            await stream.aclose()  # type: ignore[attr-defined, unused-ignore]  # an async generator
        if session is not None:
            session.close(session.stop)  # stopped if a hook stopped it and no result came
            if session.stop is not None:
                raise session.stop

    async def disconnect(self) -> None:
        session = self._haltwatch_session
        if session is not None and not self._haltwatch_connecting:
            self._haltwatch_session = None
            session.close(None)  # a failing connect() closes its run with the error instead
        await super().disconnect()
