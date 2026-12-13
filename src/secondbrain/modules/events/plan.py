"""When to remind (pure: no I/O, the clock is an argument).

Timed event: `evening_before` = 18:00 local the day before, `before` = start - 2 h (dropped when it
falls before 07:00 local). All-day: 18:00 the day before and 08:00 on the day. Times that are
already past are not planned.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

EVENING_BEFORE = "evening_before"
BEFORE = "before"

EVENING_AT = dtime(18, 0)
ALL_DAY_AT = dtime(8, 0)
EARLIEST_BEFORE = dtime(7, 0)
LEAD = timedelta(hours=2)


@dataclass(frozen=True)
class PlannedReminder:
    kind: str
    remind_at: datetime  # UTC


def _minute(value: datetime) -> datetime:
    return value.replace(second=0, microsecond=0)


def plan_reminders(
    starts_at: datetime, all_day: bool, timezone: str, now: datetime
) -> list[PlannedReminder]:
    """The reminders to create for an event, earliest first. `starts_at` is UTC."""
    zone = ZoneInfo(timezone)
    local_day = starts_at.astimezone(zone).date()
    evening: datetime | None = datetime.combine(
        local_day - timedelta(days=1), EVENING_AT, tzinfo=zone
    ).astimezone(UTC)
    before: datetime | None
    if all_day:
        before = datetime.combine(local_day, ALL_DAY_AT, tzinfo=zone).astimezone(UTC)
    else:
        before = (starts_at - LEAD).astimezone(UTC)
        if before.astimezone(zone).time() < EARLIEST_BEFORE:
            before = None
        elif evening is not None and _minute(before) <= _minute(evening):
            evening = None  # the 2 h reminder already covers it
    plans = [
        PlannedReminder(kind, at)
        for kind, at in ((EVENING_BEFORE, evening), (BEFORE, before))
        if at is not None and at > now
    ]
    return sorted(plans, key=lambda p: p.remind_at)
