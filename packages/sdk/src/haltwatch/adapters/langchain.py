"""LangChain / LangGraph adapter.

Agents built with create_agent:

    from haltwatch.adapters.langchain import HaltwatchMiddleware
    agent = create_agent(model, tools, middleware=[HaltwatchMiddleware(), ...])

List HaltwatchMiddleware first: the first middleware wraps the others, so an error that leaves
it ends the invocation. Hand-built LangGraph graphs pass HaltwatchCallbackHandler() in
config={"callbacks": [...]}, and, for deny-and-carry-on, use
ToolNode(tools, wrap_tool_call=haltwatch_tool_wrapper(), awrap_tool_call=haltwatch_atool_wrapper()).
Use the middleware or the handler, not both.

An interrupt() inside a tool is not a failure. With the middleware, the invocation and its
Command(resume=...) are one run; with the callback handler alone, the resume is a run of its own.
The tool that called interrupt() runs again on resume, so loop rules count it twice and approval
rules ask twice. A run left open (an interrupt never resumed) is closed after an hour without
activity, or when too many runs are open; a later resume then opens a fresh run.

A tool that returns Command(graph=Command.PARENT, goto=...) hands off to another agent. With the
middleware the agent's run ends there, unfailed; with the callback handler the parent graph is
still under the handler's root, so the run carries on and records the handoff.
A HaltwatchCallbackHandler attached under an outer chain that has no handler of its own sees no
run start, so it records no run.
"""

import contextlib
import functools
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextvars import ContextVar
from typing import Annotated, Any, NotRequired, TypeVar
from uuid import UUID

try:
    from langchain.agents.middleware import AgentMiddleware, AgentState
    from langchain.agents.middleware.types import (
        ExtendedModelResponse,
        ModelRequest,
        ModelResponse,
        PrivateStateAttr,
    )
    from langchain_core.callbacks import BaseCallbackHandler
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.outputs import LLMResult
    from langchain_core.runnables.config import var_child_runnable_config
    from langgraph.config import get_config
    from langgraph.errors import GraphBubbleUp
    from langgraph.prebuilt.tool_node import ToolCallRequest
    from langgraph.runtime import Runtime
    from langgraph.types import Command
except ImportError as exc:  # pragma: no cover - exercised with the framework missing
    raise ImportError(
        'The LangChain adapter needs LangChain: pip install "haltwatch[langchain]"'
    ) from exc

from haltwatch import api
from haltwatch.adapters import _kit as kit
from haltwatch.adapters._kit import RunEvicted  # re-exported: its name here keeps working
from haltwatch.errors import HaltwatchStop, ToolDenied
from haltwatch.preview import Summary

FRAMEWORK = "langgraph"
LABEL = "LangChain / LangGraph"
MIDDLEWARE_HOOKS = (
    "before_agent",
    "abefore_agent",
    "after_agent",
    "aafter_agent",
    "wrap_model_call",
    "awrap_model_call",
    "wrap_tool_call",
    "awrap_tool_call",
)
MAX_OPEN_RUNS = 1000  # runs whose after_agent never came (an interrupt never resumed)
IDLE_LIMIT_S = 3600.0  # an open run with no activity this long is closed
HANDOFF_TO = "haltwatch.handoff.to"
RESUMED = "haltwatch.run.resumed"

_now: Callable[[], float] = time.monotonic  # tests patch it
_T = TypeVar("_T")


# Set while our middleware (or the ToolNode wrapper) runs a model or tool, so a callback
# handler in the same invocation doesn't gate it twice.
_GATED_MODEL: ContextVar[bool] = ContextVar("haltwatch_langchain_gated_model", default=False)
_GATED_TOOL: ContextVar[bool] = ContextVar("haltwatch_langchain_gated_tool", default=False)


def _setup(owner: object, hooks: tuple[str, ...]) -> bool:
    """Report the framework; True when a hook this adapter needs is missing (degraded)."""
    version = kit.installed_version("langgraph")
    kit.register_framework(FRAMEWORK, version)
    missing = kit.missing_hooks(owner, hooks)
    if missing:
        kit.report_degraded(LABEL, version, missing)
    return bool(missing)


def _identity(model: object) -> tuple[str, str]:
    """(provider, model) from LangChain's tracing parameters."""
    params: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        params = dict(model._get_ls_params())  # type: ignore[attr-defined]
    provider = params.get("ls_provider") or type(model).__name__
    name = (
        params.get("ls_model_name")
        or getattr(model, "model_name", None)
        or getattr(model, "model", None)
        or "unknown"
    )
    return str(provider), str(name)


def _ai_message(response: object) -> AIMessage | None:
    if isinstance(response, AIMessage):
        return response
    if isinstance(response, ExtendedModelResponse):
        response = response.model_response
    for message in getattr(response, "result", None) or []:
        if isinstance(message, AIMessage):
            return message
    return None


def _finish_model(handle: kit.ModelHandle, message: object) -> None:
    try:
        usage = getattr(message, "usage_metadata", None) or {}
        details = usage.get("input_token_details") or {}
        meta = getattr(message, "response_metadata", None) or {}
        handle.finish(
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cached_input_tokens=details.get("cache_read"),
            response_model=meta.get("model_name") or meta.get("model"),
        )
    except Exception:
        api._internal_error()
        handle.finish()


def _denied_message(name: str, call_id: str, text: str) -> ToolMessage:
    return ToolMessage(content=text, tool_call_id=call_id, name=name, status="error")


def _agent_name() -> str | None:
    try:
        name = get_config().get("metadata", {}).get("lc_agent_name")
        return str(name) if name else None
    except Exception:
        return None


@contextlib.contextmanager
def _active(run: kit.RunHandle | None, gated: ContextVar[bool]) -> Iterator[None]:
    token = gated.set(True)
    try:
        if run is None:
            yield
        else:
            with run.activate():
                yield
    finally:
        gated.reset(token)


def _mark(run: kit.RunHandle | None, key: str, value: str | bool) -> None:
    """Set an attribute on the run's root span (a joined run has none)."""
    try:
        root = run._root if run is not None else None
        if root is not None:
            root.attributes[key] = value
    except Exception:
        api._internal_error()


def _handoff(result: object) -> tuple[bool, str | None]:
    """Whether a tool's result hands off to the parent graph, and to which node."""
    try:
        for item in result if isinstance(result, list) else [result]:
            if isinstance(item, Command) and item.graph == Command.PARENT:
                return True, item.goto if isinstance(item.goto, str) else None
    except Exception:
        api._internal_error()
    return False, None


def _ignore(error: BaseException) -> None:
    return None


@contextlib.contextmanager
def _model_end(
    run: kit.RunHandle | None, call: kit.ModelHandle, fail: Callable[[BaseException], None]
) -> Iterator[Callable[[_T], _T]]:
    """Runs the model call inside the run; yields `end`, which records the response."""

    def end(response: _T) -> _T:
        _finish_model(call, _ai_message(response))
        return response

    try:
        with _active(run, _GATED_MODEL):
            yield end
    except GraphBubbleUp:  # an interrupt or a jump to a parent graph: no failure
        call.finish()
        raise
    except BaseException as exc:
        call.finish(error=exc)
        fail(exc)
        raise


@contextlib.contextmanager
def _tool_end(
    run: kit.RunHandle | None,
    tool: kit.ToolHandle,
    fail: Callable[[BaseException], None],
    hand_off: Callable[[str | None], None],
) -> Iterator[Callable[[_T], _T]]:
    """Runs the tool inside the run; yields `end`, which finishes the tool and, when the tool
    returned a parent Command, ends the run with the handoff."""

    def end(result: _T) -> _T:
        tool.finish()
        handed_off, goto = _handoff(result)
        if handed_off:
            hand_off(goto)
        return result

    try:
        with _active(run, _GATED_TOOL):
            yield end
    except GraphBubbleUp:  # an interrupt, or a nested graph's Command landing in this graph
        tool.finish()
        raise
    except BaseException as exc:
        tool.finish(exc)
        fail(exc)
        raise


# The ignores cover the default environment, where the framework is absent and its names are Any.
class _HaltwatchState(AgentState):  # type: ignore[misc, unused-ignore]
    haltwatch_run: NotRequired[  # type: ignore[valid-type, unused-ignore]
        Annotated[str | None, PrivateStateAttr]
    ]


class HaltwatchMiddleware(AgentMiddleware[_HaltwatchState, Any, Any]):  # type: ignore[misc, unused-ignore]
    """Gates every model and tool call of a create_agent agent."""

    state_schema = _HaltwatchState

    def __init__(self, *, summaries: Mapping[str, Summary] | None = None) -> None:
        super().__init__()
        self._summaries: dict[str, Summary] = dict(summaries or {})
        # run key -> (run, last activity), least recently active first
        self._runs: OrderedDict[str, tuple[kit.RunHandle, float]] = OrderedDict()
        self._lock = threading.Lock()
        self._degraded = _setup(AgentMiddleware, MIDDLEWARE_HOOKS)

    # --- runs ---------------------------------------------------------------------------

    def _open(self, state: object) -> dict[str, Any] | None:
        if self._degraded:
            kit.refuse_if_fail_closed()
            return None
        with self._lock:
            if self._seen(self._key(state)) is not None:
                return None  # an interrupted run that is still open: this invocation continues it
            key = uuid.uuid4().hex
            evicted = self._admit(key, kit.open_run(FRAMEWORK))
        _evict(evicted)
        return {"haltwatch_run": key}

    def _seen(self, key: str | None) -> kit.RunHandle | None:
        """The open run under `key`, now marked active. Call with the lock held."""
        entry = self._runs.get(key) if key else None
        if entry is None or key is None:
            return None
        self._runs[key] = (entry[0], _now())
        self._runs.move_to_end(key)
        return entry[0]

    def _admit(self, key: str, handle: kit.RunHandle) -> list[kit.RunHandle]:
        """Add a run, removing idle runs, then the least recently active while too many are
        open. Call with the lock held; close the returned runs outside it."""
        now = _now()
        evicted: list[kit.RunHandle] = []
        while self._runs:
            oldest, (run, seen) = next(iter(self._runs.items()))
            if now - seen <= IDLE_LIMIT_S and len(self._runs) < MAX_OPEN_RUNS:
                break
            del self._runs[oldest]
            evicted.append(run)
        self._runs[key] = (handle, now)
        return evicted

    @staticmethod
    def _key(state: object) -> str | None:
        key = state.get("haltwatch_run") if isinstance(state, Mapping) else None
        return key if isinstance(key, str) else None

    def _run(self, state: object) -> kit.RunHandle | None:
        """The state's run. When it is no longer open (it was evicted, or ended before a
        resume), a fresh run opens under the same key."""
        key = self._key(state)
        if key is None:
            return None
        evicted: list[kit.RunHandle] = []
        with self._lock:
            handle = self._seen(key)
            if handle is None:
                handle = kit.open_run(FRAMEWORK)  # never blocks
                _mark(handle, RESUMED, True)
                evicted = self._admit(key, handle)
        _evict(evicted)
        return handle

    def _close(self, state: object, error: BaseException | None = None) -> None:
        key = self._key(state)
        with self._lock:
            entry = self._runs.pop(key, None) if key else None
        if entry is not None:
            entry[0].close(error)

    def _hand_off(self, state: object, goto: str | None) -> None:
        """A tool returned a Command for the parent graph: this agent's turn, and its run,
        end here, unfailed (after_agent never runs)."""
        if goto is not None:
            with self._lock:
                entry = self._runs.get(self._key(state) or "")
            _mark(entry[0] if entry else None, HANDOFF_TO, goto)
        self._close(state)

    def before_agent(self, state: _HaltwatchState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        return self._open(state)

    async def abefore_agent(
        self, state: _HaltwatchState, runtime: Runtime[Any]
    ) -> dict[str, Any] | None:
        return self._open(state)

    def after_agent(self, state: _HaltwatchState, runtime: Runtime[Any]) -> dict[str, Any] | None:
        self._close(state)
        return None

    async def aafter_agent(
        self, state: _HaltwatchState, runtime: Runtime[Any]
    ) -> dict[str, Any] | None:
        self._close(state)
        return None

    # --- model calls --------------------------------------------------------------------

    def _model_begin(
        self, request: ModelRequest[Any]
    ) -> tuple[kit.RunHandle | None, dict[str, Any]]:
        """The run, and the gate's arguments for this model call."""
        provider, model = _identity(request.model)
        run = self._run(request.state)
        return run, {"provider": provider, "model": model, "agent": _agent_name()}

    def _fail(self, state: object) -> Callable[[BaseException], None]:
        return lambda exc: self._close(state, exc)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        if self._degraded:
            return handler(request)
        run, gate = self._model_begin(request)
        with _closing_on_stop(self._fail(request.state)):
            call = kit.before_model(run, **gate)
        with _model_end(run, call, self._fail(request.state)) as end:
            return end(handler(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        if self._degraded:
            return await handler(request)
        run, gate = self._model_begin(request)
        with _closing_on_stop(self._fail(request.state)):
            call = await kit.abefore_model(run, **gate)
        with _model_end(run, call, self._fail(request.state)) as end:
            return end(await handler(request))

    # --- tool calls ---------------------------------------------------------------------

    def _tool_begin(
        self, request: ToolCallRequest
    ) -> tuple[kit.RunHandle | None, str, str, Any, dict[str, Any]]:
        """The run, the tool's name, call ID and arguments, and the gate's other arguments."""
        name, call_id, args = _tool_parts(request)
        run = self._run(request.state)
        gate = {"summary": self._summaries.get(name), "agent": _agent_name()}
        return run, name, call_id, args, gate

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        if self._degraded:
            return handler(request)
        run, name, call_id, args, gate = self._tool_begin(request)
        with _closing_on_stop(self._fail(request.state)):
            tool = kit.before_tool(run, name, args, **gate)
        if tool.denied is not None:
            return _denied_message(name, call_id, tool.denied)
        state = request.state
        with _tool_end(run, tool, self._fail(state), lambda to: self._hand_off(state, to)) as end:
            return end(handler(request))

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        if self._degraded:
            return await handler(request)
        run, name, call_id, args, gate = self._tool_begin(request)
        with _closing_on_stop(self._fail(request.state)):
            tool = await kit.abefore_tool(run, name, args, **gate)
        if tool.denied is not None:
            return _denied_message(name, call_id, tool.denied)
        state = request.state
        with _tool_end(run, tool, self._fail(state), lambda to: self._hand_off(state, to)) as end:
            return end(await handler(request))


def _evict(runs: list[kit.RunHandle]) -> None:
    for run in runs:
        run.close(RunEvicted())


@contextlib.contextmanager
def _closing_on_stop(close: Callable[[BaseException], None]) -> Iterator[None]:
    """A HaltwatchStop from the gate ends the run before it leaves."""
    try:
        yield
    except HaltwatchStop as exc:
        close(exc)
        raise


CALLBACK_HOOKS = (
    "on_chain_start",
    "on_chain_end",
    "on_chain_error",
    "on_chat_model_start",
    "on_llm_end",
    "on_llm_error",
    "on_tool_start",
    "on_tool_end",
    "on_tool_error",
)


def _failure(error: BaseException) -> BaseException | None:
    """LangGraph's interrupts and parent-graph jumps are control flow, not failures."""
    return None if isinstance(error, GraphBubbleUp) else error


def _guarded(method: Callable[..., None]) -> Callable[..., None]:
    """A callback may raise a HaltwatchStop (it must reach the graph) and nothing else."""

    @functools.wraps(method)
    def run(*args: Any, **kwargs: Any) -> None:
        try:
            method(*args, **kwargs)
        except HaltwatchStop:
            raise
        except Exception:
            api._internal_error()

    return run


class HaltwatchCallbackHandler(BaseCallbackHandler):  # type: ignore[misc, unused-ignore]
    """For hand-built LangGraph graphs: runs open at the root chain, model calls
    are gated before they happen, and tools are gated in on_tool_start. A callback can't
    answer for a tool, so a denied tool raises ToolDenied and the run stops; use the ToolNode
    wrappers to let the run carry on instead."""

    raise_error = True  # our HaltwatchStop exceptions must reach the graph

    def __init__(self, *, summaries: Mapping[str, Summary] | None = None) -> None:
        self._summaries: dict[str, Summary] = dict(summaries or {})
        self._lock = threading.Lock()
        self._roots: dict[UUID, UUID] = {}  # LangChain chain run ID -> its root run ID
        self._runs: dict[UUID, kit.RunHandle] = {}  # root run ID -> Haltwatch run
        self._names: dict[UUID, str] = {}  # root run ID -> the graph's name
        self._seen: OrderedDict[UUID, float] = OrderedDict()  # root run ID -> last activity
        self._models: dict[UUID, kit.ModelHandle] = {}
        self._tools: dict[UUID, kit.ToolHandle] = {}
        self._degraded = _setup(BaseCallbackHandler, CALLBACK_HOOKS)

    def _touch(self, root: UUID | None) -> None:
        """Mark a root active. Call with the lock held."""
        if root is not None and root in self._seen:
            self._seen[root] = _now()
            self._seen.move_to_end(root)

    def _root(self, run_id: UUID | None) -> UUID | None:
        if run_id is None:
            return None
        with self._lock:
            root = self._roots.get(run_id)
            self._touch(root)
            return root

    def run_for(self, run_id: UUID | None) -> kit.RunHandle | None:
        root = self._root(run_id)
        with self._lock:
            return self._runs.get(root) if root is not None else None

    def name_for(self, run_id: UUID | None) -> str | None:
        root = self._root(run_id)
        with self._lock:
            return self._names.get(root) if root is not None else None

    def _evict_idle(self) -> list[kit.RunHandle]:
        """Forget roots idle longer than IDLE_LIMIT_S (their end never came). Call with the
        lock held; close the returned runs outside it."""
        now = _now()
        idle: set[UUID] = set()
        while self._seen:
            root, seen = next(iter(self._seen.items()))
            if now - seen <= IDLE_LIMIT_S:
                break
            del self._seen[root]
            idle.add(root)
        if not idle:
            return []
        for chain in [c for c, root in self._roots.items() if root in idle]:
            del self._roots[chain]
        for root in idle:
            self._names.pop(root, None)
        return [run for root in idle if (run := self._runs.pop(root, None)) is not None]

    @_guarded
    def on_chain_start(
        self,
        serialized: dict[str, Any] | None,
        inputs: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        **kwargs: Any,
    ) -> None:
        if parent_run_id is not None:
            with self._lock:
                root = self._roots.get(parent_run_id, parent_run_id)
                self._roots[run_id] = root
                self._touch(root)
            return
        if self._degraded:
            kit.refuse_if_fail_closed()
            return
        handle = kit.open_run(FRAMEWORK)
        with self._lock:
            evicted = self._evict_idle()
            self._roots[run_id] = run_id
            self._runs[run_id] = handle
            self._seen[run_id] = _now()
            name = kwargs.get("name")
            if isinstance(name, str) and name:
                self._names[run_id] = name
        _evict(evicted)

    def _end_chain(self, run_id: UUID, error: BaseException | None) -> None:
        with self._lock:
            self._roots.pop(run_id, None)
            handle = self._runs.pop(run_id, None)
            self._names.pop(run_id, None)
            self._seen.pop(run_id, None)
        if handle is not None:
            handle.close(error)

    def _hand_off(self, run_id: UUID | None, goto: str | None) -> None:
        """A ToolNode under `run_id` returned a Command for the parent graph. That graph is
        still under this handler's root, so the run carries on and ends at the root's
        on_chain_end; the handoff is recorded on its root."""
        if goto is not None:
            _mark(self.run_for(run_id), HANDOFF_TO, goto)

    @_guarded
    def on_chain_end(self, outputs: Any, *, run_id: UUID, **kwargs: Any) -> None:
        self._end_chain(run_id, None)

    @_guarded
    def on_chain_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        self._end_chain(run_id, _failure(error))

    @_guarded
    def on_chat_model_start(
        self,
        serialized: dict[str, Any] | None,
        messages: Any,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if self._degraded or _GATED_MODEL.get():
            return
        meta = metadata or {}
        params = kwargs.get("invocation_params") or {}
        provider = str(meta.get("ls_provider") or "unknown")
        model = str(
            meta.get("ls_model_name")
            or params.get("model")
            or params.get("model_name")
            or "unknown"
        )
        handle = kit.before_model(
            self.run_for(parent_run_id),
            provider=provider,
            model=model,
            agent=self.name_for(parent_run_id),
        )
        with self._lock:
            self._models[run_id] = handle

    @_guarded
    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            handle = self._models.pop(run_id, None)
        if handle is None:
            return
        message = None
        with contextlib.suppress(Exception):
            message = getattr(response.generations[0][0], "message", None)
        _finish_model(handle, message)

    @_guarded
    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            handle = self._models.pop(run_id, None)
        if handle is not None:
            handle.finish(error=_failure(error))

    @_guarded
    def on_tool_start(
        self,
        serialized: dict[str, Any] | None,
        input_str: str,
        *,
        run_id: UUID,
        parent_run_id: UUID | None = None,
        inputs: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if self._degraded or _GATED_TOOL.get():
            return
        name = str((serialized or {}).get("name") or kwargs.get("name") or "tool")
        arguments: object = inputs if isinstance(inputs, Mapping) else input_str
        tool = kit.before_tool(
            self.run_for(parent_run_id),
            name,
            arguments,
            summary=self._summaries.get(name),
            agent=self.name_for(parent_run_id),
        )
        if tool.denied is not None:
            raise ToolDenied(tool.denied)
        with self._lock:
            self._tools[run_id] = tool

    @_guarded
    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            tool = self._tools.pop(run_id, None)
        if tool is not None:
            tool.finish()

    @_guarded
    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        with self._lock:
            tool = self._tools.pop(run_id, None)
        if tool is not None:
            tool.finish(_failure(error))


def _graph_context() -> tuple[
    HaltwatchCallbackHandler | None, UUID | None, kit.RunHandle | None, str | None
]:
    """For the ToolNode now running: the callback handler attached to it (if any), the
    LangChain run it runs under, and that handler's Haltwatch run and graph name."""
    if var_child_runnable_config.get() is None:
        return None, None, None, None  # outside a graph there is no config
    try:
        manager = get_config().get("callbacks")
        parent = getattr(manager, "parent_run_id", None)
        for handler in getattr(manager, "handlers", None) or []:
            if isinstance(handler, HaltwatchCallbackHandler):
                return handler, parent, handler.run_for(parent), handler.name_for(parent)
    except Exception:
        api._internal_error()
    return None, None, None, None


def _graph_hand_off(
    handler: HaltwatchCallbackHandler | None, parent: UUID | None
) -> Callable[[str | None], None]:
    """Records a handoff on the handler's run; without a handler there is no run."""

    def hand_off(goto: str | None) -> None:
        if handler is not None:
            handler._hand_off(parent, goto)

    return hand_off


def _tool_parts(request: ToolCallRequest) -> tuple[str, str, Any]:
    call = request.tool_call
    return str(call.get("name") or "tool"), str(call.get("id") or ""), call.get("args") or {}


def haltwatch_tool_wrapper(
    *, summaries: Mapping[str, Summary] | None = None
) -> Callable[
    [ToolCallRequest, Callable[[ToolCallRequest], ToolMessage | Command[Any]]],
    ToolMessage | Command[Any],
]:
    """For ToolNode(wrap_tool_call=...): a denied tool becomes an error ToolMessage and the
    graph carries on. Works with or without HaltwatchCallbackHandler."""
    table: dict[str, Summary] = dict(summaries or {})

    def wrap(
        request: ToolCallRequest, handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]]
    ) -> ToolMessage | Command[Any]:
        owner, parent, run, agent = _graph_context()
        name, call_id, args = _tool_parts(request)
        tool = kit.before_tool(run, name, args, summary=table.get(name), agent=agent)
        if tool.denied is not None:
            return _denied_message(name, call_id, tool.denied)
        with _tool_end(run, tool, _ignore, _graph_hand_off(owner, parent)) as end:
            return end(handler(request))

    return wrap


def haltwatch_atool_wrapper(
    *, summaries: Mapping[str, Summary] | None = None
) -> Callable[
    [ToolCallRequest, Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]]],
    Awaitable[ToolMessage | Command[Any]],
]:
    """The async form of haltwatch_tool_wrapper, for ToolNode(awrap_tool_call=...)."""
    table: dict[str, Summary] = dict(summaries or {})

    async def wrap(
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        owner, parent, run, agent = _graph_context()
        name, call_id, args = _tool_parts(request)
        tool = await kit.abefore_tool(run, name, args, summary=table.get(name), agent=agent)
        if tool.denied is not None:
            return _denied_message(name, call_id, tool.denied)
        with _tool_end(run, tool, _ignore, _graph_hand_off(owner, parent)) as end:
            return end(await handler(request))

    return wrap
