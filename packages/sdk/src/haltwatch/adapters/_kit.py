"""The adapter kit: the one layer between framework adapters and the SDK gate.

Adapters translate framework events into these calls, and the answers back into what their
framework understands. Policy lives in the gate; nothing here decides anything. Handles carry
their trace and parent explicitly, so "start" and "end" may arrive in different callbacks,
threads or tasks. Internal: names may change between SDK versions.
"""

import contextlib
import importlib.metadata
import logging
import threading
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from haltwatch import api, context
from haltwatch._version import __version__
from haltwatch.errors import HaltwatchStop, HaltwatchUnavailable, ToolDenied, stopped_by
from haltwatch.exporter import set_framework
from haltwatch.fingerprint import fingerprint
from haltwatch.gate import ToolVerdict
from haltwatch.otlp import AttributeValue
from haltwatch.preview import UNAVAILABLE, Summary, summary_preview

log = logging.getLogger("haltwatch")

DEGRADED = (
    "This framework version isn't supported by this Haltwatch SDK, and the agent is set to "
    "fail closed"
)


@dataclass
class _Span:
    name: str
    attributes: dict[str, AttributeValue]
    trace_id: str
    parent_id: str | None
    span_id: str = field(default_factory=context.new_span_id)
    start_ns: int = field(default_factory=time.time_ns)
    done: bool = False

    def finish(self, exc: BaseException | None) -> None:
        if self.done:
            return
        self.done = True
        sink = api._sink
        if sink is not None:
            sink.add_span(
                api._span_record(
                    self.name,
                    self.attributes,
                    self.trace_id,
                    self.span_id,
                    self.parent_id,
                    self.start_ns,
                    exc,
                )
            )


def _finish(span: _Span | None, exc: BaseException | None = None) -> None:
    """Finish a span; a sink failure is counted and logged, never raised."""
    if span is None:
        return
    try:
        span.finish(exc)
    except Exception:
        api._internal_error()


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _label(attributes: dict[str, AttributeValue], agent: str | None) -> None:
    """A framework sub-agent's name, when it isn't the Haltwatch agent's own (decision 3)."""
    if agent and agent != api._agent_name:
        attributes["gen_ai.agent.name"] = agent[:200]


class RunEvicted(Exception):
    """Closes a run that was left open: its root span records this error type."""

    def __init__(self) -> None:
        super().__init__(
            "Haltwatch closed this run: no activity for an hour, or too many open runs"
        )


# --- runs -------------------------------------------------------------------------------


@dataclass
class RunHandle:
    trace_id: str | None
    parent_span_id: str | None  # the span that model and tool calls hang under
    joined: bool = False
    _root: _Span | None = None
    _closed: bool = False
    _close_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @contextlib.contextmanager
    def activate(self) -> Iterator[None]:
        """Make the run the current span, so plain haltwatch.model_call() or @haltwatch.tool
        code (and nested framework agents) inside it nest under this run."""
        token = None
        try:
            if self.trace_id is not None and self.parent_span_id is not None:
                token = context.push(context.SpanContext(self.trace_id, self.parent_span_id))
        except Exception:
            api._internal_error()
        try:
            yield
        finally:
            if token is not None:
                try:
                    context.pop(token)
                except Exception:
                    api._internal_error()

    def close(self, error: BaseException | None = None) -> None:
        """End the run: its root span (stopped when `error` hides a HaltwatchStop) and its
        lease. A joined run ends nothing. Closing twice is a no-op."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        root = self._root
        if root is None:
            return
        # Separate steps, so a failure recording the span never keeps the run's lease.
        try:
            stop = stopped_by(error)
            if stop is not None:
                root.attributes["haltwatch.run.outcome"] = "stopped"
                root.attributes["haltwatch.run.stop_reason"] = str(stop)[: api.MAX_STOP_REASON]
        except Exception:
            api._internal_error()
        _finish(root, error)
        gate = api._gate
        if gate is not None:
            try:
                gate.end_run(root.trace_id)
            except Exception:
                api._internal_error()


def refuse_if_fail_closed() -> None:
    controller = api._controller
    if controller is None or controller.disabled:
        return
    if controller.state.failure_mode == "fail_closed":
        raise HaltwatchUnavailable(DEGRADED)


def open_run(
    framework: str,
    *,
    trigger: str | None = None,
    name: str | None = None,
    degraded: bool = False,
) -> RunHandle:
    """Start a run, or join the current Haltwatch span. Never blocks: a paused or killed agent
    is held or stopped at its first model or tool call."""
    if degraded:
        refuse_if_fail_closed()
    try:
        sink = api._sink
        if sink is None:
            return RunHandle(None, None)
        current = context.current()
        if current is not None:
            return RunHandle(current.trace_id, current.span_id, joined=True)
        run_trigger = (trigger or framework)[: api.MAX_TRIGGER_LENGTH]
        agent = api._agent_name
        root = _Span(
            name or f"invoke_agent {agent}",
            {
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": agent,
                "haltwatch.run.trigger": run_trigger,
            },
            context.new_trace_id(),
            None,
        )
        sink.start_run(root.trace_id, run_trigger, datetime.fromtimestamp(root.start_ns / 1e9, UTC))
        return RunHandle(root.trace_id, root.span_id, _root=root)
    except Exception:
        api._internal_error()
        return RunHandle(None, None)


def _place(run: RunHandle | None) -> tuple[str, str | None, bool]:
    """The trace and parent for a call, and whether the call is a run of its own."""
    if run is not None and run.trace_id is not None:
        return run.trace_id, run.parent_span_id, False
    current = context.current()
    if current is not None:
        return current.trace_id, current.span_id, False
    return context.new_trace_id(), None, True


# --- model calls ------------------------------------------------------------------------


@dataclass
class ModelHandle:
    _span: _Span | None = None
    _model: str = ""
    _own_run: bool = False
    # A pending handle (from check_run) has no recorded span yet: record_model gives it the
    # response, and finish() without one records nothing.
    pending: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _take_pending(self) -> bool:
        """Claim a pending handle once, so a response and an empty finish never both win."""
        with self._lock:
            if not self.pending:
                return False
            self.pending = False
            return True

    def finish(
        self,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        response_model: str | None = None,
        error: BaseException | None = None,
    ) -> None:
        if self._take_pending():
            self._abandon()
            return
        span = self._span
        if span is None or span.done:
            return
        tokens_in, tokens_out = _count(input_tokens), _count(output_tokens)
        cached, written = _count(cached_input_tokens), _count(cache_write_tokens)
        try:
            for key, value in (
                ("gen_ai.usage.input_tokens", tokens_in),
                ("gen_ai.usage.output_tokens", tokens_out),
                ("gen_ai.usage.cache_read.input_tokens", cached),
                ("gen_ai.usage.cache_creation.input_tokens", written),
            ):
                if value is not None:
                    span.attributes[key] = value
            if response_model:
                span.attributes["gen_ai.response.model"] = response_model
        except Exception:
            api._internal_error()
        # Separate steps, so a failure recording the span never skips the lease release.
        _finish(span, error)
        gate = api._gate
        if gate is None:
            return
        try:
            gate.after_model(
                span.trace_id,
                response_model or self._model,
                tokens_in,
                tokens_out,
                cached,
                requested=self._model,
                cache_write=written,
            )
        except Exception:
            api._internal_error()
        self._end_own_run()

    def _abandon(self) -> None:
        """A pending turn that never happened: no span, no spend; a run of its own ends."""
        span = self._span
        if span is not None:
            span.done = True
        self._end_own_run()

    def _end_own_run(self) -> None:
        span, gate = self._span, api._gate
        if not self._own_run or span is None or gate is None:
            return
        try:
            gate.end_run(span.trace_id)
        except Exception:
            api._internal_error()


def _model_handle(
    run: RunHandle | None, provider: str, model: str, agent: str | None
) -> ModelHandle:
    if api._sink is None:
        return ModelHandle()
    try:
        trace_id, parent_id, own_run = _place(run)
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
        }
        _label(attributes, agent)
        return ModelHandle(_Span(f"chat {model}", attributes, trace_id, parent_id), model, own_run)
    except Exception:
        api._internal_error()
        return ModelHandle()


def _stamp(handle: ModelHandle, lease_id: str | None) -> ModelHandle:
    if lease_id and handle._span is not None:
        handle._span.attributes["haltwatch.lease.id"] = lease_id
    return handle


def before_model(
    run: RunHandle | None, *, provider: str, model: str, agent: str | None = None
) -> ModelHandle:
    """The gate before a model call: kill raises, pause holds, fail-closed refuses, then a
    lease. Raises HaltwatchStop subclasses only; the refused call's span is recorded."""
    handle = _model_handle(run, provider, model, agent)
    span = handle._span
    if span is None:
        return handle
    try:
        lease_id = api._gate_check("model", span.trace_id, model)
    except HaltwatchStop as exc:
        handle.finish(error=exc)
        raise
    return _stamp(handle, lease_id)


async def abefore_model(
    run: RunHandle | None, *, provider: str, model: str, agent: str | None = None
) -> ModelHandle:
    handle = _model_handle(run, provider, model, agent)
    span = handle._span
    if span is None:
        return handle
    try:
        lease_id = await api._gate_acheck("model", span.trace_id, model)
    except HaltwatchStop as exc:
        handle.finish(error=exc)
        raise
    return _stamp(handle, lease_id)


# --- model calls reported afterwards ------------------------------------------


def _pending(handle: ModelHandle, lease_id: str | None) -> ModelHandle:
    """Stamp the lease and mark the handle pending; its span starts now, when the check
    returned, and is recorded only when record_model gives it a response."""
    span = handle._span
    if span is not None:
        _stamp(handle, lease_id)
        span.start_ns = time.time_ns()
        handle.pending = True
    return handle


def check_run(run: RunHandle | None, *, provider: str, model: str) -> ModelHandle:
    """The gate as if a model call were about to start, for frameworks that only report a
    model call after it happened: kill raises, pause holds, fail-closed refuses, and a refused
    lease raises BudgetExceeded. Returns a pending handle for the next model turn."""
    handle = _model_handle(run, provider, model, None)
    span = handle._span
    if span is None:
        return handle
    try:
        lease_id = api._gate_check("model", span.trace_id, model)
    except HaltwatchStop:
        handle._abandon()  # no model call happened: no span
        raise
    return _pending(handle, lease_id)


async def acheck_run(run: RunHandle | None, *, provider: str, model: str) -> ModelHandle:
    handle = _model_handle(run, provider, model, None)
    span = handle._span
    if span is None:
        return handle
    try:
        lease_id = await api._gate_acheck("model", span.trace_id, model)
    except HaltwatchStop:
        handle._abandon()  # no model call happened: no span
        raise
    return _pending(handle, lease_id)


def record_model(
    handle: ModelHandle | None,
    run: RunHandle | None,
    *,
    provider: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_input_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    agent: str | None = None,
) -> None:
    """Record a model call that already happened and charge it to the run's lease. A pending
    handle from check_run is filled and finished; without one (None, or a handle already used)
    a fresh span is recorded in `run`. Never raises."""
    try:
        target: ModelHandle | None = None
        if handle is not None and handle._take_pending():
            target = handle
            span = handle._span
            if span is not None:
                span.name = f"chat {model}"
                span.attributes["gen_ai.provider.name"] = provider
                span.attributes["gen_ai.request.model"] = model
                _label(span.attributes, agent)
        if target is None:
            target = _model_handle(run, provider, model, agent)
        target.finish(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_tokens=cache_write_tokens,
            response_model=model,
        )
    except Exception:
        api._internal_error()


def remaining_budget_usd(run: RunHandle | None) -> Decimal | None:
    """The run's budget left in USD (None when Haltwatch is off, there's no run, or the run
    has no budget or no lease yet)."""
    gate = api._gate
    if run is None or run.trace_id is None or gate is None:
        return None
    try:
        return gate.remaining_usd(run.trace_id)
    except Exception:
        api._internal_error()
        return None


# --- tool calls ---------------------------------------------------------------------------


@dataclass
class ToolHandle:
    _span: _Span | None = None
    denied: str | None = None  # set when the gate refused with ToolDenied: give it to the model

    def finish(self, error: BaseException | None = None) -> None:
        _finish(self._span, error)


@dataclass
class _ToolCall:
    span: _Span | None  # None after an internal failure: the gate still runs, nothing is recorded
    arguments: dict[str, Any] | None
    input_fp: str | None

    @property
    def trace_id(self) -> str | None:
        return self.span.trace_id if self.span is not None else None

    def preview(self, summary: Summary, tool_name: str) -> dict[str, Any]:
        if self.arguments is None:
            return dict(UNAVAILABLE)
        try:
            return summary_preview(_counted(summary), self.arguments, tool_name)
        except Exception:
            api._internal_error()
            return dict(UNAVAILABLE)


def _counted(summary: Summary) -> Summary:
    """A summary that raises is counted as an internal error, then falls back to the default
    preview (summary_preview swallows the exception)."""
    if summary is None or summary is False:
        return summary
    function = summary

    def counted(**arguments: Any) -> Any:
        try:
            return function(**arguments)
        except Exception:
            api._internal_error()
            raise

    return counted


def _arguments(arguments: object) -> dict[str, Any]:
    if isinstance(arguments, Mapping):
        return {str(key): value for key, value in arguments.items()}
    return {"input": arguments}


def _tool_call(
    run: RunHandle | None, tool_name: str, arguments: object, agent: str | None
) -> _ToolCall:
    """Never raises and never skips the gate: on an internal failure the call has no span
    (nothing is recorded) but the rules still apply."""
    try:
        args = _arguments(arguments)
        trace_id, parent_id, _ = _place(run)
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool_name,
        }
        input_fp: str | None = None
        try:
            input_fp = fingerprint(args)
            attributes["haltwatch.tool.input_fp"] = input_fp
        except Exception:
            api._internal_error()
        _label(attributes, agent)
        span = _Span(f"execute_tool {tool_name}", attributes, trace_id, parent_id)
        return _ToolCall(span, args, input_fp)
    except Exception:
        api._internal_error()
        return _ToolCall(None, None, None)


def _apply(call: _ToolCall, verdict: ToolVerdict) -> ToolHandle:
    span = call.span
    if span is not None:
        span.attributes.update(verdict.attributes)
    error = verdict.error
    if error is None:
        return ToolHandle(span)
    _finish(span, error)
    if isinstance(error, ToolDenied):
        return ToolHandle(None, denied=str(error))
    raise error


def before_tool(
    run: RunHandle | None,
    tool_name: str,
    arguments: object,
    *,
    summary: Summary = None,
    agent: str | None = None,
) -> ToolHandle:
    """The gate before a tool call, in this order: kill or pause (before the span opens),
    then the tool rule and any approval. A ToolDenied comes back as `denied`; every other
    refusal raises."""
    if api._sink is None:
        return ToolHandle()
    api._gate_check("tool")
    call = _tool_call(run, tool_name, arguments, agent)
    gate = api._gate
    if gate is None:
        return ToolHandle(call.span)
    try:
        verdict = gate.tool_rule(
            tool_name,
            call.trace_id,
            call.input_fp,
            lambda: call.preview(summary, tool_name),
        )
    except HaltwatchStop as exc:
        _finish(call.span, exc)
        raise
    except Exception:
        verdict = gate.verdict_on_error()
    return _apply(call, verdict)


async def abefore_tool(
    run: RunHandle | None,
    tool_name: str,
    arguments: object,
    *,
    summary: Summary = None,
    agent: str | None = None,
) -> ToolHandle:
    if api._sink is None:
        return ToolHandle()
    await api._gate_acheck("tool")
    call = _tool_call(run, tool_name, arguments, agent)
    gate = api._gate
    if gate is None:
        return ToolHandle(call.span)
    try:
        verdict = await gate.atool_rule(
            tool_name,
            call.trace_id,
            call.input_fp,
            lambda: call.preview(summary, tool_name),
        )
    except HaltwatchStop as exc:
        _finish(call.span, exc)
        raise
    except Exception:
        verdict = gate.verdict_on_error()
    return _apply(call, verdict)


# --- framework identity and hook checks ---------------------------------------------------


def register_framework(name: str, version: str | None) -> None:
    """Report the framework at registration; a running agent registers again."""
    try:
        if set_framework(name, version):
            exporter = api._exporter
            if exporter is not None:
                exporter.request_registration()
    except Exception:
        api._internal_error()


def installed_version(distribution: str) -> str | None:
    try:
        return importlib.metadata.version(distribution)
    except Exception:
        return None


def missing_hooks(owner: object, names: Iterable[str]) -> list[str]:
    return [name for name in names if not callable(getattr(owner, name, None))]


def report_degraded(label: str, version: str | None, missing: list[str]) -> None:
    log.error(
        "%s %s isn't supported by haltwatch %s (missing %s); Haltwatch can't control its model "
        "or tool calls",
        label,
        version or "(unknown version)",
        __version__,
        ", ".join(missing),
    )


def provider_for(model: str) -> tuple[str, str]:
    """Guess `(provider, model name for the span)` from a framework's model string."""
    if "/" in model:
        provider, name = model.split("/", 1)
        return provider, name
    if model.startswith("gemini"):
        return "gcp.gemini", model
    if model.startswith("claude"):
        return "anthropic", model
    if model.startswith(("gpt-", "chatgpt")) or (
        len(model) > 1 and model[0] == "o" and model[1].isdigit()
    ):
        return "openai", model
    return "unknown", model
