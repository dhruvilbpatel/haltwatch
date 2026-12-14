"""Google ADK adapter.

    from haltwatch.adapters.google_adk import HaltwatchPlugin
    app = App(name="support", root_agent=root_agent, plugins=[HaltwatchPlugin()])
    runner = Runner(app=app, session_service=InMemorySessionService())

`Runner(..., plugins=[HaltwatchPlugin()])` works too (ADK deprecates that argument). The
plugin covers every agent the runner drives, sub-agents included. One `runner.run_async(...)`
(or `runner.run(...)`) is one run; inside an outer `haltwatch.run()` it joins that run instead.
Closing the run_async generator early ends the run; a generator left neither finished nor closed
(a caller that breaks out at the final response) is closed with RunEvicted once it has been idle
an hour, or when too many runs are open. The next run_async is a run of its own either way: the
run is the current span only while one of its tools executes.

A stop raised in a callback comes out of the runner as `RuntimeError("Error in plugin
'haltwatch' during …")` with the stop as its `__cause__`: `haltwatch.stopped_by(error)` finds it.
Plain `@haltwatch.tool` and `haltwatch.model_call()` code inside ADK tools nests under the run.
Built-in tools that run on Google's side, such as Google Search grounding, are not checked.
"""

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from contextvars import Token
from dataclasses import dataclass
from typing import Any

try:
    from google.adk.agents.callback_context import CallbackContext
    from google.adk.agents.invocation_context import InvocationContext
    from google.adk.models.llm_request import LlmRequest
    from google.adk.models.llm_response import LlmResponse
    from google.adk.plugins.base_plugin import BasePlugin
    from google.adk.tools.base_tool import BaseTool
    from google.adk.tools.tool_context import ToolContext
    from google.genai import types
except ImportError as exc:  # pragma: no cover - exercised with the framework missing
    raise ImportError(
        'The Google ADK adapter needs Google ADK: pip install "haltwatch[google-adk]"'
    ) from exc

from haltwatch import api, context
from haltwatch.adapters import _kit as kit
from haltwatch.adapters._kit import RunEvicted
from haltwatch.errors import HaltwatchStop
from haltwatch.preview import Summary

FRAMEWORK = "google-adk"
LABEL = "Google ADK"
HOOKS = (
    "before_run_callback",
    "after_run_callback",
    "on_run_error_callback",
    "before_model_callback",
    "after_model_callback",
    "on_model_error_callback",
    "before_tool_callback",
    "after_tool_callback",
    "on_tool_error_callback",
)
MAX_OPEN_RUNS = 1000  # runs whose end never came (the caller abandoned run_async)
IDLE_LIMIT_S = 3600.0  # an open run with no activity this long is closed

_now: Callable[[], float] = time.monotonic  # tests patch it


@dataclass
class _Run:
    handle: kit.RunHandle
    seen: float


@dataclass
class _Ended:
    """A run taken out of the maps, with the calls it left open."""

    run: _Run | None
    models: list[kit.ModelHandle]
    tools: list[kit.ToolHandle]

    def close(self, error: BaseException | None) -> None:
        for model in self.models:
            model.finish(error=error)
        for tool in self.tools:
            tool.finish(error)
        if self.run is not None:
            self.run.handle.close(error)


def _total(usage: types.GenerateContentResponseUsageMetadata | None, *fields: str) -> int | None:
    """The sum of the usage fields that are set; None when none of them is."""
    counts = [getattr(usage, name, None) for name in fields] if usage is not None else []
    known = [count for count in counts if isinstance(count, int)]
    return sum(known) if known else None


def _tool_key(tool: BaseTool, tool_context: ToolContext) -> str:
    call_id = tool_context.function_call_id
    if call_id:
        return str(call_id)
    return f"{tool_context.invocation_id}/{tool.name}"  # no call id: one call per tool name


# BasePlugin is Any when ADK isn't installed (the framework-free mypy run).
class HaltwatchPlugin(BasePlugin):  # type: ignore[misc, unused-ignore]
    """Gates every model and tool call of the agents a Runner drives."""

    def __init__(self, *, summaries: Mapping[str, Summary] | None = None) -> None:
        super().__init__(name="haltwatch")
        self._summaries: dict[str, Summary] = dict(summaries or {})
        self._lock = threading.Lock()
        # invocation_id -> run, least recently active first
        self._runs: OrderedDict[str, _Run] = OrderedDict()
        self._models: dict[tuple[str, str], kit.ModelHandle] = {}  # (invocation_id, agent)
        self._tools: dict[str, tuple[str, kit.ToolHandle]] = {}  # call id -> (invocation, handle)
        # call id -> the token that made the run current while that tool executes
        self._tokens: dict[str, Token[context.SpanContext | None]] = {}
        version = kit.installed_version("google-adk")
        kit.register_framework(FRAMEWORK, version)
        missing = kit.missing_hooks(BasePlugin, HOOKS)
        if missing:
            kit.report_degraded(LABEL, version, missing)
        self._degraded = bool(missing)

    def _seen(self, invocation_id: str) -> _Run | None:
        """The open run of an invocation, now marked active. Call with the lock held."""
        run = self._runs.get(invocation_id)
        if run is not None:
            run.seen = _now()
            self._runs.move_to_end(invocation_id)
        return run

    def _run(self, invocation_id: str) -> kit.RunHandle | None:
        with self._lock:
            run = self._seen(invocation_id)
        return run.handle if run is not None else None

    def _detach(self, invocation_id: str) -> _Ended:
        """Take a run and its open calls out of the maps. Call with the lock held."""
        run = self._runs.pop(invocation_id, None)
        model_keys = [k for k in self._models if k[0] == invocation_id]
        tool_keys = [k for k, (inv, _) in self._tools.items() if inv == invocation_id]
        for key in tool_keys:
            # A tool still executing keeps its run current in its own task until it ends.
            self._tokens.pop(key, None)
        return _Ended(
            run,
            [self._models.pop(k) for k in model_keys],
            [self._tools.pop(k)[1] for k in tool_keys],
        )

    def _admit(self, invocation_id: str, run: _Run) -> list[_Ended]:
        """Add a run, removing runs idle longer than IDLE_LIMIT_S, then the least recently
        active while too many are open. Call with the lock held; close the returned runs
        outside it, with RunEvicted."""
        now = _now()
        evicted: list[_Ended] = []
        while self._runs:
            oldest, open_run = next(iter(self._runs.items()))
            if now - open_run.seen <= IDLE_LIMIT_S and len(self._runs) < MAX_OPEN_RUNS:
                break
            evicted.append(self._detach(oldest))
        self._runs[invocation_id] = run
        return evicted

    def _close(self, invocation_id: str, error: BaseException | None) -> None:
        """End a run once: finish calls left open, end the Haltwatch run."""
        with self._lock:
            ended = self._detach(invocation_id)
        ended.close(error)

    # --- runs -----------------------------------------------------------------------------

    async def before_run_callback(
        self, *, invocation_context: InvocationContext
    ) -> types.Content | None:
        if self._degraded:
            kit.refuse_if_fail_closed()
            return None
        try:
            # The run is never pushed as the current span here: these callbacks run in the
            # caller's context, and a caller that stops reading early never reaches the end
            # callbacks there. Tools make it current while they execute (before_tool_callback).
            handle = kit.open_run(FRAMEWORK, name=f"invoke_agent {invocation_context.app_name}")
            with self._lock:
                evicted = self._admit(invocation_context.invocation_id, _Run(handle, _now()))
        except Exception:
            api._internal_error()
            return None
        for ended in evicted:
            try:
                ended.close(RunEvicted())
            except Exception:
                api._internal_error()
        return None

    async def after_run_callback(self, *, invocation_context: InvocationContext) -> None:
        if self._degraded:
            return None
        try:
            self._close(invocation_context.invocation_id, None)
        except Exception:
            api._internal_error()
        return None

    async def on_run_error_callback(
        self, *, invocation_context: InvocationContext, error: Exception
    ) -> None:
        if self._degraded:
            return None
        try:
            self._close(invocation_context.invocation_id, error)
        except Exception:
            api._internal_error()
        return None

    # --- model calls ----------------------------------------------------------------------

    async def before_model_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest
    ) -> LlmResponse | None:
        if self._degraded:
            return None
        try:
            invocation_id = callback_context.invocation_id
            agent = callback_context.agent_name
            provider, model = kit.provider_for(str(llm_request.model or "unknown"))
            handle = await kit.abefore_model(
                self._run(invocation_id), provider=provider, model=model, agent=agent
            )
            with self._lock:
                previous = self._models.pop((invocation_id, agent), None)
                self._models[(invocation_id, agent)] = handle
            if previous is not None:  # a call that never reported back
                previous.finish()
        except HaltwatchStop:
            raise
        except Exception:
            api._internal_error()
        return None

    def _take_model(self, callback_context: CallbackContext) -> kit.ModelHandle | None:
        key = (callback_context.invocation_id, callback_context.agent_name)
        with self._lock:
            self._seen(callback_context.invocation_id)
            return self._models.pop(key, None)

    async def after_model_callback(
        self, *, callback_context: CallbackContext, llm_response: LlmResponse
    ) -> LlmResponse | None:
        if self._degraded:
            return None
        try:
            if llm_response.partial:  # a streamed chunk: the full response comes later
                return None
            handle = self._take_model(callback_context)
            if handle is None:
                return None
            usage = llm_response.usage_metadata
            handle.finish(
                # Tool-use prompt tokens are input; thinking tokens are billed as output.
                input_tokens=_total(usage, "prompt_token_count", "tool_use_prompt_token_count"),
                output_tokens=_total(usage, "candidates_token_count", "thoughts_token_count"),
                cached_input_tokens=usage.cached_content_token_count if usage else None,
                response_model=llm_response.model_version,
            )
        except Exception:
            api._internal_error()
        return None

    async def on_model_error_callback(
        self, *, callback_context: CallbackContext, llm_request: LlmRequest, error: Exception
    ) -> LlmResponse | None:
        if self._degraded:
            return None
        try:
            handle = self._take_model(callback_context)
            if handle is not None:
                handle.finish(error=error)
        except Exception:
            api._internal_error()
        return None

    # --- tool calls -----------------------------------------------------------------------

    async def before_tool_callback(
        self, *, tool: BaseTool, tool_args: dict[str, Any], tool_context: ToolContext
    ) -> dict[str, Any] | None:
        if self._degraded:
            return None
        try:
            invocation_id = tool_context.invocation_id
            handle = await kit.abefore_tool(
                self._run(invocation_id),
                tool.name,
                tool_args,
                summary=self._summaries.get(tool.name),
                agent=tool_context.agent_name,
            )
            if handle.denied is not None:
                return {"error": handle.denied}  # ADK gives the dict to the model as the result
            key = _tool_key(tool, tool_context)
            with self._lock:
                self._tools[key] = (invocation_id, handle)
            run = self._run(invocation_id)
            if run is not None and run.trace_id is not None and run.parent_span_id is not None:
                # So @haltwatch.tool code (and nested runners) inside the tool nest under the
                # run. ADK awaits this callback, the tool and its after or error callback in
                # one task, so the token is reset in the context that set it.
                token = context.push(context.SpanContext(run.trace_id, run.parent_span_id))
                with self._lock:
                    self._tokens[key] = token
        except HaltwatchStop:
            raise
        except Exception:
            api._internal_error()
        return None

    def _finish_tool(
        self, tool: BaseTool, tool_context: ToolContext, error: BaseException | None
    ) -> None:
        key = _tool_key(tool, tool_context)
        with self._lock:
            self._seen(tool_context.invocation_id)
            entry = self._tools.pop(key, None)
            token = self._tokens.pop(key, None)
        if token is not None:
            context.pop(token)
        if entry is not None:
            entry[1].finish(error)

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        if self._degraded:
            return None
        try:
            self._finish_tool(tool, tool_context, None)
        except Exception:
            api._internal_error()
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        if self._degraded:
            return None
        try:
            self._finish_tool(tool, tool_context, error)
        except Exception:
            api._internal_error()
        return None
