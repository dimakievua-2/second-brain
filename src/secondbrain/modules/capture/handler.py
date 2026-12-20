"""The `ai_extract` job: text message -> model -> draft card (or the fixed reply of its intent).

Payload: `{"capture_id": <uuid>}`: an id only. The model only fills the schema; Python resolves the
date, builds the card, writes the rows and sends the reply (DB first, then the at-most-once reply).
Logs hold ids, action names and counts, never message text or model output.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from secondbrain.modules.ai import prompt
from secondbrain.modules.ai.ollama import (
    ChatResult,
    ExtractionFailed,
    OllamaError,
    OllamaTimeout,
)
from secondbrain.modules.ai.schema import Extraction, Intent
from secondbrain.modules.ai.when import NeedsQuestion, ResolvedWhen, resolve
from secondbrain.modules.capture import card, doctext, state
from secondbrain.modules.capture.duration import find_duration
from secondbrain.modules.capture.intake import apply_word, utcnow
from secondbrain.modules.capture.repo import (
    CaptureRepo,
    CaptureRow,
    Execution,
    FileMeta,
    repair_stuck,
)
from secondbrain.modules.capture.words import classify_reply
from secondbrain.modules.events.merge import clashes, merge_agenda
from secondbrain.modules.events.plan import PlannedReminder, plan_reminders
from secondbrain.modules.events.query import ClashItem, Range, bounds_utc, question_range
from secondbrain.modules.events.repo import AGENDA_LIMIT, CLASH_DEFAULT_DURATION
from secondbrain.modules.events.texts import agenda_text
from secondbrain.modules.google.errors import GoogleError
from secondbrain.modules.jobs.registry import JobContinue, JobError, JobKind, PermanentJobError
from secondbrain.modules.jobs.store import JobRecord

if TYPE_CHECKING:
    from secondbrain.modules.google.calendar import ListResult

logger = logging.getLogger(__name__)

KIND = "ai_extract"
WAIT_AFTER = timedelta(seconds=5)  # a job that waits for an earlier message is tried again later
FILE_WAIT_AFTER = timedelta(seconds=15)  # a file's text (OCR) takes minutes
DEFAULT_DOC_MAX_CHARS = 3000

Reply = Callable[[uuid.UUID, str], None]


def _apply_reply_duration(
    result: ChatResult, text: str | None, capture_id: uuid.UUID
) -> ChatResult:
    """A length in the newest reply beats the model's `duration_min` (Python reads lengths)."""
    if result.extraction.intent is Intent.new_event:
        return result
    minutes = find_duration(text)
    if minutes is None:
        return result
    logger.info("capture %s: duration from reply", capture_id)  # id only, never text or value
    extraction = result.extraction.model_copy(update={"duration_min": minutes})
    return replace(result, extraction=extraction)


class Extractor(Protocol):
    def chat_extract(self, model: str, messages: list[dict[str, str]]) -> ChatResult: ...


class GoogleReader(Protocol):
    """Reads the events of the configured Google calendar (see `google.calendar.CalendarClient`)."""

    def list_events(
        self, calendar_id: str, start_utc: datetime, end_utc: datetime
    ) -> ListResult: ...


@dataclass(frozen=True)
class CardInputs:
    """The pure result of merge + resolve + reminder planning for a CREATE/UPDATE card."""

    extraction: Extraction
    resolved: ResolvedWhen | None
    needs: str | None
    starts: datetime | None
    ends: datetime | None
    all_day: bool
    planned: list[PlannedReminder] | None

    def clash_window(self, now: datetime) -> tuple[datetime, datetime] | None:
        """`[start, end)` to check for clashes: only a resolved, timed, future draft. End = the
        draft's end or start + 60 absolute minutes (the rule of the Google push)."""
        if self.starts is None or self.all_day or self.needs is not None or self.starts <= now:
            return None
        if self.ends is not None and self.ends > self.starts:
            return self.starts, self.ends
        return self.starts, self.starts.astimezone(UTC) + CLASH_DEFAULT_DURATION


@dataclass(frozen=True)
class Prefetch:
    """What was computed before the transaction (the Google call is never inside it)."""

    rng: Range | None = None  # question
    bounds: tuple[datetime, datetime] | None = None  # question
    card: CardInputs | None = None  # CREATE / UPDATE
    window: tuple[datetime, datetime] | None = None  # clash window of the card
    google: ListResult | None = None  # None = not read, or the read failed
    google_failed: bool = False  # a question's read failed: the answer carries the note


class ExtractHandler:
    def __init__(
        self,
        repo: CaptureRepo,
        client: Extractor,
        model: str,
        reply: Reply,
        timezone: str = "Europe/Berlin",
        now: Callable[[], datetime] = utcnow,
        doc_max_chars: int = DEFAULT_DOC_MAX_CHARS,
        num_ctx: int | None = None,
        google_reader: GoogleReader | None = None,
        google_calendar_id: str = "",
    ) -> None:
        self._google = google_reader  # None = Google is off: no read, no clash line
        self._google_calendar_id = google_calendar_id
        self._repo = repo
        self._client = client
        self._model = model
        self._reply = reply
        self._tz = timezone
        self._now = now
        self._doc_max = doc_max_chars
        self._num_ctx = num_ctx

    def kind(self) -> JobKind:
        return JobKind(self, self.on_final_failure)

    def _say(self, message_id: uuid.UUID, text: str) -> None:
        try:
            self._reply(message_id, text)
        except Exception as exc:  # noqa: BLE001 - at-most-once: a lost reply is not a failed job
            logger.warning("capture: reply not queued (%s)", type(exc).__name__)

    # ---- the job ---------------------------------------------------------------------------

    def __call__(self, payload: dict[str, Any]) -> None:
        try:
            capture_id = uuid.UUID(str(payload["capture_id"]))
        except (KeyError, ValueError):
            raise PermanentJobError("bad_payload") from None

        with self._repo.tx() as tx:
            first = tx.get(capture_id)
            if first is None:
                raise PermanentJobError("capture_missing")
            if first.status not in state.PENDING_STATUSES:
                return  # an earlier attempt finished this one
            # An earlier capture whose job is gone would block this one forever: fail it first.
            repair_stuck(tx, first.user_id, self._now(), before=capture_id)
            waiting = tx.has_earlier_pending(first.user_id, capture_id)
            file_waiting = False
            if not waiting and tx.file_meta(first.message_id) is not None:
                # The text of a file arrives later (ingest, then OCR); wait while those jobs live.
                file_waiting = tx.file_wait(first.message_id)
        if file_waiting:
            raise JobContinue(after=FILE_WAIT_AFTER)
        if waiting:
            # An earlier message of this user is still being read (e.g. its job is waiting for a
            # retry). Jobs must apply in message order, so this one waits: the runner runs other
            # jobs meanwhile and tries this one again later (no attempt is used).
            raise JobContinue(after=WAIT_AFTER)

        with self._repo.tx() as tx:
            cap = tx.get(capture_id)
            if cap is None or cap.status not in state.PENDING_STATUSES:
                return
            tx.transition(capture_id, state.EXTRACTING, state.PENDING_STATUSES, self._now())
            cap_file = tx.file_meta(cap.message_id)
            draft = tx.open_draft(cap.user_id)
            # A file is never an answer: a photo with the caption "ja" is not a yes.
            word = None if cap_file is not None else classify_reply(cap.text)
            said: str | None = None
            texts: dict[uuid.UUID, str | None] = {}
            ids: list[uuid.UUID] = []
            pages: list[str] = []
            draft_file: FileMeta | None = None
            if draft is not None and word is not None:
                # A bare yes/no that waited behind earlier work: apply it in order, no model.
                said = apply_word(tx, draft, word, self._now(), self._tz) or card.REPLY_CLOSED
                tx.transition(capture_id, state.IGNORED, (state.EXTRACTING,), self._now())
                logger.info("capture %s: %s applied to draft %s", capture_id, word, draft.id)
            else:
                if cap_file is not None:
                    pages = tx.document_pages(cap.message_id)
                if draft is not None:
                    ids = [draft.message_id, *draft.correction_message_ids]
                    texts = tx.texts(ids)
                    draft_file = tx.file_meta(draft.message_id)
        if said is not None:
            self._say(cap.message_id, said)
            return

        caption = (cap.text or "").strip()
        doc_text = doctext.join_pages(pages)
        if cap_file is not None and doc_text:
            # Document mode: the file reads alone; an open draft is not used as context.
            messages = prompt.build_messages(
                doctext.file_turn(caption, doc_text, self._doc_max),
                cap.received_at,
                self._tz,
                document=True,
            )
            result = self._call(capture_id, messages)
            action = state.decide(result.extraction.intent, False)
            if action is state.Action.NO_DRAFT:
                action = state.Action.NOTED
        else:
            if cap_file is not None and not caption:
                # Nothing to read: no model call, no reply.
                self._ignore(capture_id)
                return
            if draft is not None:
                original, *corrections = [texts.get(i) or "" for i in ids]
                if draft_file is not None:
                    original = doctext.draft_summary(draft.extraction)
                messages = prompt.build_correction_messages(
                    original, [*corrections, cap.text or ""], cap.received_at, self._tz
                )
            else:
                messages = prompt.build_messages(cap.text or "", cap.received_at, self._tz)
            result = self._call(capture_id, messages)
            if draft is not None:
                result = _apply_reply_duration(result, cap.text, capture_id)
                action = state.decide(
                    result.extraction.intent,
                    True,
                    needs=draft.needs,
                    changed=state.draft_changed(draft.extraction, result.extraction),
                    new_title=result.extraction.title,
                    draft_title=(draft.extraction or {}).get("title"),
                )
            else:
                action = state.decide(result.extraction.intent, False)

            if action is state.Action.REPLACE:
                # A different event while a draft is open: read the new text alone.
                result = self._call(
                    capture_id, prompt.build_messages(cap.text or "", cap.received_at, self._tz)
                )
                action = state.decide(result.extraction.intent, False)
                if action is state.Action.NO_DRAFT:  # correction/confirmation without context
                    action = state.Action.NOTED
        logger.info("capture %s: action=%s", capture_id, action.value)

        # The Google read (network, up to 8 s) happens here, never inside a DB transaction.
        pre = self._prefetch(cap, draft, result.extraction, action, cap_file, self._now())
        reply = self._finish(cap, draft, result.extraction, action, cap_file, draft_file, pre)
        if reply is not None:
            self._say(cap.message_id, reply)

    def _ignore(self, capture_id: uuid.UUID) -> None:
        with self._repo.tx() as tx:
            tx.transition(capture_id, state.IGNORED, (state.EXTRACTING,), self._now())
        logger.info("capture %s: file without text or caption, ignored", capture_id)

    # ---- model call ------------------------------------------------------------------------

    def _call(self, capture_id: uuid.UUID, messages: list[dict[str, str]]) -> ChatResult:
        started = time.monotonic()
        error: str | None = None
        try:
            result = self._client.chat_extract(self._model, messages)
        except ExtractionFailed:
            error = "invalid_output"
        except OllamaTimeout:
            error = "timeout"
        except OllamaError:
            error = "unavailable"
        if error is not None:
            with self._repo.tx() as tx:
                tx.record_execution(
                    capture_id,
                    Execution(
                        self._model,
                        int((time.monotonic() - started) * 1000),
                        valid_output=False,
                        first_try_valid=False,
                        error=error,
                    ),
                )
            # Same input, same seed, temperature 0: a retry would repeat invalid output.
            if error == "invalid_output":
                raise PermanentJobError(error)
            raise JobError(error)
        # A retried call sums both attempts: only a first-try number is exact.
        if (
            self._num_ctx is not None
            and result.first_try_valid
            and result.prompt_tokens >= self._num_ctx - 16
        ):
            # Ollama drops the start of an over-long prompt silently: make it visible (id only).
            logger.warning("capture %s: prompt at context limit", capture_id)
        with self._repo.tx() as tx:
            tx.record_execution(
                capture_id,
                Execution(
                    self._model,
                    int(result.seconds * 1000),
                    valid_output=True,
                    first_try_valid=result.first_try_valid,
                    prompt_tokens=result.prompt_tokens,
                    eval_tokens=result.eval_tokens,
                ),
            )
        return result

    # ---- result ----------------------------------------------------------------------------

    def _resolve(
        self, extraction: Extraction, received_at: datetime
    ) -> tuple[ResolvedWhen | None, str | None]:
        found = resolve(extraction.when, received_at, self._tz, extraction.duration_min)
        if isinstance(found, NeedsQuestion):
            return None, found.reason
        return found, None

    def _times(
        self, resolved: ResolvedWhen | None
    ) -> tuple[datetime | None, datetime | None, bool]:
        if resolved is None:
            return None, None, False
        if resolved.all_day:
            day = resolved.local_start
            assert isinstance(day, date) and not isinstance(day, datetime)
            midnight = datetime.combine(day, dtime.min, tzinfo=ZoneInfo(self._tz))
            return midnight.astimezone(UTC), None, True
        return resolved.start_utc, resolved.end_utc, False

    def _card_inputs(
        self,
        action: state.Action,
        draft: CaptureRow | None,
        extraction: Extraction,
        cap: CaptureRow,
        now: datetime,
    ) -> CardInputs:
        """The pure part of a card: merged extraction, resolved time, reminders. No DB, no I/O."""
        if action is state.Action.UPDATE and draft is not None:
            try:
                extraction = state.merge_update(
                    Extraction.model_validate(draft.extraction), extraction
                )
            except ValidationError:
                logger.warning("capture %s: stored extraction unreadable", cap.id)
        resolved, needs = self._resolve(extraction, cap.received_at)
        starts, ends, all_day = self._times(resolved)
        planned = plan_reminders(starts, all_day, self._tz, now) if starts is not None else None
        return CardInputs(extraction, resolved, needs, starts, ends, all_day, planned)

    def _read_google(self, start_utc: datetime, end_utc: datetime) -> ListResult | None:
        """One Google read. Any failure -> None (logged as a word); never raises, never notifies."""
        assert self._google is not None
        try:
            found = self._google.list_events(self._google_calendar_id, start_utc, end_utc)
        except GoogleError as exc:
            logger.warning("google read: failed (%s)", exc.code)
            return None
        except Exception as exc:  # noqa: BLE001 - class name only: the read never fails the job
            logger.warning("google read: failed (%s)", type(exc).__name__)
            return None
        logger.info("google read: items=%d truncated=%s", len(found.events), found.truncated)
        return found

    def _prefetch(
        self,
        cap: CaptureRow,
        draft: CaptureRow | None,
        extraction: Extraction,
        action: state.Action,
        cap_file: FileMeta | None,
        now: datetime,
    ) -> Prefetch:
        """Everything `_finish` needs that is pure or comes from Google (before its transaction)."""
        if action is state.Action.QUESTION:
            if draft is not None or cap_file is not None:
                return Prefetch()  # open draft / file: no agenda, no Google call
            rng = question_range(extraction.when, cap.received_at, self._tz)
            bounds = bounds_utc(rng, self._tz)
            if self._google is None:
                return Prefetch(rng=rng, bounds=bounds)
            found = self._read_google(*bounds)
            return Prefetch(rng=rng, bounds=bounds, google=found, google_failed=found is None)
        if action not in (state.Action.CREATE, state.Action.UPDATE):
            return Prefetch()
        card_in = self._card_inputs(action, draft, extraction, cap, now)
        window = card_in.clash_window(now) if self._google is not None else None
        found = self._read_google(*window) if window is not None else None
        return Prefetch(card=card_in, google=found, window=window)

    def _finish(
        self,
        cap: CaptureRow,
        draft: CaptureRow | None,
        extraction: Extraction,
        action: state.Action,
        cap_file: FileMeta | None = None,
        draft_file: FileMeta | None = None,
        pre: Prefetch | None = None,
    ) -> str | None:
        """Write the outcome in one transaction; returns the reply text (None = send nothing).

        A file capture that leads to no draft (`other`, question, nothing open) stays silent.
        `pre` comes from `_prefetch` (computed before the transaction; no Google call in here).
        """
        pre = pre or Prefetch()
        now = self._now()
        with self._repo.tx() as tx:
            current = tx.open_draft(cap.user_id)
            same = (current is None and draft is None) or (
                current is not None
                and draft is not None
                and (current.id, current.revision) == (draft.id, draft.revision)
            )
            if not same:
                tx.transition(cap.id, state.IGNORED, (state.EXTRACTING,), now)
                return card.REPLY_CLOSED

            plain = {
                state.Action.NO_DRAFT: card.REPLY_NO_DRAFT,
                state.Action.NOTED: card.REPLY_NOTED,
            }
            if action in plain:
                tx.transition(cap.id, state.IGNORED, (state.EXTRACTING,), now)
                return None if cap_file is not None else plain[action]

            if action is state.Action.QUESTION:
                # Answered from the saved events in this transaction (read-only; Python builds the
                # text). A DB error raises and the job retries: the capture is still `extracting`.
                tx.transition(cap.id, state.IGNORED, (state.EXTRACTING,), now)
                if cap_file is not None:
                    return None
                if draft is not None:
                    # Correction mode copies the draft's `when`: the range would be wrong.
                    return card.REPLY_QUESTION_OPEN_DRAFT
                assert pre.rng is not None and pre.bounds is not None
                start_utc, end_utc = pre.bounds
                items, total = tx.list_agenda(cap.user_id, start_utc, end_utc, AGENDA_LIMIT)
                more = max(total - len(items), 0)
                more_unknown = False
                if pre.google is not None:
                    merged = merge_agenda(
                        items,
                        total,
                        pre.google.events,
                        pre.google.truncated,
                        tx.own_google_ids(cap.user_id, start_utc, end_utc),
                        start_utc,
                        end_utc,
                        AGENDA_LIMIT,
                    )
                    items, more, more_unknown = merged.items, merged.more, merged.more_unknown
                logger.info("capture %s: agenda events=%d more=%d", cap.id, len(items), more)
                return agenda_text(
                    pre.rng,
                    items,
                    more,
                    self._tz,
                    google_failed=pre.google_failed,
                    more_unknown=more_unknown,
                )

            card_in = pre.card
            assert card_in is not None  # `_prefetch` always builds it for CREATE / UPDATE
            extraction, resolved, needs = card_in.extraction, card_in.resolved, card_in.needs
            starts, ends, all_day, planned = (
                card_in.starts,
                card_in.ends,
                card_in.all_day,
                card_in.planned,
            )
            data = extraction.model_dump(mode="json")
            clash: list[ClashItem] = []
            if pre.window is not None:  # a timed future draft and Google is enabled
                own = tx.timed_overlaps(cap.user_id, *pre.window)
                found = pre.google.events if pre.google is not None else []
                clash = clashes(*pre.window, own, found)

            if action is state.Action.UPDATE:
                assert draft is not None
                ok = tx.write_draft(
                    draft.id,
                    expect_status=state.AWAITING,
                    expect_revision=draft.revision,
                    extraction=data,
                    starts_at=starts,
                    ends_at=ends,
                    all_day=all_day,
                    needs=needs,
                    revision=draft.revision + 1,
                    correction_message_ids=[*draft.correction_message_ids, cap.message_id],
                    now=now,
                )
                tx.transition(cap.id, state.IGNORED, (state.EXTRACTING,), now)
                if not ok:
                    return card.REPLY_CLOSED
                return card.render_card(
                    extraction,
                    resolved,
                    needs,
                    updated=True,
                    file_name=draft_file.name if draft_file else None,
                    reminders=planned,
                    timezone=self._tz,
                    clash=clash,
                )

            # CREATE (possibly replacing the open draft)
            ok = tx.write_draft(
                cap.id,
                expect_status=state.EXTRACTING,
                expect_revision=0,
                extraction=data,
                starts_at=starts,
                ends_at=ends,
                all_day=all_day,
                needs=needs,
                revision=0,
                correction_message_ids=[],
                now=now,
            )
            if not ok:
                tx.transition(cap.id, state.IGNORED, (state.EXTRACTING,), now)
                return card.REPLY_CLOSED
            # The new draft is written first: a failed write must not drop the old draft.
            dropped = draft is not None and tx.transition(
                draft.id, state.SUPERSEDED, (state.AWAITING,), now, revision=draft.revision
            )
            return card.render_card(
                extraction,
                resolved,
                needs,
                superseded_title=(draft.extraction or {}).get("title")
                if dropped and draft
                else None,
                was_superseded=dropped,
                file_name=cap_file.name if cap_file else None,
                reminders=planned,
                timezone=self._tz,
                clash=clash,
            )

    # ---- failure hook ----------------------------------------------------------------------

    def on_final_failure(self, job: JobRecord) -> None:
        try:
            capture_id = uuid.UUID(str(job.payload["capture_id"]))
        except (KeyError, ValueError):
            return
        with self._repo.tx() as tx:
            cap = tx.get(capture_id)
            if cap is None:
                return
            failed = tx.transition(capture_id, state.FAILED, state.PENDING_STATUSES, self._now())
        if failed:
            self._say(cap.message_id, card.REPLY_FAILED)
