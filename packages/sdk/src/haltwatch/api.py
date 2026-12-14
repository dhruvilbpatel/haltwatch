"""The public API. Nothing here raises its own errors into the agent: they are logged
and counted. Only exceptions from the agent's own code propagate, unchanged."""

import atexit
import functools
import inspect
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from contextvars import Token
from datetime import UTC, datetime
from types import FrameType, TracebackType
from typing import Any, Literal, Protocol, Self, cast, overload

from haltwatch import context
from haltwatch.config import Config, load_config
from haltwatch.control import Controller
from haltwatch.errors import HaltwatchStop
from haltwatch.exporter import Exporter
from haltwatch.fingerprint import fingerprint
from haltwatch.gate import Gate, Kind, ToolVerdict
from haltwatch.otlp import STATUS_ERROR, STATUS_OK, AttributeValue, SpanRecord
from haltwatch.preview import Summary, summary_preview
from haltwatch.transport import TIMEOUT, HttpxTransport, Transport
from haltwatch.usage import Usage, extract_usage

log = logging.getLogger("haltwatch")


class Sink(Protocol):
    def start_run(self, trace_id: str, trigger: str | None, started_at: datetime) -> None: ...

    def add_span(self, record: SpanRecord) -> None: ...


_sink: Sink | None = None
_agent_name = ""
_internal_errors = 0

CONTROL_TIMEOUT = 2.0  # a lease request waits at most 2 s
MAX_STOP_REASON = 500
OnPause = Literal["hold", "raise"]

_gate: Gate | None = None
_controller: Controller | None = None
_gate_options: dict[str, Any] = {}


def _set_sink(sink: Sink | None, agent_name: str = "") -> None:
    """Where finished spans go. init() installs the exporter; tests install a recorder."""
    global _sink, _agent_name
    _sink = sink
    _agent_name = agent_name


def _internal_error() -> None:
    global _internal_errors
    _internal_errors += 1
    log.warning("Haltwatch SDK error (ignored; the agent keeps running)", exc_info=True)


def stats() -> dict[str, int]:
    dropped = getattr(_sink, "dropped_spans", 0)
    return {"internal_errors": _internal_errors, "dropped_spans": int(dropped)}


def _gate_check(kind: Kind, trace_id: str | None = None, model: str | None = None) -> str | None:
    gate = _gate
    if gate is None:
        return None
    try:
        return gate.check(kind, trace_id, model)
    except HaltwatchStop:
        raise
    except Exception:
        _internal_error()
        return None


async def _gate_acheck(
    kind: Kind, trace_id: str | None = None, model: str | None = None
) -> str | None:
    gate = _gate
    if gate is None:
        return None
    try:
        return await gate.acheck(kind, trace_id, model)
    except HaltwatchStop:
        raise
    except Exception:
        _internal_error()
        return None


def _span_record(
    name: str,
    attributes: dict[str, AttributeValue],
    trace_id: str,
    span_id: str,
    parent_id: str | None,
    start_ns: int,
    exc: BaseException | None,
) -> SpanRecord:
    """A finished span, shared by the scopes here and the adapter kit. `exc` marks it as an
    error by type only: never str(exc), which can carry prompts or arguments."""
    attributes = dict(attributes)
    error_type = "" if exc is None else type(exc).__qualname__
    if exc is not None:
        attributes["error.type"] = error_type
    return SpanRecord(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_id,
        name=name,
        start_ns=start_ns,
        end_ns=time.time_ns(),
        attributes=attributes,
        status_code=STATUS_OK if exc is None else STATUS_ERROR,
        status_message=error_type,
    )


class _Scope:
    """One span: opened on enter, handed to the sink on exit."""

    def __init__(
        self, name: str, attributes: dict[str, AttributeValue], *, new_trace: bool = False
    ) -> None:
        self._name = name
        self._attributes = attributes
        self._new_trace = new_trace
        self._ctx: context.SpanContext | None = None
        self._parent_id: str | None = None
        self._token: Token[context.SpanContext | None] | None = None
        self._start_ns = 0

    def _open(self) -> None:
        try:
            if _sink is None:
                return
            parent = context.current()
            if parent is None or self._new_trace:
                trace_id, self._parent_id = context.new_trace_id(), None
            else:
                trace_id, self._parent_id = parent.trace_id, parent.span_id
            self._ctx = context.SpanContext(trace_id, context.new_span_id())
            self._start_ns = time.time_ns()
            self._token = context.push(self._ctx)
            self._on_open(self._ctx)
        except Exception:
            _internal_error()

    def _on_open(self, ctx: context.SpanContext) -> None:
        return None

    def _close(self, exc: BaseException | None) -> None:
        try:
            if self._token is not None:
                token, self._token = self._token, None
                context.pop(token)
            sink, ctx = _sink, self._ctx
            if sink is None or ctx is None:
                return
            sink.add_span(
                _span_record(
                    self._name,
                    self._attributes,
                    ctx.trace_id,
                    ctx.span_id,
                    self._parent_id,
                    self._start_ns,
                    exc,
                )
            )
        except Exception:
            _internal_error()

    def _gate_before(self) -> None:
        return None

    def _gate_after(self) -> None:
        return None

    async def _agate_before(self) -> None:
        return None

    async def _agate_after(self) -> None:
        return None

    def __enter__(self) -> Self:
        self._gate_before()  # run and tool: may raise before anything opens
        self._open()
        try:
            self._gate_after()  # model calls: needs the trace ID
        except HaltwatchStop as exc:
            self._close(exc)
            raise
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._close(exc)

    async def __aenter__(self) -> Self:
        await self._agate_before()
        self._open()
        try:
            await self._agate_after()
        except HaltwatchStop as exc:
            self._close(exc)
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._close(exc)


ScopeFactory = Callable[[tuple[Any, ...], dict[str, Any]], _Scope]


def _wrap[**P, R](func: Callable[P, R], scope_for: ScopeFactory) -> Callable[P, R]:
    if inspect.isgeneratorfunction(func) or inspect.isasyncgenfunction(func):
        log.warning(
            "Haltwatch does not trace generator functions; %s runs untraced",
            getattr(func, "__qualname__", func),
        )
        return cast(Callable[P, R], func)
    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
            async with scope_for(args, kwargs):
                return await cast(Awaitable[Any], func(*args, **kwargs))

        return cast(Callable[P, R], async_wrapper)

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        with scope_for(args, kwargs):
            return func(*args, **kwargs)

    return wrapper


MAX_TRIGGER_LENGTH = 100


class RunScope(_Scope):
    """One run of the agent: a new trace whose root span is `invoke_agent`."""

    def __init__(self, trigger: str | None = None, name: str | None = None) -> None:
        if trigger:
            trigger = trigger[:MAX_TRIGGER_LENGTH]  # the server refuses longer ones
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": _agent_name,
        }
        if trigger:
            attributes["haltwatch.run.trigger"] = trigger
        super().__init__(name or f"invoke_agent {_agent_name}", attributes, new_trace=True)
        self._trigger = trigger
        self._run_name = name

    def _on_open(self, ctx: context.SpanContext) -> None:
        sink = _sink
        if sink is not None:
            started_at = datetime.fromtimestamp(self._start_ns / 1e9, UTC)
            sink.start_run(ctx.trace_id, self._trigger, started_at)

    def _gate_before(self) -> None:
        _gate_check("run")

    async def _agate_before(self) -> None:
        await _gate_acheck("run")

    def _close(self, exc: BaseException | None) -> None:
        ctx = self._ctx
        if isinstance(exc, HaltwatchStop):
            self._attributes["haltwatch.run.outcome"] = "stopped"
            self._attributes["haltwatch.run.stop_reason"] = str(exc)[:MAX_STOP_REASON]
        super()._close(exc)
        gate = _gate
        if gate is not None and ctx is not None:
            try:
                gate.end_run(ctx.trace_id)
            except Exception:
                _internal_error()

    def __call__[**P, R](self, func: Callable[P, R]) -> Callable[P, R]:
        trigger, name = self._trigger, self._run_name
        return _wrap(func, lambda args, kwargs: RunScope(trigger, name))


class ModelCall(_Scope):
    """One model call. Use record(response) or set_usage(...) inside the block."""

    def __init__(self, provider: str, model: str) -> None:
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
        }
        super().__init__(f"chat {model}", attributes)
        self._model = model

    def record(self, response: object) -> None:
        if _sink is None:
            return
        try:
            usage = extract_usage(response)
            if usage is not None:
                self._apply(usage)
            model = getattr(response, "model", None)
            if model is None and isinstance(response, dict):
                model = response.get("model")
            if isinstance(model, str) and model:
                self.set_model(model)
        except Exception:
            _internal_error()

    def set_usage(
        self,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
    ) -> None:
        self._apply(Usage(input_tokens, output_tokens, cached_input_tokens))

    def set_model(self, model: str) -> None:
        self._attributes["gen_ai.response.model"] = model

    def _apply(self, usage: Usage) -> None:
        if usage.input_tokens is not None:
            self._attributes["gen_ai.usage.input_tokens"] = usage.input_tokens
        if usage.output_tokens is not None:
            self._attributes["gen_ai.usage.output_tokens"] = usage.output_tokens
        if usage.cached_input_tokens is not None:
            self._attributes["gen_ai.usage.cache_read.input_tokens"] = usage.cached_input_tokens

    def _stamp(self, lease_id: str | None) -> None:
        if lease_id:
            self._attributes["haltwatch.lease.id"] = lease_id

    def _gate_after(self) -> None:
        ctx = self._ctx
        self._stamp(_gate_check("model", ctx.trace_id if ctx else None, self._model))

    async def _agate_after(self) -> None:
        ctx = self._ctx
        self._stamp(await _gate_acheck("model", ctx.trace_id if ctx else None, self._model))

    def _close(self, exc: BaseException | None) -> None:
        super()._close(exc)
        gate, ctx = _gate, self._ctx
        if gate is None or ctx is None:
            return
        try:
            attributes = self._attributes
            model = attributes.get("gen_ai.response.model") or self._model

            def tokens(key: str) -> int | None:
                value = attributes.get(key)
                return value if isinstance(value, int) else None

            gate.after_model(
                ctx.trace_id,
                str(model),
                tokens("gen_ai.usage.input_tokens"),
                tokens("gen_ai.usage.output_tokens"),
                tokens("gen_ai.usage.cache_read.input_tokens"),
                requested=self._model,
            )
            if self._parent_id is None:  # a model call outside any run is its own run
                gate.end_run(ctx.trace_id)
        except Exception:
            _internal_error()


def _bound_arguments(
    func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any]:
    signature = inspect.signature(func)
    try:
        bound = signature.bind(*args, **kwargs)
    except TypeError:  # the call itself will fail the same way
        return {"args": list(args), "kwargs": kwargs}
    bound.apply_defaults()
    arguments = dict(bound.arguments)
    first = next(iter(signature.parameters), None)
    if first in ("self", "cls"):
        arguments.pop(first, None)
    return arguments


class ToolScope(_Scope):
    def __init__(
        self,
        tool_name: str,
        func: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        summary: Summary = None,
    ) -> None:
        attributes: dict[str, AttributeValue] = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": tool_name,
        }
        self._tool_name = tool_name
        self._func = func
        self._args = args
        self._kwargs = kwargs
        self._summary = summary
        self._input_fp: str | None = None
        if _sink is not None or _gate is not None:
            try:
                self._input_fp = fingerprint(_bound_arguments(func, args, kwargs))
                attributes["haltwatch.tool.input_fp"] = self._input_fp
            except Exception:
                _internal_error()
        super().__init__(f"execute_tool {tool_name}", attributes)

    def preview(self) -> dict[str, Any]:
        """Built only when an approval is needed. Never raises."""
        try:
            arguments = _bound_arguments(self._func, self._args, self._kwargs)
            return summary_preview(self._summary, arguments, self._tool_name)
        except Exception:
            _internal_error()
            return {"…": "preview unavailable"}

    def _gate_before(self) -> None:
        _gate_check("tool")

    async def _agate_before(self) -> None:
        await _gate_acheck("tool")

    def _apply(self, verdict: ToolVerdict) -> None:
        self._attributes.update(verdict.attributes)
        if verdict.error is not None:
            raise verdict.error

    def _gate_after(self) -> None:
        gate = _gate
        if gate is None:
            return
        trace = self._ctx.trace_id if self._ctx is not None else None
        try:
            verdict = gate.tool_rule(self._tool_name, trace, self._input_fp, self.preview)
        except HaltwatchStop:
            raise
        except Exception:
            verdict = gate.verdict_on_error()
        self._apply(verdict)

    async def _agate_after(self) -> None:
        gate = _gate
        if gate is None:
            return
        trace = self._ctx.trace_id if self._ctx is not None else None
        try:
            verdict = await gate.atool_rule(self._tool_name, trace, self._input_fp, self.preview)
        except HaltwatchStop:
            raise
        except Exception:
            verdict = gate.verdict_on_error()
        self._apply(verdict)


class _ToolDecorator:
    def __init__(self, name: str | None, summary: Summary = None) -> None:
        self._name = name
        self._summary = summary

    def __call__[**P, R](self, func: Callable[P, R], /) -> Callable[P, R]:
        tool_name = self._name or str(getattr(func, "__name__", "tool"))
        return _wrap(
            func,
            lambda args, kwargs: ToolScope(tool_name, func, args, kwargs, summary=self._summary),
        )


@overload
def run[**P, R](func: Callable[P, R], /) -> Callable[P, R]: ...
@overload
def run(*, trigger: str | None = None, name: str | None = None) -> RunScope: ...
def run(
    func: Callable[..., Any] | None = None,
    /,
    *,
    trigger: str | None = None,
    name: str | None = None,
) -> Any:
    """`with run():`, `async with run():`, `@run` or `@run(trigger=...)` on sync or async
    functions; generator functions are not traced."""
    scope = RunScope(trigger, name)
    return scope(func) if func is not None else scope


@overload
def tool[**P, R](func: Callable[P, R], /) -> Callable[P, R]: ...
@overload
def tool(*, name: str | None = None, summary: Summary = None) -> _ToolDecorator: ...
def tool(
    func: Callable[..., Any] | None = None,
    /,
    *,
    name: str | None = None,
    summary: Summary = None,
) -> Any:
    """`@tool` or `@tool(name=...)` on sync or async functions and methods; generator
    functions are not traced.

    `summary`: a function of the tool's arguments returning the text an approver sees, or
    False to share no arguments; by default a redacted preview of the arguments."""
    decorator = _ToolDecorator(name, summary)
    return decorator(func) if func is not None else decorator


def model_call(provider: str, model: str) -> ModelCall:
    """`with model_call(provider, model) as call:` (or `async with`)."""
    return ModelCall(provider, model)


_exporter: Exporter | None = None
_make_transport: Callable[..., Transport] | None = None
_hooks_installed = False
_crashed = False  # an uncaught exception reached the main thread: not a clean exit


def _httpx_transport(config: Config, timeout: float = TIMEOUT) -> Transport:
    return HttpxTransport(config.url, config.api_key or "", timeout=timeout)


def _start_control(exporter: Exporter, transport: Transport) -> None:
    """The control thread and the gate. A 401 on either side stops both."""
    global _gate, _controller
    controller = Controller(
        transport,
        exporter.ensure_registered,
        on_unauthorized=exporter.disable,
        failure_mode=exporter.config.failure_mode or "fail_open",
    )
    exporter.on_stop = controller.disable
    if exporter.disabled:  # refused before the hook was in place
        controller.disable()
    controller.start()
    _controller = controller
    _gate = Gate(controller, **_gate_options)


def init(
    agent: str,
    *,
    url: str | None = None,
    api_key: str | None = None,
    transport: Transport | None = None,
    on_pause: OnPause = "hold",
    pause_timeout: float = 1800.0,
    failure_mode: Literal["fail_open", "fail_closed"] | None = None,
) -> None:
    """Connect this process to Haltwatch as `agent`. Without an API key, Haltwatch stays off
    and the wrappers just run the wrapped code. Calling init() again replaces the setup.

    on_pause: "hold" waits at the next run, model or tool call while the agent is paused;
    "raise" raises haltwatch.AgentPaused instead. pause_timeout: seconds to hold before
    raising AgentPaused.

    failure_mode (or HALTWATCH_FAILURE_MODE): the failure mode to assume until this process
    first reaches Haltwatch. With "fail_closed", tool calls are refused while the agent's tool
    rules aren't loaded; once Haltwatch answers, the mode set on the dashboard applies."""
    global _exporter, _make_transport, _gate_options
    try:
        if _exporter is not None:
            shutdown(timeout=1.0)
        config = load_config(agent, url=url, api_key=api_key, failure_mode=failure_mode)
        if not config.agent:
            log.warning("haltwatch.init() needs an agent name; Haltwatch is disabled")
            return
        if config.api_key is None:
            log.warning(
                "HALTWATCH_API_KEY is not set; Haltwatch is disabled for agent %r", config.agent
            )
            return
        if on_pause not in ("hold", "raise"):
            log.warning("on_pause must be 'hold' or 'raise'; using 'hold'")
            on_pause = "hold"
        _gate_options = {"on_pause": on_pause, "pause_timeout": max(0.0, float(pause_timeout))}
        if transport is not None:
            given = transport

            def reuse(_config: Config, _timeout: float = TIMEOUT) -> Transport:
                return given

            _make_transport = reuse
        else:
            _make_transport = _httpx_transport
        exporter = Exporter(config, _make_transport(config))
        exporter.start()
        _exporter = exporter
        _set_sink(exporter, config.agent)
        _start_control(exporter, _make_transport(config, CONTROL_TIMEOUT))
        _install_process_hooks()
    except Exception:
        _internal_error()


def flush(timeout: float = 5.0) -> bool:
    """Wait until queued data has been sent. False if the timeout ran out first."""
    exporter = _exporter
    if exporter is None:
        return True
    try:
        return exporter.flush(timeout)
    except Exception:
        _internal_error()
        return False


def shutdown(timeout: float = 5.0) -> None:
    """Flush and stop sending. Runs automatically at interpreter exit."""
    global _exporter, _gate, _controller
    exporter, _exporter = _exporter, None
    controller, _controller = _controller, None
    _gate = None
    _set_sink(None)
    if controller is not None:
        # Called from `finally` while the agent's own exception propagates: that is a crash,
        # though sys.excepthook hasn't seen it yet.
        propagating = sys.exc_info()[1]
        failing = propagating is not None and not isinstance(
            propagating, (KeyboardInterrupt, SystemExit)
        )
        try:
            controller.stop(
                timeout=min(timeout, 1.0), clean=not (_crashed or failing)
            )  # sends queued releases and the ack
        except Exception:
            _internal_error()
    if exporter is not None:
        try:
            exporter.shutdown(timeout)
        except Exception:
            _internal_error()


def _install_process_hooks() -> None:
    global _hooks_installed
    if _hooks_installed:
        return
    previous = sys.excepthook

    def note_crash(
        kind: type[BaseException], error: BaseException, trace: TracebackType | None
    ) -> None:
        global _crashed
        if not issubclass(kind, KeyboardInterrupt):  # Ctrl+C is a deliberate, clean stop
            _crashed = True  # atexit still runs after this; the final poll must not say "stopped"
        previous(kind, error, trace)

    sys.excepthook = note_crash
    atexit.register(shutdown)
    _install_sigterm_exit()
    if hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=_after_fork)
    _hooks_installed = True


def _install_sigterm_exit() -> None:
    """A deploy's SIGTERM kills the process without running atexit by default, so the final
    poll never says "stopped". Turn it into SystemExit(143), a clean exit. A handler the agent
    installed is left alone, and signals can only be set from the main thread."""
    if threading.current_thread() is not threading.main_thread():
        return
    try:
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return
        signal.signal(signal.SIGTERM, _exit_on_sigterm)
    except (ValueError, OSError):
        return


def _exit_on_sigterm(signum: int, frame: FrameType | None) -> None:
    raise SystemExit(128 + signal.SIGTERM)


def _after_fork() -> None:
    """In a forked child the exporter and control threads are gone: start fresh ones for the
    same agent. The child gets a fresh gate too: the parent's leases stay the parent's."""
    global _exporter
    try:
        parent = _exporter
        if parent is None or _make_transport is None:
            return
        child = Exporter(parent.config, _make_transport(parent.config), agent_id=parent.agent_id)
        child.start()
        _exporter = child
        _set_sink(child, parent.agent_name)
        _start_control(child, _make_transport(parent.config, CONTROL_TIMEOUT))
    except Exception:
        _internal_error()
