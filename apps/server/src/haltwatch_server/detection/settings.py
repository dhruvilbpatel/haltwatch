"""An agent's effective health settings, and cron maths in UTC."""

from dataclasses import dataclass
from datetime import UTC, datetime

from croniter import CroniterError, croniter

from haltwatch_server.db.models import Agent, Workspace

SCHEDULE_HINT = "Enter a cron expression with 5 fields, like 0 * * * *"
MAX_CATCH_UP = 10_000
_PROBE_START = datetime(2026, 1, 1, tzinfo=UTC)


class InvalidSchedule(ValueError):
    pass


@dataclass(frozen=True)
class HealthSettings:
    dead_after_s: int
    stuck_after_min: int
    loop_threshold: int  # 0 means loop detection is off
    schedule_grace_min: int


def effective(agent: Agent, workspace: Workspace) -> HealthSettings:
    """The agent's own values, falling back to the workspace defaults."""
    return HealthSettings(
        dead_after_s=agent.dead_after_s
        if agent.dead_after_s is not None
        else workspace.dead_after_s,
        stuck_after_min=agent.stuck_after_min
        if agent.stuck_after_min is not None
        else workspace.stuck_after_min,
        loop_threshold=agent.loop_threshold
        if agent.loop_threshold is not None
        else workspace.loop_threshold,
        schedule_grace_min=agent.schedule_grace_min,
    )


def _is_valid_cron(expression: str) -> bool:
    try:
        return croniter.is_valid(expression)
    except (ValueError, KeyError):
        return False


def _has_a_run(expression: str) -> bool:
    """croniter accepts impossible dates like 31 Feb, then fails on the first get_next."""
    try:
        croniter(expression, _PROBE_START).get_next(datetime)
    except CroniterError:
        return False
    return True


def check_schedule(expression: str) -> str:
    """The expression with whitespace collapsed. Only classic 5-field cron is accepted:
    croniter also takes seconds and years fields, and @-aliases, which we don't offer.
    Expressions that never fire (like 31 Feb) are refused too."""
    cleaned = " ".join(expression.split())
    if len(cleaned.split(" ")) != 5 or not _is_valid_cron(cleaned) or not _has_a_run(cleaned):
        raise InvalidSchedule(SCHEDULE_HINT)
    return cleaned


def next_due(expression: str, after: datetime) -> datetime:
    """The first cron time strictly after `after`."""
    return croniter(check_schedule(expression), after.astimezone(UTC)).get_next(datetime)


def next_runs(expression: str, after: datetime, count: int = 3) -> list[datetime]:
    times: list[datetime] = []
    for _ in range(count):
        after = next_due(expression, after)
        times.append(after)
    return times


def count_due(expression: str, start: datetime, end: datetime) -> int:
    """How many cron times fall in [start, end], at most MAX_CATCH_UP."""
    schedule = croniter(check_schedule(expression), start.astimezone(UTC))
    # get_prev then get_next lands on `start` itself when `start` is a cron time.
    schedule.get_prev(datetime)
    count = 0
    while count < MAX_CATCH_UP:
        due = schedule.get_next(datetime)
        if due > end:
            break
        if due >= start:
            count += 1
    return count
