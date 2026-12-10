"""Date resolver: turns the model's date parts into a start/end. Pure Python, no guessing.

Anything unclear (missing, contradictory, non-existent or ambiguous local time) gives
`NeedsQuestion`; the caller asks the owner instead of picking a date.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from secondbrain.modules.ai.schema import When

_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT_DURATION_MIN = 60


@dataclass(frozen=True)
class ResolvedWhen:
    all_day: bool
    local_start: datetime | date
    local_end: datetime | date
    start_utc: datetime | None  # None for all-day
    end_utc: datetime | None


@dataclass(frozen=True)
class NeedsQuestion:
    reason: str  # short code, never message text


def _parse_time(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


def _local_to_utc(naive: datetime, zone: ZoneInfo) -> datetime | None:
    """UTC instant of a local wall time, or None if it does not exist or is ambiguous."""
    first = naive.replace(tzinfo=zone, fold=0)
    second = naive.replace(tzinfo=zone, fold=1)
    if first.utcoffset() != second.utcoffset():
        # Offsets differ: either the clock repeats (ambiguous) or the time was skipped.
        return None
    utc = first.astimezone(UTC)
    if utc.astimezone(zone).replace(tzinfo=None) != naive:
        return None
    return utc


def _date_from_parts(when: When, today: date) -> date | NeedsQuestion:
    if when.day is not None and when.month is not None:
        if when.year is not None:
            try:
                found = date(when.year, when.month, when.day)
            except ValueError:
                return NeedsQuestion("invalid_date")
        else:
            found = None
            latest = today + timedelta(days=366)
            for year in (today.year, today.year + 1):
                try:
                    candidate = date(year, when.month, when.day)
                except ValueError:
                    continue
                if today <= candidate <= latest:
                    found = candidate
                    break
            if found is None:
                return NeedsQuestion("invalid_or_distant_date")
        if when.weekday is not None and _WEEKDAYS[found.weekday()] != when.weekday.value:
            return NeedsQuestion("weekday_mismatch")
        return found
    if when.day is not None or when.month is not None or when.year is not None:
        return NeedsQuestion("incomplete_date")
    if when.day_offset is not None:
        return today + timedelta(days=when.day_offset)
    if when.weekday is not None:
        target = _WEEKDAYS.index(when.weekday.value)
        ahead = (target - today.weekday()) % 7 or 7  # strictly after today
        return today + timedelta(days=ahead + 7 * (when.week_offset or 0))
    return NeedsQuestion("no_date")


def resolve(
    when: When,
    now: datetime,
    tz: str = "Europe/Berlin",
    duration_min: int | None = None,
) -> ResolvedWhen | NeedsQuestion:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    if when.day_offset is not None and (
        when.weekday is not None or when.day is not None or when.month is not None
    ):
        return NeedsQuestion("conflicting_parts")
    day = _date_from_parts(when, today)
    if isinstance(day, NeedsQuestion):
        return day

    if when.time is None:
        return ResolvedWhen(True, day, day, None, None)

    start_local = datetime.combine(day, _parse_time(when.time))
    start_utc = _local_to_utc(start_local, zone)
    if start_utc is None:
        return NeedsQuestion("dst_time")

    if when.end_time is not None:
        end_local = datetime.combine(day, _parse_time(when.end_time))
        if end_local == start_local:
            return NeedsQuestion("empty_duration")
        if end_local < start_local:
            end_local += timedelta(days=1)
        end_utc = _local_to_utc(end_local, zone)
        if end_utc is None:
            return NeedsQuestion("dst_time")
    else:
        end_utc = start_utc + timedelta(minutes=duration_min or DEFAULT_DURATION_MIN)
        end_local = end_utc.astimezone(zone).replace(tzinfo=None)
    return ResolvedWhen(False, start_local, end_local, start_utc, end_utc)
