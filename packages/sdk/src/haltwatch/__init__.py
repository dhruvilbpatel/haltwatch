"""Haltwatch Python SDK: report runs, model calls and tool calls to Haltwatch."""

from haltwatch._version import __version__
from haltwatch.api import ModelCall, flush, init, model_call, run, shutdown, stats, tool
from haltwatch.errors import (
    AgentKilled,
    AgentPaused,
    BudgetExceeded,
    HaltwatchStop,
    HaltwatchUnavailable,
    ToolDenied,
    stopped_by,
)

__all__ = [
    "AgentKilled",
    "AgentPaused",
    "BudgetExceeded",
    "ModelCall",
    "HaltwatchStop",
    "HaltwatchUnavailable",
    "ToolDenied",
    "__version__",
    "flush",
    "init",
    "model_call",
    "run",
    "shutdown",
    "stats",
    "stopped_by",
    "tool",
]
