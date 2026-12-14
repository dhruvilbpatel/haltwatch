"""Pydantic AI adapter.

    from haltwatch.adapters.pydantic_ai import HaltwatchCapability
    agent = Agent("openai:gpt-4o-mini", capabilities=[HaltwatchCapability()])

Don't also send Pydantic AI's own OpenTelemetry to Haltwatch: every call would appear twice.
"""

import copy
from collections.abc import Mapping
from typing import Any

try:
    from pydantic_ai import AgentRunResult, ModelRequestContext, RunContext
    from pydantic_ai.capabilities import (
        AbstractCapability,
        WrapModelRequestHandler,
        WrapRunHandler,
        WrapToolExecuteHandler,
    )
    from pydantic_ai.exceptions import SkipToolExecution
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.tools import ToolDefinition
except ImportError as exc:  # pragma: no cover - exercised with the framework missing
    raise ImportError(
        'The Pydantic AI adapter needs Pydantic AI: pip install "haltwatch[pydantic-ai]"'
    ) from exc

from haltwatch import api
from haltwatch.adapters import _kit as kit
from haltwatch.preview import Summary

FRAMEWORK = "pydantic-ai"
LABEL = "Pydantic AI"
CAPABILITY_HOOKS = ("for_run", "wrap_run", "wrap_model_request", "wrap_tool_execute")


def _agent_name(ctx: RunContext[Any]) -> str | None:
    agent = getattr(ctx, "agent", None)
    name = getattr(agent, "name", None)
    return name if isinstance(name, str) and name else None


class HaltwatchCapability(AbstractCapability[Any]):  # type: ignore[misc, unused-ignore]
    """Gates every model request and tool call of a Pydantic AI agent run."""

    def __init__(self, *, summaries: Mapping[str, Summary] | None = None) -> None:
        self._summaries: dict[str, Summary] = dict(summaries or {})
        self._run: kit.RunHandle | None = None
        version = kit.installed_version("pydantic-ai-slim") or kit.installed_version("pydantic-ai")
        kit.register_framework(FRAMEWORK, version)
        missing = kit.missing_hooks(AbstractCapability, CAPABILITY_HOOKS)
        if missing:
            kit.report_degraded(LABEL, version, missing)
        self._degraded = bool(missing)

    async def for_run(self, ctx: RunContext[Any]) -> "HaltwatchCapability":
        """A per-run copy holds the run handle, so concurrent runs never share one."""
        fresh = copy.copy(self)
        fresh._run = None
        return fresh

    async def wrap_run(
        self, ctx: RunContext[Any], *, handler: WrapRunHandler
    ) -> AgentRunResult[Any]:
        if self._degraded:
            kit.refuse_if_fail_closed()
            return await handler()
        run = kit.open_run(FRAMEWORK)
        self._run = run
        try:
            with run.activate():
                result = await handler()
        except BaseException as exc:
            run.close(exc)
            raise
        try:
            run.close()
        except Exception:
            api._internal_error()
        return result

    async def wrap_model_request(
        self,
        ctx: RunContext[Any],
        *,
        request_context: ModelRequestContext,
        handler: WrapModelRequestHandler,
    ) -> ModelResponse:
        if self._degraded:
            return await handler(request_context)
        model = request_context.model
        call = await kit.abefore_model(
            self._run,
            provider=str(getattr(model, "system", None) or "unknown"),
            model=str(getattr(model, "model_name", None) or "unknown"),
            agent=_agent_name(ctx),
        )
        try:
            response = await handler(request_context)
        except BaseException as exc:
            call.finish(error=exc)
            raise
        try:
            usage = response.usage
            call.finish(
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=usage.cache_read_tokens or None,
                response_model=response.model_name,
            )
        except Exception:
            api._internal_error()
            call.finish()
        return response

    async def wrap_tool_execute(
        self,
        ctx: RunContext[Any],
        *,
        call: ToolCallPart,
        tool_def: ToolDefinition,
        args: dict[str, Any],
        handler: WrapToolExecuteHandler,
    ) -> Any:
        if self._degraded:
            return await handler(args)
        tool = await kit.abefore_tool(
            self._run,
            call.tool_name,
            args,
            summary=self._summaries.get(call.tool_name),
            agent=_agent_name(ctx),
        )
        if tool.denied is not None:
            raise SkipToolExecution(tool.denied)
        try:
            result = await handler(args)
        except SkipToolExecution:
            tool.finish()
            raise
        except BaseException as exc:
            tool.finish(exc)
            raise
        tool.finish()
        return result
