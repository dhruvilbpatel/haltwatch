"""OpenAI Agents SDK adapter.

    from haltwatch.adapters.openai_agents import HaltwatchHooks
    result = await Runner.run(agent, "...", hooks=HaltwatchHooks())

Runs follow OpenAI traces: one OpenAI trace is one Haltwatch run, the analogue of joining an
outer haltwatch.run(). Concurrent Runner.run calls under one shared `with trace(...)` are
therefore one Haltwatch run (their model and tool calls each keep their own spans). With
tracing turned off, use one HaltwatchHooks() per Runner.run; a failed run is closed when its
hooks object is released, at the next Haltwatch hook or trace end.
Hosted tools (web search, file search, code interpreter) run on OpenAI's servers and are not
gated. A stop raised while a tool is checked comes out of Runner.run as UserError:
haltwatch.stopped_by(error) finds it.
"""

import asyncio
import atexit
import json
import logging
import threading
import weakref
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

try:
    from agents import (
        Agent,
        FunctionTool,
        ModelResponse,
        RunContextWrapper,
        RunHooks,
        Tool,
        add_trace_processor,
    )
    from agents.models.default_models import get_default_model
    from agents.tool_guardrails import (
        ToolGuardrailFunctionOutput,
        ToolInputGuardrail,
        ToolInputGuardrailData,
    )
    from agents.tracing import (
        AgentSpanData,
        Span,
        Trace,
        TracingProcessor,
        get_current_trace,
        get_trace_provider,
    )
    from agents.tracing.traces import NoOpTrace
except ImportError as exc:  # pragma: no cover - exercised with the framework missing
    raise ImportError(
        "The OpenAI Agents adapter needs the OpenAI Agents SDK: "
        'pip install "haltwatch[openai-agents]"'
    ) from exc

from haltwatch import api
from haltwatch.adapters import _kit as kit
from haltwatch.errors import HaltwatchStop
from haltwatch.preview import Summary

log = logging.getLogger("haltwatch")

FRAMEWORK = "openai-agents"
LABEL = "OpenAI Agents SDK"
HOOKS = ("on_agent_start", "on_agent_end", "on_llm_start", "on_llm_end", "on_tool_end")


class AgentRunError(Exception):
    """Recorded as the run's error type when an OpenAI run fails without a Haltwatch stop."""


@dataclass
class _Run:
    handle: kit.RunHandle
    summaries: dict[str, Summary]
    keep: list[object]  # the Usage objects, so their ids (one per Runner.run) aren't reused
    owner: object | None = None  # the hooks' token when tracing is off: closes a failed run
    failed: bool = False
    agent_ended: bool = False
    closed: bool = False
    models: dict[int, kit.ModelHandle] = field(default_factory=dict)  # id(RunContextWrapper)
    tools: dict[int, kit.ToolHandle] = field(default_factory=dict)  # id(ToolContext)


_lock = threading.Lock()
_traced: dict[str, _Run] = {}  # OpenAI trace ID -> run
# id(context.usage) -> run. Every hook and the guardrail of one Runner.run share one Usage
# object (the context objects themselves differ), and concurrent runs have distinct ones.
_scopes: dict[int, _Run] = {}


def _trace_id() -> str | None:
    trace = get_current_trace()
    if trace is None or isinstance(trace, NoOpTrace):
        return None
    return str(trace.trace_id)


def _current(context: object) -> _Run | None:
    usage = getattr(context, "usage", None)
    trace_id = _trace_id()
    with _lock:
        run = _scopes.get(id(usage)) if usage is not None else None
        if run is None and trace_id is not None:
            run = _traced.get(trace_id)
        return None if run is None or run.closed else run


def _end(run: _Run | None, error: BaseException | None) -> None:
    """Close a run once: drop it from the maps, close dangling calls, end the Haltwatch run."""
    if run is None:
        return
    with _lock:
        if run.closed:
            return
        run.closed = True
        for trace_id, value in list(_traced.items()):
            if value is run:
                del _traced[trace_id]
        for scope, value in list(_scopes.items()):
            if value is run:
                del _scopes[scope]
        models, tools = list(run.models.values()), list(run.tools.values())
        run.models.clear()
        run.tools.clear()
    for model in models:
        model.finish(error=error or AgentRunError("the run ended during a model call"))
    for tool in tools:
        tool.finish(error)
    run.handle.close(error)


_released: deque[object] = deque()  # tokens of released hooks; appended by the finalizer


def _release(token: object) -> None:
    """The finalizer of a HaltwatchHooks. It runs wherever the garbage collector happens to run,
    possibly while this thread holds _lock, so it takes no lock: it only queues the token."""
    _released.append(token)


def _drain() -> None:
    """Close the untraced runs of released hooks that a failure left open. Called at the start of
    every hook and guardrail call and at trace end, never while holding _lock."""
    if not _released:
        return
    try:
        tokens = []
        while _released:
            tokens.append(_released.popleft())
        with _lock:
            runs = {
                id(r): r
                for r in _scopes.values()
                if not r.closed and any(r.owner is token for token in tokens)
            }
        for run in runs.values():
            _end(run, AgentRunError("the OpenAI agent run failed"))
    except Exception:
        api._internal_error()


class _Processor(TracingProcessor):  # type: ignore[misc, unused-ignore]
    """Closes runs at the end of their OpenAI trace, which fires even when Runner.run fails.
    Never sets a context variable: on_trace_start runs in the caller's context."""

    def on_trace_start(self, trace: Trace) -> None:
        return None

    def on_trace_end(self, trace: Trace) -> None:
        _drain()
        try:
            with _lock:
                run = _traced.get(trace.trace_id)
            if run is not None:
                error: BaseException | None = None
                if run.failed:
                    error = AgentRunError("the OpenAI agent run failed")
                elif not run.agent_ended:
                    error = asyncio.CancelledError()  # cancelled: no agent end, no span error
                _end(run, error)
        except Exception:
            api._internal_error()

    def on_span_start(self, span: Span[Any]) -> None:
        return None

    def on_span_end(self, span: Span[Any]) -> None:
        try:
            if span.error and isinstance(span.span_data, AgentSpanData):
                with _lock:
                    run = _traced.get(span.trace_id)
                    if run is not None:
                        run.failed = True
        except Exception:
            api._internal_error()

    def shutdown(self) -> None:
        return None

    def force_flush(self) -> None:
        return None


_processor_lock = threading.Lock()
_processor: _Processor | None = None


def _install_processor() -> None:
    global _processor
    with _processor_lock:
        if _processor is None:
            _processor = _Processor()
            add_trace_processor(_processor)


def _ensure_processor() -> None:
    """Put our trace processor back if the provider's list was replaced without it."""
    try:
        with _processor_lock:
            ours = _processor
        if ours is None:
            _install_processor()
            return
        multi = get_trace_provider()._multi_processor  # type: ignore[attr-defined, unused-ignore]
        if not any(p is ours for p in multi._processors):
            add_trace_processor(ours)
            log.debug("Haltwatch re-added its trace processor")
    except Exception:
        api._internal_error()


def _arguments(raw: object) -> object:
    if not isinstance(raw, str):
        return raw if isinstance(raw, Mapping) else {"input": raw}
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):  # RecursionError: JSON nested too deeply
        return {"input": raw}
    return parsed if isinstance(parsed, dict) else {"input": parsed}


async def _guard(data: ToolInputGuardrailData) -> ToolGuardrailFunctionOutput:
    _drain()
    run = _current(data.context)
    name = data.context.tool_name
    try:
        tool = await kit.abefore_tool(
            run.handle if run else None,
            name,
            _arguments(data.context.tool_arguments),
            summary=run.summaries.get(name) if run else None,
            agent=data.agent.name,
        )
    except HaltwatchStop as exc:
        _end(run, exc)
        raise
    if tool.denied is not None:
        return ToolGuardrailFunctionOutput.reject_content(tool.denied)
    if run is not None:
        run.tools[id(data.context)] = tool
    else:
        tool.finish()
    return ToolGuardrailFunctionOutput.allow()


GUARDRAIL: ToolInputGuardrail[Any] = ToolInputGuardrail(guardrail_function=_guard, name="haltwatch")


def _guard_tools(agent: Agent[Any]) -> None:
    """Add our guardrail to each function tool once (agents reached by handoff too). The list
    is replaced, never changed in place."""
    for tool in agent.tools:
        if isinstance(tool, FunctionTool):
            guards = list(tool.tool_input_guardrails or [])
            if not any(g is GUARDRAIL for g in guards):
                tool.tool_input_guardrails = [*guards, GUARDRAIL]


def _model_name(agent: Agent[Any]) -> str:
    model = agent.model
    if isinstance(model, str) and model:
        return model
    name = getattr(model, "model", None)
    if isinstance(name, str) and name:
        return name
    return str(get_default_model())


class HaltwatchHooks(RunHooks[Any]):  # type: ignore[misc, unused-ignore]
    """Gates model calls in on_llm_start and function tools through a guardrail."""

    def __init__(self, *, summaries: Mapping[str, Summary] | None = None) -> None:
        self._summaries: dict[str, Summary] = dict(summaries or {})
        _drain()
        self._token = object()
        weakref.finalize(self, _release, self._token)  # holds the token, never the hooks
        version = kit.installed_version("openai-agents")
        kit.register_framework(FRAMEWORK, version)
        missing = kit.missing_hooks(RunHooks, HOOKS)
        if "tool_input_guardrails" not in getattr(FunctionTool, "__dataclass_fields__", {}):
            missing.append("FunctionTool.tool_input_guardrails")
        if missing:
            kit.report_degraded(LABEL, version, missing)
        self._degraded = bool(missing)
        if not self._degraded:
            _install_processor()
            _ensure_processor()

    async def on_agent_start(self, context: Any, agent: Agent[Any]) -> None:
        _drain()
        if self._degraded:
            kit.refuse_if_fail_closed()
            return
        _ensure_processor()
        try:
            trace_id = _trace_id()
            usage = context.usage
            with _lock:
                run = _scopes.get(id(usage))
                if run is None and trace_id is not None:
                    run = _traced.get(trace_id)
            if run is None or run.closed:
                run = _Run(
                    kit.open_run(FRAMEWORK),
                    dict(self._summaries),
                    [usage],
                    owner=None if trace_id is not None else self._token,
                )
                with _lock:
                    if trace_id is not None:
                        _traced[trace_id] = run
            with _lock:
                if id(usage) not in _scopes:
                    run.keep.append(usage)
                    _scopes[id(usage)] = run  # also each Runner.run sharing a trace's run
            _guard_tools(agent)
        except Exception:
            api._internal_error()

    async def on_agent_end(self, context: Any, agent: Agent[Any], output: Any) -> None:
        _drain()
        if self._degraded:
            return
        run = _current(context)
        if run is not None:
            run.agent_ended = True
        if _trace_id() is None:  # traced runs close at the end of their trace
            _end(run, None)

    async def on_llm_start(
        self,
        context: RunContextWrapper[Any],
        agent: Agent[Any],
        system_prompt: str | None,
        input_items: list[Any],
    ) -> None:
        _drain()
        if self._degraded:
            return
        run = _current(context)
        try:
            call = await kit.abefore_model(
                run.handle if run else None,
                provider="openai",
                model=_model_name(agent),
                agent=agent.name,
            )
        except HaltwatchStop as exc:
            _end(run, exc)
            raise
        if run is not None:
            run.models[id(context)] = call
        else:
            call.finish()

    async def on_llm_end(
        self, context: RunContextWrapper[Any], agent: Agent[Any], response: ModelResponse
    ) -> None:
        _drain()
        run = _current(context)
        call = run.models.pop(id(context), None) if run else None
        if run is None or call is None:
            return
        try:
            usage = response.usage
            details = getattr(usage, "input_tokens_details", None)
            call.finish(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=getattr(details, "cached_tokens", None) or None,
            )
        except Exception:
            api._internal_error()
            call.finish()

    async def on_tool_end(
        self, context: RunContextWrapper[Any], agent: Agent[Any], tool: Tool, result: object
    ) -> None:
        _drain()
        run = _current(context)
        if run is None:
            return
        handle = run.tools.pop(id(context), None)
        if handle is not None:
            handle.finish()


atexit.register(_drain)  # a failed run released just before exit is still closed
