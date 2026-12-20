"""Fixed English texts for reminders, built from Python values only (24 h, English names)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from zoneinfo import ZoneInfo

from secondbrain.modules.events.plan import EVENING_BEFORE, PlannedReminder
from secondbrain.modules.events.query import MONTHS, WEEKDAYS, AgendaItem, Range, day_label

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


GOOGLE_NOTE = " Adding to Google Calendar."


def saved_reply(
    planned: Sequence[PlannedReminder] | None, timezone: str, google: bool = False
) -> str:
    """The reply to a yes. `None` = no event was written (no start). `google` = a push is queued."""
    if planned is None:
        return SAVED
    note = GOOGLE_NOTE if google else ""
    if not planned:
        return SAVED_NO_REMINDERS + note
    zone = ZoneInfo(timezone)
    parts = []
    for p in planned:
        t = p.remind_at.astimezone(zone)
        parts.append(f"{WEEKDAYS[t.weekday()]} {t.day} {MONTHS[t.month - 1]} {t:%H:%M}")
    return f"{SAVED} Reminders: " + ", ".join(parts) + "." + note


def _agenda_when(item: AgendaItem, zone: ZoneInfo) -> str:
    start = item.starts_at.astimezone(zone)
    if item.all_day:
        return f"{day_label(start.date())} (all day)"
    head = f"{day_label(start.date())} {start:%H:%M}"
    if item.ends_at is not None:
        end = item.ends_at.astimezone(zone)
        if end > start:
            if end.date() == start.date():
                return f"{head}–{end:%H:%M}"
            return f"{head} – {day_label(end.date())} {end:%H:%M}"
    return head


GOOGLE_SUFFIX = " (Google)"
GOOGLE_FAILED_NOTE = "(Google Calendar not reachable — showing saved events only.)"


def agenda_text(
    rng: Range,
    items: Sequence[AgendaItem],
    more: int,
    timezone: str,
    *,
    google_failed: bool = False,
    more_unknown: bool = False,
) -> str:
    """The answer to "what's planned": a header, then one block per event (Python values only).

    `google_failed` adds a last line; `more_unknown` (Google had a second page) turns the last
    line into `…and more.`. The defaults give the text of an agenda without Google.
    """
    note = [GOOGLE_FAILED_NOTE] if google_failed else []
    if not items and not more_unknown:
        return "\n".join([f"Nothing planned {rng.phrase}.", *note])
    zone = ZoneInfo(timezone)
    lines = [f"{rng.label}:"]
    for item in items:
        what = _one_line(item.title) or UNTITLED
        place = next(
            (_one_line(v) for v in (item.location, item.organisation) if v and v.strip()), None
        )
        if place:
            what = f"{what} · {place}"
        if item.from_google:
            what += GOOGLE_SUFFIX
        lines.append(f"{_agenda_when(item, zone)} {what}")
        things = [_one_line(i) for i in item.prep_items if i and i.strip()]
        if things:
            lines.append("  Bring: " + ", ".join(things))
        if item.file_name and item.file_name.strip():
            lines.append(f"  File: {_one_line(item.file_name)[:FILE_NAME_MAX]}")
    if more_unknown:
        lines.append("…and more.")
    elif more > 0:
        lines.append(f"…and {more} more.")
    return "\n".join([*lines, *note])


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
