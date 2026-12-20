"""The range of a question like "What's planned next week?" (pure Python, no model, no DB).

The model only copies the date words into `When`; this module turns them into a local date range
`[start, end)` and the labels of the reply. All arithmetic is on local dates; UTC bounds are made at
the very end (never add a `timedelta` to an aware datetime: DST).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from secondbrain.modules.ai.schema import When
from secondbrain.modules.ai.when import ResolvedWhen, resolve

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
MAX_DAYS = 31
DEFAULT_DAYS = 7


@dataclass(frozen=True)
class Range:
    """Local dates, `end` exclusive. `label` heads the answer, `phrase` fits "Nothing planned …"."""

    start: date
    end: date
    label: str
    phrase: str


@dataclass(frozen=True)
class AgendaItem:
    """One event of the answer (values only, read by `events.repo.list_agenda`)."""

    starts_at: datetime
    ends_at: datetime | None
    all_day: bool
    title: str
    location: str | None
    organisation: str | None
    prep_items: tuple[str, ...]
    file_name: str | None
    google_event_id: str | None = None  # own events: the id of their Google copy, if pushed
    from_google: bool = False  # True = read from Google Calendar, not saved by us


@dataclass(frozen=True)
class ClashItem:
    """Something planned that overlaps a draft (values only; `title` is not logged)."""

    starts_at: datetime
    ends_at: datetime
    title: str
    # Our own events: the ids a Google copy can have (`google_event_id` and the event id as hex).
    google_ids: frozenset[str] = frozenset()


def day_label(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def _span(start: date, end_exclusive: date) -> str:
    last = end_exclusive - timedelta(days=1)
    if (start.month, start.year) == (last.month, last.year):
        return f"{start.day}–{last.day} {MONTHS[last.month - 1]}"
    return f"{start.day} {MONTHS[start.month - 1]}–{last.day} {MONTHS[last.month - 1]}"


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


def _capped(r: Range) -> Range:
    limit = r.start + timedelta(days=MAX_DAYS)
    if r.end > limit:
        return Range(r.start, limit, r.label, r.phrase)
    return r


def _month_range(when: When, today: date) -> Range:
    month = when.month
    assert month is not None
    if when.year is not None:
        year = when.year
    else:
        year = today.year if month >= today.month else today.year + 1
    first = date(year, month, 1)
    end = date(year + (month == 12), month % 12 + 1, 1)
    start = today if first <= today < end else first
    name = MONTH_NAMES[month - 1]
    if year != today.year:
        name = f"{name} {year}"
    return Range(start, end, name, f"in {name}")


def _day_range(d: date, today: date) -> Range:
    if d == today:
        label, phrase = f"Today, {day_label(d)}", f"today, {day_label(d)}"
    elif d == today + timedelta(days=1):
        label, phrase = f"Tomorrow, {day_label(d)}", f"tomorrow, {day_label(d)}"
    else:
        label, phrase = day_label(d), f"on {day_label(d)}"
    return Range(d, d + timedelta(days=1), label, phrase)


def _week_range(offset: int, today: date) -> Range:
    monday = today - timedelta(days=today.weekday()) + timedelta(days=7 * offset)
    end = monday + timedelta(days=7)
    if offset == 0:
        last = day_label(end - timedelta(days=1))
        label = f"This week (until {last})"
        return Range(today, end, label, _lower_first(label))
    label = (
        f"Next week ({_span(monday, end)})"
        if offset == 1
        else f"In {offset} weeks ({_span(monday, end)})"
    )
    return Range(monday, end, label, _lower_first(label))


def _default_range(today: date) -> Range:
    end = today + timedelta(days=DEFAULT_DAYS)
    span = _span(today, end)
    return Range(today, end, f"Next 7 days ({span})", f"in the next 7 days ({span})")


def question_range(when: When, now: datetime, tz: str = "Europe/Berlin") -> Range:
    """The local date range a question asks about; time parts are ignored."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    today = now.astimezone(ZoneInfo(tz)).date()
    if when.month is not None and when.day is None:
        return _capped(_month_range(when, today))
    if when.day_offset is not None or when.weekday is not None or when.day is not None:
        found = resolve(when.model_copy(update={"time": None, "end_time": None}), now, tz)
        if isinstance(found, ResolvedWhen):
            day = found.local_start
            assert isinstance(day, date) and not isinstance(day, datetime)
            return _capped(_day_range(day, today))
        return _default_range(today)
    if when.week_offset is not None and when.year is None:
        return _capped(_week_range(when.week_offset, today))
    return _default_range(today)


def bounds_utc(r: Range, tz: str = "Europe/Berlin") -> tuple[datetime, datetime]:
    """UTC instants of the local midnights that start and end the range."""
    zone = ZoneInfo(tz)
    return (
        datetime.combine(r.start, time.min, tzinfo=zone).astimezone(UTC),
        datetime.combine(r.end, time.min, tzinfo=zone).astimezone(UTC),
    )
