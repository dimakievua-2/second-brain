"""In-memory fakes for the capture tests. All texts are invented."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from secondbrain.modules.ai.ollama import ChatResult
from secondbrain.modules.ai.schema import Extraction
from secondbrain.modules.capture.intake import queue_file_capture
from secondbrain.modules.capture.repo import CaptureRow, Execution, FileMeta
from secondbrain.modules.events.plan import plan_reminders

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)  # a Thursday


class FakeRepo:
    """Same conditional semantics as `SqlCaptureTx`; no rollback (tests don't need it)."""

    def __init__(self) -> None:
        self.messages: dict[uuid.UUID, dict] = {}
        self.caps: dict[uuid.UUID, CaptureRow] = {}
        self.updated: dict[uuid.UUID, datetime] = {}
        self.order: list[uuid.UUID] = []
        self.jobs: list[tuple[str, dict]] = []
        self.runs: list[tuple[uuid.UUID, Execution]] = []
        self.starts: dict[uuid.UUID, tuple] = {}
        self.live: set[uuid.UUID] = set()  # captures whose ai_extract job is pending/running
        self.files: dict[uuid.UUID, FileMeta] = {}  # file messages
        self.waits: set[uuid.UUID] = set()  # file messages whose text is still coming
        self.pages: dict[uuid.UUID, list[str]] = {}  # ready document text per message
        self.events: dict[uuid.UUID, list] = {}  # capture id -> planned reminders (one per event)
        self.save_calls: list[uuid.UUID] = []
        self.agenda: list = []  # AgendaItem rows the fake "database" returns for any range
        self.agenda_calls: list[tuple] = []
        self.own_ids: set[str] = set()  # what `own_google_ids` returns for any range
        self.overlaps: list = []  # ClashItem rows `timed_overlaps` returns for any window
        self.overlap_calls: list[tuple] = []
        self.trace: list[str] = []  # tx_open / tx_close (and whatever a fake reader appends)

    def add_file(
        self,
        intake_user,
        external_id: str,
        caption: str | None = None,
        *,
        name: str | None = "scan.pdf",
        pages: list[str] | None = None,
        wait: bool = False,
        received_at: datetime = T0,
    ) -> uuid.UUID:
        """A stored file message and its capture (like `queue_file_capture`); the capture id."""
        with self.tx() as tx:
            mid = tx.insert_message(intake_user, external_id, caption, received_at)
            assert mid is not None
            self.files[mid] = FileMeta(name)
            if pages is not None:
                self.pages[mid] = pages
            if wait:
                self.waits.add(mid)
            return queue_file_capture(tx, intake_user, mid, received_at)

    @contextmanager
    def tx(self):
        self.trace.append("tx_open")
        try:
            yield FakeTx(self)
        finally:
            self.trace.append("tx_close")

    # helpers for tests
    def status(self, capture_id) -> str:
        return self.caps[capture_id].status

    def by_status(self, status: str) -> list[CaptureRow]:
        return [c for c in self.caps.values() if c.status == status]

    def last_capture(self) -> CaptureRow:
        return self.caps[self.order[-1]]


class FakeTx:
    calendar_push = False

    def __init__(self, repo: FakeRepo) -> None:
        self.r = repo

    def insert_message(self, user_id, external_id, text, received_at):
        if any(m["external_id"] == external_id for m in self.r.messages.values()):
            return None
        mid = uuid.uuid4()
        self.r.messages[mid] = {
            "user_id": user_id,
            "external_id": external_id,
            "text": text,
            "received_at": received_at,
        }
        return mid

    def supersede_stale(self, user_id, cutoff, now):
        n = 0
        for cid, c in list(self.r.caps.items()):
            if (
                c.user_id == user_id
                and c.status == "awaiting_confirmation"
                and self.r.updated[cid] < cutoff
            ):
                self.r.caps[cid] = replace(c, status="superseded")
                n += 1
        return n

    def open_draft(self, user_id):
        for cid in reversed(self.r.order):
            c = self.r.caps[cid]
            if c.user_id == user_id and c.status == "awaiting_confirmation":
                return c
        return None

    def _pending(self, cid, user_id) -> bool:
        c = self.r.caps[cid]
        return (
            c.user_id == user_id and c.status in ("received", "extracting") and cid in self.r.live
        )

    def has_pending(self, user_id):
        return any(self._pending(cid, user_id) for cid in self.r.order)

    def has_earlier_pending(self, user_id, capture_id):
        for cid in self.r.order:
            if cid == capture_id:
                return False
            if self._pending(cid, user_id):
                return True
        return False

    def fail_stuck(self, user_id, now, before=None):
        failed = []
        for cid in self.r.order:
            if cid == before:
                break
            c = self.r.caps[cid]
            if (
                c.user_id == user_id
                and c.status in ("received", "extracting")
                and cid not in self.r.live
            ):
                self.r.caps[cid] = replace(c, status="failed")
                self.r.updated[cid] = now
                failed.append(cid)
        return failed

    def add_capture(self, user_id, message_id, status):
        cid = uuid.uuid4()
        m = self.r.messages[message_id]
        self.r.caps[cid] = CaptureRow(
            cid, user_id, message_id, status, 0, None, None, (), m["text"], m["received_at"]
        )
        self.r.updated[cid] = T0
        self.r.order.append(cid)
        return cid

    def enqueue_extract(self, capture_id):
        self.r.jobs.append(("ai_extract", {"capture_id": str(capture_id)}))
        self.r.live.add(capture_id)

    def get(self, capture_id):
        return self.r.caps.get(capture_id)

    def texts(self, message_ids):
        return {i: self.r.messages[i]["text"] for i in message_ids if i in self.r.messages}

    def transition(self, capture_id, to, expect, now, *, revision=None):
        c = self.r.caps[capture_id]
        if c.status not in expect or (revision is not None and c.revision != revision):
            return False
        self.r.caps[capture_id] = replace(c, status=to)
        self.r.updated[capture_id] = now
        return True

    def write_draft(
        self,
        capture_id,
        *,
        expect_status,
        expect_revision,
        extraction,
        starts_at,
        ends_at,
        all_day,
        needs,
        revision,
        correction_message_ids,
        now,
    ):
        c = self.r.caps[capture_id]
        if c.status != expect_status or c.revision != expect_revision:
            return False
        self.r.caps[capture_id] = replace(
            c,
            status="awaiting_confirmation",
            extraction=extraction,
            needs=needs,
            revision=revision,
            correction_message_ids=tuple(correction_message_ids),
        )
        self.r.starts[capture_id] = (starts_at, ends_at, all_day)
        self.r.updated[capture_id] = now
        return True

    def save_event(self, capture_id, timezone, now):
        self.r.save_calls.append(capture_id)
        if capture_id in self.r.events:
            return list(self.r.events[capture_id])
        start = self.r.starts.get(capture_id)
        if start is None or start[0] is None:
            return None
        planned = plan_reminders(start[0], start[2], timezone, now)
        self.r.events[capture_id] = planned
        return planned

    def list_agenda(self, user_id, start_utc, end_utc, limit):
        self.r.agenda_calls.append((user_id, start_utc, end_utc, limit))
        return list(self.r.agenda[:limit]), len(self.r.agenda)

    def own_google_ids(self, user_id, start_utc, end_utc):
        return set(self.r.own_ids)

    def timed_overlaps(self, user_id, start_utc, end_utc):
        self.r.overlap_calls.append((user_id, start_utc, end_utc))
        return list(self.r.overlaps)

    def record_execution(self, capture_id, run):
        self.r.runs.append((capture_id, run))

    def file_meta(self, message_id):
        return self.r.files.get(message_id)

    def file_wait(self, message_id):
        return message_id in self.r.waits

    def document_pages(self, message_id):
        return list(self.r.pages.get(message_id, []))


class FakeClient:
    """Scripted answers: an Extraction dict, or an exception instance to raise."""

    def __init__(self, *answers) -> None:
        self.answers = list(answers)
        self.calls: list[list[dict[str, str]]] = []
        self.hook = None  # called during a model call (to simulate a race)

    def chat_extract(self, model, messages):
        self.calls.append(messages)
        if self.hook is not None:
            self.hook()
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return ChatResult(Extraction.model_validate(answer), True, 1.5, 100, 20)


class Replies:
    def __init__(self) -> None:
        self.sent: list[tuple[uuid.UUID, str]] = []

    def __call__(self, message_id, text):
        self.sent.append((message_id, text))

    @property
    def last(self) -> str:
        return self.sent[-1][1]


def later(minutes: float = 0, days: float = 0) -> datetime:
    return T0 + timedelta(minutes=minutes, days=days)


DENTIST = {
    "intent": "new_event",
    "title": "Dentist",
    "location": "Praxis Weber",
    "prep_items": ["X-ray"],
    "when": {"weekday": "tue", "week_offset": 0, "time": "10:00"},
}
