"""Fixed English texts for reminders, built from Python values only (24 h, English names)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from secondbrain.modules.events.plan import EVENING_BEFORE, PlannedReminder

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
FILE_NAME_MAX = 40
UNTITLED = "(untitled)"

SAVED = "Saved ✓"
SAVED_NO_REMINDERS = "Saved ✓ No reminders (too soon)."


def _one_line(value: str) -> str:
    return " ".join(value.split())


def card_line(planned: Sequence[PlannedReminder], timezone: str) -> str:
    """`Reminders: Mon 18:00, Tue 08:00` (or `none`) for the draft card."""
    if not planned:
        return "Reminders: none"
    zone = ZoneInfo(timezone)
    parts = []
    for p in planned:
        t = p.remind_at.astimezone(zone)
        parts.append(f"{WEEKDAYS[t.weekday()]} {t:%H:%M}")
    return "Reminders: " + ", ".join(parts)


def saved_reply(planned: Sequence[PlannedReminder] | None, timezone: str) -> str:
    """The reply to a yes. `None` = no event was written (no start)."""
    if planned is None:
        return SAVED
    if not planned:
        return SAVED_NO_REMINDERS
    zone = ZoneInfo(timezone)
    parts = []
    for p in planned:
        t = p.remind_at.astimezone(zone)
        parts.append(f"{WEEKDAYS[t.weekday()]} {t.day} {MONTHS[t.month - 1]} {t:%H:%M}")
    return f"{SAVED} Reminders: " + ", ".join(parts) + "."


def reminder_text(
    *,
    kind: str,
    starts_at: datetime,
    ends_at: datetime | None,
    all_day: bool,
    title: str,
    location: str | None,
    organisation: str | None,
    prep_items: Sequence[str],
    file_name: str | None,
    timezone: str,
) -> str:
    """The message of one reminder: what, then `Bring:`, then `File:` (each on its own line)."""
    zone = ZoneInfo(timezone)
    start = starts_at.astimezone(zone)
    what = _one_line(title) or UNTITLED
    place = next((_one_line(v) for v in (location, organisation) if v and v.strip()), None)
    if place:
        what = f"{what} · {place}"
    evening = kind == EVENING_BEFORE
    if all_day:
        head = f"{'Tomorrow' if evening else 'Today'} (all day): {what}"
    else:
        span = f"{start:%H:%M}"
        if ends_at is not None:
            end = ends_at.astimezone(zone)
            if end.date() == start.date() and end > start:
                span += f"–{end:%H:%M}"
        head = f"Tomorrow {span} {what}" if evening else f"In 2 hours, {start:%H:%M}: {what}"
    lines = [head]
    items = [_one_line(i) for i in prep_items if i and i.strip()]
    if items:
        lines.append("Bring: " + ", ".join(items))
    if file_name and file_name.strip():
        lines.append(f"File: {_one_line(file_name)[:FILE_NAME_MAX]}")
    return "\n".join(lines)
