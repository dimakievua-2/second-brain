"""Receive-time hook for text messages (runs on the adapter thread).

One transaction: store the message, drop a stale draft, then either apply a bare yes/no to the open
draft (no model) or queue an `ai_extract` job. The returned text is the reply the adapter sends.
The yes/no fast path only applies when the user has no capture still waiting for the model;
otherwise the job (which runs in order) applies it.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from secondbrain.modules.capture import card, state
from secondbrain.modules.capture.repo import CaptureRepo, CaptureRow, CaptureTx, repair_stuck
from secondbrain.modules.capture.words import classify_reply
from secondbrain.modules.events import texts

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Europe/Berlin"


def utcnow() -> datetime:
    return datetime.now(UTC)


def apply_word(
    tx: CaptureTx, draft: CaptureRow, word: str, now: datetime, timezone: str = DEFAULT_TIMEZONE
) -> str | None:
    """Yes/no on `draft`; the reply text, or None if the draft changed since the caller read it.

    A yes that applies also writes the event, its prep items and reminders in this transaction;
    an error there propagates, so the confirm is rolled back with it.
    """
    outcome = state.word_outcome(word, draft.needs)  # type: ignore[arg-type]
    if outcome.status is None:
        return outcome.reply
    if not tx.transition(draft.id, outcome.status, (state.AWAITING,), now, revision=draft.revision):
        return None
    if outcome.status == state.CONFIRMED:
        planned = tx.save_event(draft.id, timezone, now)
        google = planned is not None and tx.calendar_push
        return texts.saved_reply(planned, timezone, google=google)
    return outcome.reply


def queue_file_capture(
    tx: CaptureTx, user_id: uuid.UUID, message_id: uuid.UUID, now: datetime
) -> uuid.UUID:
    """A stored file message becomes a capture (no reply: the ingest job answers).

    Called in the transaction that stores the message. The stale-draft step keeps a week-old
    draft from meeting this file.
    """
    tx.supersede_stale(user_id, now - timedelta(days=state.STALE_DAYS), now)
    capture_id = tx.add_capture(user_id, message_id, state.RECEIVED)
    tx.enqueue_extract(capture_id)
    logger.info("capture: %s queued (file)", capture_id)
    return capture_id


class CaptureIntake:
    def __init__(
        self,
        repo: CaptureRepo,
        now: Callable[[], datetime] = utcnow,
        timezone: str = DEFAULT_TIMEZONE,
    ) -> None:
        self._repo = repo
        self._now = now
        self._tz = timezone

    def on_text(
        self, user_id: uuid.UUID, external_id: str, text: str | None, received_at: datetime
    ) -> str | None:
        """The reply to send, or None for a redelivered message (nothing to do)."""
        now = self._now()
        with self._repo.tx() as tx:
            message_id = tx.insert_message(user_id, external_id, text, received_at)
            if message_id is None:
                return None
            tx.supersede_stale(user_id, now - timedelta(days=state.STALE_DAYS), now)
            # A capture whose job is gone must not block the fast path.
            repair_stuck(tx, user_id, now)
            # Pending first: a draft that changes after this read only leads to queuing (safe).
            pending = tx.has_pending(user_id)
            draft = tx.open_draft(user_id)
            word = classify_reply(text)
            if draft is not None and word is not None and not pending:
                reply = apply_word(tx, draft, word, now, self._tz)
                if reply is not None:
                    logger.info("capture: %s applied to draft %s", word, draft.id)
                    return reply
                pending = True  # the draft moved under us: let the job decide, in order
            capture_id = tx.add_capture(user_id, message_id, state.RECEIVED)
            tx.enqueue_extract(capture_id)
            logger.info("capture: %s queued", capture_id)
            return card.REPLY_ACK if pending else card.REPLY_READING
