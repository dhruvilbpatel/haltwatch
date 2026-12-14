"""The exceptions Haltwatch raises on purpose. They are the only exceptions the SDK lets
reach the agent; every other SDK failure is caught and logged."""


class HaltwatchStop(Exception):
    """Haltwatch stopped this step. Catch it to end the agent's work cleanly."""


class AgentPaused(HaltwatchStop):
    """The agent is paused, and holding was turned off or lasted longer than pause_timeout."""


class AgentKilled(HaltwatchStop):
    """The agent was killed. Nothing runs until an owner resumes it."""


class BudgetExceeded(HaltwatchStop):
    """A budget refused this run's next model call."""


class HaltwatchUnavailable(HaltwatchStop):
    """Haltwatch can't be reached, and the agent's failure mode or allowance says stop."""


class ToolDenied(HaltwatchStop):
    """A tool rule or an approval decision refused this tool call. The tool did not run."""


MAX_WRAP_DEPTH = 10


def stopped_by(exc: BaseException | None) -> HaltwatchStop | None:
    """The HaltwatchStop inside `exc`: `exc` itself, or one found by following `__cause__` and
    `__context__` up to 10 levels down (frameworks sometimes wrap our exceptions, for example
    the OpenAI Agents SDK's UserError). None if there is none. Never raises."""
    try:
        frontier: list[BaseException] = [exc] if exc is not None else []
        seen: set[int] = set()
        for _ in range(MAX_WRAP_DEPTH + 1):
            following: list[BaseException] = []
            for error in frontier:
                if id(error) in seen:
                    continue
                seen.add(id(error))
                if isinstance(error, HaltwatchStop):
                    return error
                following.extend(e for e in (error.__cause__, error.__context__) if e is not None)
            if not following:
                return None
            frontier = following
        return None
    except Exception:
        return None
