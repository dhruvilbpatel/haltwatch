from datetime import UTC, datetime, timedelta, timezone

import pytest

from haltwatch_server.db.models import Agent, Workspace
from haltwatch_server.detection.settings import (
    MAX_CATCH_UP,
    SCHEDULE_HINT,
    HealthSettings,
    InvalidSchedule,
    check_schedule,
    count_due,
    effective,
    next_due,
    next_runs,
)


def utc(hour: int, minute: int = 0, day: int = 10) -> datetime:
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


def test_effective_uses_overrides_then_workspace_defaults() -> None:
    workspace = Workspace(dead_after_s=120, stuck_after_min=10, loop_threshold=5)
    agent = Agent(dead_after_s=None, stuck_after_min=30, loop_threshold=0, schedule_grace_min=7)
    assert effective(agent, workspace) == HealthSettings(
        dead_after_s=120, stuck_after_min=30, loop_threshold=0, schedule_grace_min=7
    )


@pytest.mark.parametrize("expression", ["0 * * * *", "*/15 9-17 * * 1-5", "  5  4 * * sun "])
def test_valid_schedules_are_normalised(expression: str) -> None:
    assert check_schedule(expression) == " ".join(expression.split())


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "* * * *",
        "0 0 * * * *",
        "61 * * * *",
        "@hourly",
        "every hour",
        "0 0 31 2 *",
        "0 0 30 2 *",
    ],
)
def test_invalid_schedules_raise_the_hint(expression: str) -> None:
    with pytest.raises(InvalidSchedule, match="5 fields"):
        check_schedule(expression)
    assert "0 * * * *" in SCHEDULE_HINT


def test_next_due_is_strictly_after_and_utc() -> None:
    assert next_due("0 * * * *", utc(10, 0)) == utc(11, 0)
    assert next_due("0 * * * *", utc(10, 1)) == utc(11, 0)
    result = next_due("30 9 * * *", utc(10, 0))
    assert result.utcoffset() == timedelta(0)


def test_next_due_converts_aware_input_to_utc() -> None:
    india = timezone(timedelta(hours=5, minutes=30))
    # 05:30 at +05:30 is 00:00 UTC, so the next hourly slot is 01:00 UTC.
    assert next_due("0 * * * *", datetime(2026, 10, 10, 5, 30, tzinfo=india)) == utc(1)


@pytest.mark.parametrize("expression", ["0 0 29 2 *", "0 0 1 * *"])
def test_leap_day_and_monthly_schedules_are_accepted(expression: str) -> None:
    assert check_schedule(expression) == expression


def test_next_runs_lists_three_times() -> None:
    assert next_runs("0 */6 * * *", utc(1)) == [utc(6), utc(12), utc(18)]


def test_count_due_counts_inclusive_slots() -> None:
    assert count_due("0 * * * *", utc(10), utc(13)) == 4  # 10, 11, 12, 13
    assert count_due("0 * * * *", utc(10, 30), utc(10, 45)) == 0
    assert count_due("* * * * *", utc(0), utc(23, 59, day=31)) == MAX_CATCH_UP
