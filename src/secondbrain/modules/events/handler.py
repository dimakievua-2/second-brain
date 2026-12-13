"""The `send_reminder` job: one reminder -> one SimpleX message (at most once).

Payload: `{"reminder_id": <uuid>}`: an id only. The row is claimed (`scheduled` -> `sent`/`late`)
before the reply is queued, so a redelivered or recovered job can never send twice. A reply that
fails is lost, not retried. Logs hold ids and status words, never titles or items.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from secondbrain.modules.events.repo import KIND, ReminderView
from secondbrain.modules.events.texts import reminder_text
from secondbrain.modules.jobs.registry import JobKind, PermanentJobError

logger = logging.getLogger(__name__)

__all__ = ["KIND", "SendReminderHandler"]

LATE_AFTER = timedelta(minutes=5)  # sent, but marked `late`
SKIP_AFTER = timedelta(hours=2)  # not sent at all

Reply = Callable[[uuid.UUID, str], None]


class ReminderRepo(Protocol):
    def load(self, reminder_id: uuid.UUID) -> ReminderView | None: ...
    def claim(self, reminder_id: uuid.UUID, to: str, now: datetime) -> bool: ...


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SendReminderHandler:
    def __init__(
        self,
        repo: ReminderRepo,
        reply: Reply,
        timezone: str = "Europe/Berlin",
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._repo = repo
        self._reply = reply
        self._tz = timezone
        self._now = now

    def kind(self) -> JobKind:
        return JobKind(self)

    def __call__(self, payload: dict[str, Any]) -> None:
        try:
            reminder_id = uuid.UUID(str(payload["reminder_id"]))
        except (KeyError, ValueError):
            raise PermanentJobError("bad_payload") from None
        view = self._repo.load(reminder_id)
        if view is None:
            raise PermanentJobError("reminder_missing")
        if view.status != "scheduled":
            return  # already handled
        now = self._now()
        if view.event_status == "cancelled" or view.event_deleted:
            self._repo.claim(reminder_id, "cancelled", now)
            logger.info("reminder %s: cancelled (event gone)", reminder_id)
            return
        late = now - view.remind_at
        if late > SKIP_AFTER:
            self._repo.claim(reminder_id, "skipped", now)
            logger.info("reminder %s: skipped (late)", reminder_id)
            return
        status = "late" if late > LATE_AFTER else "sent"
        if not self._repo.claim(reminder_id, status, now):
            return  # another run won
        text = reminder_text(
            kind=view.kind,
            starts_at=view.starts_at,
            ends_at=view.ends_at,
            all_day=view.all_day,
            title=view.title,
            location=view.location,
            organisation=view.organisation,
            prep_items=view.prep_items,
            file_name=view.file_name,
            timezone=self._tz,
        )
        try:
            self._reply(view.message_id, text)
        except Exception as exc:  # noqa: BLE001 - at most once: a lost reminder is not a failed job
            logger.warning("reminder %s: reply not queued (%s)", reminder_id, type(exc).__name__)
            return
        logger.info("reminder %s: %s", reminder_id, status)
