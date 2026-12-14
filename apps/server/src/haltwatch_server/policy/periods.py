"""Budget periods: days and months in the workspace's time zone, returned in UTC."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

Period = Literal["day", "month"]


def _local_midnight(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(UTC)


def period_bounds(period: Period, time_zone: str, at: datetime) -> tuple[datetime, datetime]:
    """The period containing `at`: start inclusive, end exclusive, both in UTC."""
    zone = ZoneInfo(time_zone)
    local = at.astimezone(zone).date()
    if period == "day":
        return _local_midnight(local, zone), _local_midnight(local + timedelta(days=1), zone)
    first = local.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return _local_midnight(first, zone), _local_midnight(following, zone)
