"""Storage for events and reminders. Text is read here and never logged (ids and counts only)."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Text, and_, cast, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import (
    Capture,
    Document,
    Event,
    EventDocument,
    Job,
    MessageDocument,
    PrepItem,
    Reminder,
)
from secondbrain.db.models.event import PREP_TEXT_MAX
from secondbrain.modules.events.plan import PlannedReminder, plan_reminders
from secondbrain.modules.events.query import AgendaItem, ClashItem
from secondbrain.modules.events.texts import UNTITLED
from secondbrain.modules.jobs.store import enqueue

logger = logging.getLogger(__name__)

KIND = "send_reminder"
PUSH_KIND = "calendar_push"
AUTH_ERROR = "PermanentJobError: google_auth"  # job.last_error of a push that needs a new sign-in
AUTH_NOTICE_EVERY = timedelta(hours=24)


def _text(value: Any) -> str | None:  # noqa: ANN401
    """A stripped non-empty string, else None (the stored extraction is read tolerantly)."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _prep_texts(value: Any) -> list[str]:  # noqa: ANN401
    if not isinstance(value, list):
        return []
    items = (_text(v) for v in value)
    return [i[:PREP_TEXT_MAX] for i in items if i]


def save_from_capture(
    session: Session,
    capture_id: uuid.UUID,
    timezone: str,
    now: datetime,
    *,
    calendar_push: bool = False,
) -> list[PlannedReminder] | None:
    """Write the event of a confirmed capture, its prep items, document link, reminders and jobs.

    Runs in the caller's transaction (no commit); an error propagates so the caller rolls back.
    Idempotent: when the capture already has an event nothing changes, and its scheduled
    reminders are returned. `None` = no event (the capture has no start).
    """
    cap = session.get(Capture, capture_id)
    if cap is None or cap.starts_at is None:
        logger.warning("capture %s: no start, no event", capture_id)
        return None
    ext = cap.extraction if isinstance(cap.extraction, dict) else {}
    event_id = session.scalar(
        pg_insert(Event)
        .values(
            capture_id=cap.id,
            user_id=cap.user_id,
            title=_text(ext.get("title")) or UNTITLED,
            starts_at=cap.starts_at,
            ends_at=cap.ends_at,
            all_day=cap.all_day,
            location=_text(ext.get("location")),
            organisation=_text(ext.get("organisation")),
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=["capture_id"])
        .returning(Event.id)
    )
    if event_id is None:
        existing = session.scalars(
            select(Reminder)
            .join(Event, Event.id == Reminder.event_id)
            .where(Event.capture_id == cap.id, Reminder.status == "scheduled")
            .order_by(Reminder.remind_at)
        ).all()
        return [PlannedReminder(r.kind, r.remind_at) for r in existing]

    for order, item in enumerate(_prep_texts(ext.get("prep_items"))):
        session.add(
            PrepItem(event_id=event_id, text=item, sort_order=order, created_at=now, updated_at=now)
        )
    doc_ids = session.scalars(
        select(MessageDocument.document_id)
        .join(Document, Document.id == MessageDocument.document_id)
        .where(MessageDocument.message_id == cap.message_id, Document.deleted_at.is_(None))
    ).all()
    for doc_id in doc_ids:
        session.add(EventDocument(event_id=event_id, document_id=doc_id, role="source"))

    planned = plan_reminders(cap.starts_at, cap.all_day, timezone, now)
    for p in planned:
        row = Reminder(
            event_id=event_id, remind_at=p.remind_at, kind=p.kind, created_at=now, updated_at=now
        )
        session.add(row)
        session.flush()
        enqueue(session, KIND, {"reminder_id": str(row.id)}, run_after=p.remind_at)
    if calendar_push:
        enqueue(session, PUSH_KIND, {"event_id": str(event_id)})
    session.flush()
    logger.info("capture %s: event %s saved, %d reminder(s)", cap.id, event_id, len(planned))
    return planned


# ---- agenda (read-only) ----------------------------------------------------------------------

AGENDA_LIMIT = 15
CLASH_DEFAULT_DURATION = timedelta(minutes=60)  # an own event without an end (as the Google push)


def _overlap(user_id: uuid.UUID, start_utc: datetime, end_utc: datetime) -> Any:  # noqa: ANN401
    """The agenda predicate: confirmed, not deleted, overlapping `[start_utc, end_utc)`."""
    return and_(
        Event.user_id == user_id,
        Event.status == "confirmed",
        Event.deleted_at.is_(None),
        Event.starts_at < end_utc,
        or_(
            Event.starts_at >= start_utc, func.coalesce(Event.ends_at, Event.starts_at) > start_utc
        ),
    )


def own_google_ids(
    session: Session, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime
) -> set[str]:
    """Every id a Google copy of our events of the range can have, no limit (agenda de-duplication).

    Per event: its `google_event_id` (when set) and its own id as hex (the id our push uses, so the
    copy is recognised even before the push result was stored).
    """
    ids: set[str] = set()
    for event_id, google_id in session.execute(
        select(Event.id, Event.google_event_id).where(_overlap(user_id, start_utc, end_utc))
    ):
        ids.add(event_id.hex)
        if google_id:
            ids.add(google_id)
    return ids


def timed_overlaps(
    session: Session, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime
) -> list[ClashItem]:
    """Confirmed timed events that overlap `[start_utc, end_utc)`, by start. Touching ends do not.

    An event without an end lasts 60 absolute minutes (the rule of the Google push).
    """
    end_col = func.coalesce(Event.ends_at, Event.starts_at + CLASH_DEFAULT_DURATION)
    rows = session.execute(
        select(Event.id, Event.google_event_id, Event.title, Event.starts_at, end_col)
        .where(
            Event.user_id == user_id,
            Event.status == "confirmed",
            Event.deleted_at.is_(None),
            Event.all_day.is_(False),
            Event.starts_at < end_utc,
            end_col > start_utc,
        )
        .order_by(Event.starts_at, Event.id)
    )
    return [
        ClashItem(
            starts_at=starts,
            ends_at=ends,
            title=title,
            google_ids=frozenset({event_id.hex, *([google_id] if google_id else [])}),
        )
        for event_id, google_id, title, starts, ends in rows
    ]


def list_agenda(
    session: Session,
    user_id: uuid.UUID,
    start_utc: datetime,
    end_utc: datetime,
    limit: int = AGENDA_LIMIT,
) -> tuple[list[AgendaItem], int]:
    """Confirmed events overlapping `[start_utc, end_utc)`, first `limit`, and the total count.

    An event without an end counts as a point at its start; one that ends exactly at the start of
    the range is out. All-day events fall out of the same test (start = local midnight).
    """
    overlap = _overlap(user_id, start_utc, end_utc)
    total = session.scalar(select(func.count()).select_from(Event).where(overlap)) or 0
    events = session.scalars(
        select(Event).where(overlap).order_by(Event.starts_at, Event.id).limit(limit)
    ).all()
    if not events:
        return [], total
    ids = [e.id for e in events]
    prep: dict[uuid.UUID, list[str]] = {}
    for event_id, text in session.execute(
        select(PrepItem.event_id, PrepItem.text)
        .where(PrepItem.event_id.in_(ids), PrepItem.done.is_(False))
        .order_by(PrepItem.sort_order)
    ):
        prep.setdefault(event_id, []).append(text)
    files: dict[uuid.UUID, str] = {}
    for event_id, name in session.execute(
        select(EventDocument.event_id, Document.original_filename)
        .join(Document, Document.id == EventDocument.document_id)
        .where(EventDocument.event_id.in_(ids), Document.deleted_at.is_(None))
        .order_by(EventDocument.created_at, Document.id)
    ):
        if name and event_id not in files:
            files[event_id] = name
    items = [
        AgendaItem(
            starts_at=e.starts_at,
            ends_at=e.ends_at,
            all_day=e.all_day,
            title=e.title,
            location=e.location,
            organisation=e.organisation,
            prep_items=tuple(prep.get(e.id, [])),
            file_name=files.get(e.id),
            google_event_id=e.google_event_id,
        )
        for e in events
    ]
    return items, total


# ---- sending ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReminderView:
    reminder_id: uuid.UUID
    status: str
    kind: str
    remind_at: datetime
    event_status: str
    event_deleted: bool
    message_id: uuid.UUID  # the capture's message: where the reply goes
    starts_at: datetime
    ends_at: datetime | None
    all_day: bool
    title: str
    location: str | None
    organisation: str | None
    prep_items: tuple[str, ...]  # not done yet, in order
    file_name: str | None


class SqlEventRepo:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._sf = factory

    def load(self, reminder_id: uuid.UUID) -> ReminderView | None:
        with self._sf() as s:
            row = s.execute(
                select(Reminder, Event, Capture.message_id)
                .join(Event, Event.id == Reminder.event_id)
                .join(Capture, Capture.id == Event.capture_id)
                .where(Reminder.id == reminder_id)
            ).first()
            if row is None:
                return None
            rem, ev, message_id = row
            items = s.scalars(
                select(PrepItem.text)
                .where(PrepItem.event_id == ev.id, PrepItem.done.is_(False))
                .order_by(PrepItem.sort_order)
            ).all()
            file_name = s.scalar(
                select(Document.original_filename)
                .join(EventDocument, EventDocument.document_id == Document.id)
                .where(EventDocument.event_id == ev.id, Document.deleted_at.is_(None))
                .order_by(EventDocument.created_at, Document.id)
                .limit(1)
            )
            return ReminderView(
                reminder_id=rem.id,
                status=rem.status,
                kind=rem.kind,
                remind_at=rem.remind_at,
                event_status=ev.status,
                event_deleted=ev.deleted_at is not None,
                message_id=message_id,
                starts_at=ev.starts_at,
                ends_at=ev.ends_at,
                all_day=ev.all_day,
                title=ev.title,
                location=ev.location,
                organisation=ev.organisation,
                prep_items=tuple(items),
                file_name=file_name,
            )

    def claim(self, reminder_id: uuid.UUID, to: str, now: datetime) -> bool:
        """`scheduled` -> `to` (conditional); True when this call changed the row."""
        with self._sf.begin() as s:
            res = s.execute(
                update(Reminder)
                .where(Reminder.id == reminder_id, Reminder.status == "scheduled")
                .values(
                    status=to,
                    updated_at=now,
                    sent_at=now if to in ("sent", "late") else None,
                )
            )
            return res.rowcount == 1


# ---- backfill --------------------------------------------------------------------------------


@dataclass(frozen=True)
class BackfillCapture:
    id: uuid.UUID
    starts_at: datetime | None
    all_day: bool


class SqlBackfillRepo:
    def __init__(self, factory: sessionmaker[Session], timezone: str) -> None:
        self._sf = factory
        self._tz = timezone

    def captures_without_event(self) -> list[BackfillCapture]:
        with self._sf() as s:
            rows = s.execute(
                select(Capture.id, Capture.starts_at, Capture.all_day)
                .where(
                    Capture.status == "confirmed",
                    Capture.deleted_at.is_(None),
                    ~exists().where(Event.capture_id == Capture.id),
                )
                .order_by(Capture.created_at, Capture.id)
            ).all()
            return [BackfillCapture(*r) for r in rows]

    def save(self, capture_id: uuid.UUID, now: datetime) -> list[PlannedReminder] | None:
        with self._sf.begin() as s:
            return save_from_capture(s, capture_id, self._tz, now)


# ---- Google Calendar push ---------------------------------------------------------------------


@dataclass(frozen=True)
class PushView:
    event_id: uuid.UUID
    status: str
    deleted: bool
    message_id: uuid.UUID  # the capture's message: where the auth notice goes
    starts_at: datetime
    ends_at: datetime | None
    all_day: bool
    title: str
    location: str | None
    organisation: str | None
    prep_items: tuple[str, ...]  # not done yet, in order
    file_name: str | None
    google_event_id: str | None


class SqlPushRepo:
    """Event data for the Calendar push and the ids that come back. Text is never logged."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._sf = factory

    def load(self, event_id: uuid.UUID) -> PushView | None:
        with self._sf() as s:
            row = s.execute(
                select(Event, Capture.message_id)
                .join(Capture, Capture.id == Event.capture_id)
                .where(Event.id == event_id)
            ).first()
            if row is None:
                return None
            ev, message_id = row
            items = s.scalars(
                select(PrepItem.text)
                .where(PrepItem.event_id == ev.id, PrepItem.done.is_(False))
                .order_by(PrepItem.sort_order)
            ).all()
            file_name = s.scalar(
                select(Document.original_filename)
                .join(EventDocument, EventDocument.document_id == Document.id)
                .where(EventDocument.event_id == ev.id, Document.deleted_at.is_(None))
                .order_by(EventDocument.created_at, Document.id)
                .limit(1)
            )
            return PushView(
                event_id=ev.id,
                status=ev.status,
                deleted=ev.deleted_at is not None,
                message_id=message_id,
                starts_at=ev.starts_at,
                ends_at=ev.ends_at,
                all_day=ev.all_day,
                title=ev.title,
                location=ev.location,
                organisation=ev.organisation,
                prep_items=tuple(items),
                file_name=file_name,
                google_event_id=ev.google_event_id,
            )

    def mark_synced(
        self,
        event_id: uuid.UUID,
        calendar_id: str,
        google_event_id: str,
        etag: str | None,
        now: datetime,
    ) -> None:
        with self._sf.begin() as s:
            s.execute(
                update(Event)
                .where(Event.id == event_id)
                .values(
                    google_calendar_id=calendar_id,
                    google_event_id=google_event_id,
                    google_etag=etag,
                    google_synced_at=now,
                    updated_at=now,
                )
            )

    def auth_notice_due(self, now: datetime) -> bool:
        """True unless a push already failed for a lost sign-in within the last 24 h."""
        with self._sf() as s:
            recent = s.scalar(
                select(
                    exists().where(
                        Job.kind == PUSH_KIND,
                        Job.status == "failed",
                        Job.last_error == AUTH_ERROR,
                        Job.updated_at > now - AUTH_NOTICE_EVERY,
                    )
                )
            )
            return not recent

    # -- backfill --

    def _backfill_ids(self, s: Session, now: datetime) -> list[uuid.UUID]:
        open_job = exists().where(
            Job.kind == PUSH_KIND,
            Job.status.in_(("pending", "running")),
            Job.payload["event_id"].astext == cast(Event.id, Text),
        )
        return list(
            s.scalars(
                select(Event.id)
                .where(
                    Event.status == "confirmed",
                    Event.deleted_at.is_(None),
                    Event.starts_at > now,
                    Event.google_event_id.is_(None),
                    ~open_job,
                )
                .order_by(Event.starts_at, Event.id)
            )
        )

    def count_backfill(self, now: datetime) -> int:
        with self._sf() as s:
            return len(self._backfill_ids(s, now))

    def enqueue_backfill(self, now: datetime) -> int:
        with self._sf.begin() as s:
            ids = self._backfill_ids(s, now)
            for event_id in ids:
                enqueue(s, PUSH_KIND, {"event_id": str(event_id)})
            return len(ids)
