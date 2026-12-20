"""Storage for the capture flow: a transaction Protocol (faked in unit tests) and the SQL version.

Every state change is conditional (`WHERE status = … [AND revision = …]`) and returns whether it
applied, so a yes that races a correction can never overwrite it. Message text is read here and
never logged.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import Text, cast, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.sql.expression import Exists

from secondbrain.db.models import (
    AiExecution,
    Capture,
    ChannelMessage,
    Document,
    DocumentPage,
    Job,
    MessageDocument,
)
from secondbrain.modules.capture import state
from secondbrain.modules.events.plan import PlannedReminder
from secondbrain.modules.events.query import AgendaItem, ClashItem
from secondbrain.modules.events.repo import (
    list_agenda,
    own_google_ids,
    save_from_capture,
    timed_overlaps,
)
from secondbrain.modules.jobs.store import enqueue

logger = logging.getLogger(__name__)

CHANNEL = "simplex"
KIND = "ai_extract"
INGEST_KIND = "ingest_file"
EXTRACT_KIND = "extract_text"
LIVE_JOB_STATUSES = ("pending", "running")


@dataclass(frozen=True)
class FileMeta:
    """A message that carries a file. `name` is the stored (sanitised) name, if it has one."""

    name: str | None


@dataclass(frozen=True)
class CaptureRow:
    id: uuid.UUID
    user_id: uuid.UUID
    message_id: uuid.UUID
    status: str
    revision: int
    needs: str | None
    extraction: dict[str, Any] | None
    correction_message_ids: tuple[uuid.UUID, ...]
    text: str | None  # the capture's own message (private)
    received_at: datetime  # of that message


@dataclass(frozen=True)
class Execution:
    """Numbers and a fixed error code. No text."""

    model: str
    duration_ms: int
    valid_output: bool
    first_try_valid: bool
    prompt_tokens: int | None = None
    eval_tokens: int | None = None
    error: str | None = None


class CaptureTx(Protocol):
    calendar_push: bool  # Google Calendar is enabled: a confirmed event also queues a push

    def insert_message(
        self, user_id: uuid.UUID, external_id: str, text: str | None, received_at: datetime
    ) -> uuid.UUID | None: ...
    def supersede_stale(self, user_id: uuid.UUID, cutoff: datetime, now: datetime) -> int: ...
    def open_draft(self, user_id: uuid.UUID) -> CaptureRow | None: ...
    def has_pending(self, user_id: uuid.UUID) -> bool: ...
    def has_earlier_pending(self, user_id: uuid.UUID, capture_id: uuid.UUID) -> bool: ...
    def fail_stuck(
        self, user_id: uuid.UUID, now: datetime, before: uuid.UUID | None = None
    ) -> list[uuid.UUID]: ...
    def add_capture(self, user_id: uuid.UUID, message_id: uuid.UUID, status: str) -> uuid.UUID: ...
    def enqueue_extract(self, capture_id: uuid.UUID) -> None: ...
    def get(self, capture_id: uuid.UUID) -> CaptureRow | None: ...
    def texts(self, message_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str | None]: ...
    def transition(
        self,
        capture_id: uuid.UUID,
        to: str,
        expect: Sequence[str],
        now: datetime,
        *,
        revision: int | None = None,
    ) -> bool: ...
    def write_draft(
        self,
        capture_id: uuid.UUID,
        *,
        expect_status: str,
        expect_revision: int,
        extraction: dict[str, Any],
        starts_at: datetime | None,
        ends_at: datetime | None,
        all_day: bool,
        needs: str | None,
        revision: int,
        correction_message_ids: Sequence[uuid.UUID],
        now: datetime,
    ) -> bool: ...
    def save_event(
        self, capture_id: uuid.UUID, timezone: str, now: datetime
    ) -> list[PlannedReminder] | None: ...
    def list_agenda(
        self, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime, limit: int
    ) -> tuple[list[AgendaItem], int]: ...
    def own_google_ids(
        self, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime
    ) -> set[str]: ...
    def timed_overlaps(
        self, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime
    ) -> list[ClashItem]: ...
    def record_execution(self, capture_id: uuid.UUID, run: Execution) -> None: ...
    def file_meta(self, message_id: uuid.UUID) -> FileMeta | None: ...
    def file_wait(self, message_id: uuid.UUID) -> bool: ...
    def document_pages(self, message_id: uuid.UUID) -> list[str]: ...


class CaptureRepo(Protocol):
    def tx(self) -> AbstractContextManager[CaptureTx]: ...


def repair_stuck(
    tx: CaptureTx, user_id: uuid.UUID, now: datetime, before: uuid.UUID | None = None
) -> None:
    """Fail captures that wait for a job that no longer exists (ids only, no reply)."""
    for capture_id in tx.fail_stuck(user_id, now, before):
        logger.warning("capture %s: stuck, marked failed", capture_id)


def _row(c: Capture, text: str | None, received_at: datetime) -> CaptureRow:
    return CaptureRow(
        id=c.id,
        user_id=c.user_id,
        message_id=c.message_id,
        status=c.status,
        revision=c.revision,
        needs=c.needs,
        extraction=dict(c.extraction) if c.extraction is not None else None,
        correction_message_ids=tuple(uuid.UUID(str(i)) for i in c.correction_message_ids or []),
        text=text,
        received_at=received_at,
    )


class SqlCaptureTx:
    def __init__(self, session: Session, calendar_push: bool = False) -> None:
        self._s = session
        self.calendar_push = calendar_push

    def insert_message(
        self, user_id: uuid.UUID, external_id: str, text: str | None, received_at: datetime
    ) -> uuid.UUID | None:
        stmt = (
            pg_insert(ChannelMessage)
            .values(
                user_id=user_id,
                channel=CHANNEL,
                direction="in",
                external_id=external_id,
                text=text,
                received_at=received_at,
            )
            .on_conflict_do_nothing(
                index_elements=["channel", "external_id"],
                index_where=ChannelMessage.external_id.is_not(None),
            )
            .returning(ChannelMessage.id)
        )
        return self._s.execute(stmt).scalar_one_or_none()

    def supersede_stale(self, user_id: uuid.UUID, cutoff: datetime, now: datetime) -> int:
        res = self._s.execute(
            update(Capture)
            .where(
                Capture.user_id == user_id,
                Capture.status == state.AWAITING,
                Capture.updated_at < cutoff,
            )
            .values(status=state.SUPERSEDED, updated_at=now)
        )
        return res.rowcount

    def _select(self):  # noqa: ANN202
        return select(Capture, ChannelMessage.text, ChannelMessage.received_at).join(
            ChannelMessage, ChannelMessage.id == Capture.message_id
        )

    def open_draft(self, user_id: uuid.UUID) -> CaptureRow | None:
        row = self._s.execute(
            self._select()
            .where(
                Capture.user_id == user_id,
                Capture.status == state.AWAITING,
                Capture.deleted_at.is_(None),
            )
            .order_by(Capture.created_at.desc(), Capture.id.desc())
            .limit(1)
        ).first()
        return _row(*row) if row else None

    @staticmethod
    def _live(kind: str, key: str, value: Any) -> Exists:  # noqa: ANN401
        """A job of `kind` with `payload[key] == value` that is still going to run."""
        return (
            select(Job.id)
            .where(
                Job.kind == kind,
                Job.status.in_(LIVE_JOB_STATUSES),
                Job.payload[key].astext == value,
            )
            .exists()
        )

    @classmethod
    def _live_job(cls) -> Exists:
        """An `ai_extract` job of this capture that is still going to run."""
        return cls._live(KIND, "capture_id", cast(Capture.id, Text))

    # ---- files -----------------------------------------------------------------------------

    def file_meta(self, message_id: uuid.UUID) -> FileMeta | None:
        """Not None when the message is a file (named, linked to a document or being ingested)."""
        name = self._s.scalar(
            select(ChannelMessage.file_name).where(ChannelMessage.id == message_id)
        )
        is_file = (
            name is not None
            or self._s.scalar(
                select(MessageDocument.message_id)
                .where(MessageDocument.message_id == message_id)
                .limit(1)
            )
            is not None
            or self._s.scalar(
                select(Job.id)
                .where(Job.kind == INGEST_KIND, Job.payload["message_id"].astext == str(message_id))
                .limit(1)
            )
            is not None
        )
        return FileMeta(name) if is_file else None

    def file_wait(self, message_id: uuid.UUID) -> bool:
        """Is the document text of this file message still going to appear? One statement."""
        linked_live = (
            select(MessageDocument.document_id)
            .join(Document, Document.id == MessageDocument.document_id)
            .where(MessageDocument.message_id == message_id, Document.deleted_at.is_(None))
            .exists()
        )
        ingest_live = self._live(INGEST_KIND, "message_id", str(message_id))
        text_coming = (
            select(Document.id)
            .join(MessageDocument, MessageDocument.document_id == Document.id)
            .where(
                MessageDocument.message_id == message_id,
                Document.deleted_at.is_(None),
                Document.text_status == "pending",
                self._live(EXTRACT_KIND, "document_id", cast(Document.id, Text)),
            )
            .exists()
        )
        return bool(self._s.scalar(select(((~linked_live) & ingest_live) | text_coming)))

    def document_pages(self, message_id: uuid.UUID) -> list[str]:
        """Page texts in order, only when the linked document's text is `done`."""
        rows = self._s.scalars(
            select(DocumentPage.text)
            .join(Document, Document.id == DocumentPage.document_id)
            .join(MessageDocument, MessageDocument.document_id == Document.id)
            .where(
                MessageDocument.message_id == message_id,
                Document.deleted_at.is_(None),
                Document.text_status == "done",
            )
            .order_by(DocumentPage.page_no)
        ).all()
        return list(rows)

    def has_pending(self, user_id: uuid.UUID) -> bool:
        """A capture of the user in `received`/`extracting` whose job is alive."""
        return (
            self._s.scalar(
                select(Capture.id)
                .where(
                    Capture.user_id == user_id,
                    Capture.status.in_(state.PENDING_STATUSES),
                    Capture.deleted_at.is_(None),
                    self._live_job(),
                )
                .limit(1)
            )
            is not None
        )

    def has_earlier_pending(self, user_id: uuid.UUID, capture_id: uuid.UUID) -> bool:
        """Another capture of the user, created before this one, whose job is still alive."""
        mine = select(Capture.created_at).where(Capture.id == capture_id).scalar_subquery()
        return (
            self._s.scalar(
                select(Capture.id)
                .where(
                    Capture.user_id == user_id,
                    Capture.id != capture_id,
                    Capture.status.in_(state.PENDING_STATUSES),
                    Capture.deleted_at.is_(None),
                    Capture.created_at < mine,
                    self._live_job(),
                )
                .limit(1)
            )
            is not None
        )

    def fail_stuck(
        self, user_id: uuid.UUID, now: datetime, before: uuid.UUID | None = None
    ) -> list[uuid.UUID]:
        """Mark captures in `received`/`extracting` without a live job `failed` (conditional).

        `before`: only captures created before that capture. Returns the ids that were changed.
        """
        conds = [
            Capture.user_id == user_id,
            Capture.status.in_(state.PENDING_STATUSES),
            Capture.deleted_at.is_(None),
            ~self._live_job(),
        ]
        if before is not None:
            mine = select(Capture.created_at).where(Capture.id == before).scalar_subquery()
            conds += [Capture.id != before, Capture.created_at < mine]
        res = self._s.execute(
            update(Capture)
            .where(*conds)
            .values(status=state.FAILED, updated_at=now)
            .returning(Capture.id)
        )
        return list(res.scalars())

    def add_capture(self, user_id: uuid.UUID, message_id: uuid.UUID, status: str) -> uuid.UUID:
        cap = Capture(user_id=user_id, message_id=message_id, status=status)
        self._s.add(cap)
        self._s.flush()
        return cap.id

    def enqueue_extract(self, capture_id: uuid.UUID) -> None:
        enqueue(self._s, KIND, {"capture_id": str(capture_id)})

    def get(self, capture_id: uuid.UUID) -> CaptureRow | None:
        row = self._s.execute(
            self._select().where(Capture.id == capture_id, Capture.deleted_at.is_(None))
        ).first()
        return _row(*row) if row else None

    def texts(self, message_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str | None]:
        if not message_ids:
            return {}
        rows = self._s.execute(
            select(ChannelMessage.id, ChannelMessage.text).where(ChannelMessage.id.in_(message_ids))
        ).all()
        return {r[0]: r[1] for r in rows}

    def transition(
        self,
        capture_id: uuid.UUID,
        to: str,
        expect: Sequence[str],
        now: datetime,
        *,
        revision: int | None = None,
    ) -> bool:
        conds = [Capture.id == capture_id, Capture.status.in_(tuple(expect))]
        if revision is not None:
            conds.append(Capture.revision == revision)
        res = self._s.execute(update(Capture).where(*conds).values(status=to, updated_at=now))
        return res.rowcount == 1

    def write_draft(
        self,
        capture_id: uuid.UUID,
        *,
        expect_status: str,
        expect_revision: int,
        extraction: dict[str, Any],
        starts_at: datetime | None,
        ends_at: datetime | None,
        all_day: bool,
        needs: str | None,
        revision: int,
        correction_message_ids: Sequence[uuid.UUID],
        now: datetime,
    ) -> bool:
        res = self._s.execute(
            update(Capture)
            .where(
                Capture.id == capture_id,
                Capture.status == expect_status,
                Capture.revision == expect_revision,
            )
            .values(
                status=state.AWAITING,
                extraction=extraction,
                starts_at=starts_at,
                ends_at=ends_at,
                all_day=all_day,
                needs=needs,
                revision=revision,
                correction_message_ids=[str(i) for i in correction_message_ids],
                updated_at=now,
            )
        )
        return res.rowcount == 1

    def save_event(
        self, capture_id: uuid.UUID, timezone: str, now: datetime
    ) -> list[PlannedReminder] | None:
        """The event, prep items, reminders and jobs of a confirmed capture: same transaction."""
        return save_from_capture(
            self._s, capture_id, timezone, now, calendar_push=self.calendar_push
        )

    def list_agenda(
        self, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime, limit: int
    ) -> tuple[list[AgendaItem], int]:
        """Read-only: the confirmed events of a range, in the same transaction."""
        return list_agenda(self._s, user_id, start_utc, end_utc, limit)

    def own_google_ids(
        self, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime
    ) -> set[str]:
        """Read-only: all Google ids our events of the range can have (no limit)."""
        return own_google_ids(self._s, user_id, start_utc, end_utc)

    def timed_overlaps(
        self, user_id: uuid.UUID, start_utc: datetime, end_utc: datetime
    ) -> list[ClashItem]:
        """Read-only: confirmed timed events overlapping the window."""
        return timed_overlaps(self._s, user_id, start_utc, end_utc)

    def record_execution(self, capture_id: uuid.UUID, run: Execution) -> None:
        self._s.add(
            AiExecution(
                capture_id=capture_id,
                route="local",
                model=run.model,
                duration_ms=run.duration_ms,
                valid_output=run.valid_output,
                first_try_valid=run.first_try_valid,
                prompt_tokens=run.prompt_tokens,
                eval_tokens=run.eval_tokens,
                error=run.error,
            )
        )
        self._s.flush()


class SqlCaptureRepo:
    def __init__(self, factory: sessionmaker[Session], calendar_push: bool = False) -> None:
        self._sf = factory
        self._calendar_push = calendar_push

    @contextmanager
    def tx(self) -> Iterator[CaptureTx]:
        with self._sf.begin() as session:
            yield SqlCaptureTx(session, self._calendar_push)
