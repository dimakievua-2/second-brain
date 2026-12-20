"""Merge our own agenda items with the events read from Google Calendar (pure, no I/O)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from secondbrain.modules.events.query import AgendaItem, ClashItem

if TYPE_CHECKING:  # values only: the events module never calls Google
    from secondbrain.modules.google.calendar import GoogleEvent


@dataclass(frozen=True)
class Merged:
    items: list[AgendaItem]
    more: int  # events of the range that are not shown
    more_unknown: bool  # Google had more than one page: there may be even more


def google_item(ev: GoogleEvent) -> AgendaItem:
    return AgendaItem(
        starts_at=ev.starts_at,
        ends_at=ev.ends_at,
        all_day=ev.all_day,
        title=ev.title,
        location=ev.location,
        organisation=None,
        prep_items=(),
        file_name=None,
        google_event_id=ev.id,
        from_google=True,
    )


def clashes(
    start: datetime,
    end: datetime,
    own: Sequence[ClashItem],
    google_events: Sequence[GoogleEvent],
) -> list[ClashItem]:
    """Planned things that overlap `[start, end)`: own timed events and busy timed Google events.

    The overlap is re-checked here (touching ends do not clash). A Google event that is the copy
    of one of our overlapping events (same id) is not reported twice. Sorted by start, own first.
    """
    mine = [c for c in own if c.starts_at < end and c.ends_at > start]
    own_ids = {gid for c in mine for gid in c.google_ids}
    theirs = [
        ClashItem(e.starts_at, e.ends_at, e.title)
        for e in google_events
        if e.busy
        and not e.all_day
        and e.id not in own_ids
        and e.starts_at < end
        and e.ends_at > start
    ]
    tagged = [(c, 0) for c in mine] + [(c, 1) for c in theirs]
    tagged.sort(key=lambda pair: (pair[0].starts_at, pair[1]))
    return [c for c, _ in tagged]


def _in_range(ev: GoogleEvent, start_utc: datetime, end_utc: datetime) -> bool:
    """The rule of `repo.list_agenda`: an event of the day before that ends at the start is out."""
    return ev.starts_at < end_utc and (ev.starts_at >= start_utc or ev.ends_at > start_utc)


def merge_agenda(
    own_items: Sequence[AgendaItem],
    own_total: int,
    google_events: Sequence[GoogleEvent],
    google_truncated: bool,
    own_ids: Collection[str],
    start_utc: datetime,
    end_utc: datetime,
    limit: int,
) -> Merged:
    """Own + Google, sorted by start (own first at the same start), cut to `limit`.

    Google items whose id is in `own_ids` (our events' Google copies) or that fall outside the
    range are dropped. The sort is stable: own keep their SQL order, Google keeps Google's order.
    `own_items` are the first `limit` own events, which is enough: the merged first `limit` can
    only contain own events from those.
    """
    theirs = [
        google_item(e)
        for e in google_events
        if e.id not in own_ids and _in_range(e, start_utc, end_utc)
    ]
    tagged = [(i, 0) for i in own_items] + [(i, 1) for i in theirs]
    tagged.sort(key=lambda pair: (pair[0].starts_at, pair[1]))
    shown = tagged[:limit]
    own_shown = sum(1 for _, source in shown if source == 0)
    google_shown = len(shown) - own_shown
    more = (own_total - own_shown) + (len(theirs) - google_shown)
    return Merged([i for i, _ in shown], more, google_truncated)
