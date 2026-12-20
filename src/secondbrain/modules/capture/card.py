"""The draft card and every fixed bot text (English, built by Python, never by the model).

Dates are formatted here from the resolver's result: English abbreviations (no locale), 24 h.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from zoneinfo import ZoneInfo

from secondbrain.modules.ai.schema import Extraction
from secondbrain.modules.ai.when import ResolvedWhen
from secondbrain.modules.events import texts as events_texts
from secondbrain.modules.events.plan import PlannedReminder
from secondbrain.modules.events.query import ClashItem

REPLY_READING = "Got it, reading…"
REPLY_ACK = "Got it ✓"
REPLY_SAVED = "Saved ✓"  # the base; `events.texts.saved_reply` adds the reminder times
REPLY_DROPPED = "Dropped."
REPLY_NO_DRAFT = "There is no open draft."
REPLY_QUESTION_OPEN_DRAFT = (
    "Please answer the open card first (yes / no / a correction), then ask again."
)
REPLY_NOTED = "Noted."
REPLY_CLOSED = "That draft was already closed, so nothing changed."
REPLY_FAILED = "Sorry, I could not read that. Please send it again."
QUESTION_WHEN = "When is it? For example: Tue 10:00."
FOOTER = "Reply yes, no, or a correction."

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

_UNTITLED = "(untitled)"
FILE_NAME_MAX = 40


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _day(d: date | datetime) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def format_when(resolved: ResolvedWhen) -> str:
    if resolved.all_day:
        return f"{_day(resolved.local_start)} (all day)"
    start, end = resolved.local_start, resolved.local_end
    assert isinstance(start, datetime) and isinstance(end, datetime)
    if start.date() == end.date():
        return f"{_day(start)}, {start:%H:%M}–{end:%H:%M}"
    return f"{_day(start)}, {start:%H:%M} – {_day(end)}, {end:%H:%M}"


CLASH_SHOWN = 2
CLASH_TITLE_MAX = 40


def _clash_one(item: ClashItem, zone: ZoneInfo) -> str:
    start, end = item.starts_at.astimezone(zone), item.ends_at.astimezone(zone)
    head = f"{_day(start)} {start:%H:%M}"
    span = (
        f"{head}–{end:%H:%M}" if end.date() == start.date() else f"{head} – {_day(end)} {end:%H:%M}"
    )
    title = _one_line(item.title)[:CLASH_TITLE_MAX].rstrip() or _UNTITLED
    return f"{span} {title}"


def clash_line(clashes: Sequence[ClashItem], timezone: str) -> str | None:
    """`Clash: Tue 22 Dec 10:00–11:00 Dentist; … (+1 more)`; the items arrive sorted by start."""
    if not clashes:
        return None
    zone = ZoneInfo(timezone)
    shown = "; ".join(_clash_one(c, zone) for c in clashes[:CLASH_SHOWN])
    extra = len(clashes) - CLASH_SHOWN
    return f"Clash: {shown}" + (f" (+{extra} more)" if extra > 0 else "")


def render_card(
    extraction: Extraction,
    resolved: ResolvedWhen | None,
    needs: str | None,
    *,
    updated: bool = False,
    superseded_title: str | None = None,
    was_superseded: bool = False,
    file_name: str | None = None,
    reminders: Sequence[PlannedReminder] | None = None,
    timezone: str = "Europe/Berlin",
    clash: Sequence[ClashItem] = (),
) -> str:
    """The card text. `needs` set (or no `resolved`) replaces the When line by the one question."""
    uncertain = set(extraction.uncertain_fields)

    def mark(line: str, *names: str) -> str:
        return line + " (?)" if uncertain.intersection(names) else line

    title = _one_line(extraction.title) if extraction.title else ""
    head = "Draft (updated): " if updated else "Draft: "
    lines = [mark(head + (title or _UNTITLED), "title")]
    if needs is not None or resolved is None:
        lines.append(QUESTION_WHEN)
    else:
        lines.append(mark(f"When: {format_when(resolved)}", "when"))
        warning = clash_line(clash, timezone)
        if warning:
            lines.append(warning)
    if extraction.location:
        lines.append(mark(f"Where: {_one_line(extraction.location)}", "location"))
    items = [_one_line(i) for i in extraction.prep_items if i and i.strip()]
    if items:
        lines.append(mark(f"Bring: {', '.join(items)}", "prep_items"))
    if file_name and file_name.strip():
        lines.append(f"File: {_one_line(file_name)[:FILE_NAME_MAX]}")
    if reminders is not None and needs is None and resolved is not None:
        lines.append(events_texts.card_line(reminders, timezone))
    lines.append(FOOTER)
    if was_superseded:
        if superseded_title:
            lines.append(f"The open draft '{_one_line(superseded_title)}' was dropped.")
        else:
            lines.append("The open draft was dropped.")
    return "\n".join(lines)
