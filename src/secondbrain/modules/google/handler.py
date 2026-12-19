"""The `calendar_push` job: one confirmed event -> one Google Calendar event (at most once).

Payload: `{"event_id": <uuid>}`. The Google event id is `event.id.hex`, so a retry or a redelivered
job gets HTTP 409 (= already there) and never duplicates. Logs hold ids and status words only.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Protocol

from secondbrain.modules.events.repo import PUSH_KIND, PushView
from secondbrain.modules.google.calendar import CalendarClient, build_event_body
from secondbrain.modules.google.errors import AuthExpired, GoogleTemporary
from secondbrain.modules.jobs.registry import JobError, JobKind, PermanentJobError

logger = logging.getLogger(__name__)

__all__ = ["AUTH_MESSAGE", "KIND", "CalendarPushHandler"]

KIND = PUSH_KIND
AUTH_MESSAGE = (
    "Google Calendar stopped working (access denied). "
    "Check the service account key and the calendar sharing."
)

Reply = Callable[[uuid.UUID, str], None]


class PushRepo(Protocol):
    def load(self, event_id: uuid.UUID) -> PushView | None: ...
    def mark_synced(
        self,
        event_id: uuid.UUID,
        calendar_id: str,
        google_event_id: str,
        etag: str | None,
        now: datetime,
    ) -> None: ...
    def auth_notice_due(self, now: datetime) -> bool: ...


def _utcnow() -> datetime:
    return datetime.now(UTC)


class CalendarPushHandler:
    def __init__(
        self,
        repo: PushRepo,
        client: CalendarClient,
        reply: Reply,
        calendar_id: str,
        timezone: str = "Europe/Berlin",
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._repo = repo
        self._client = client
        self._reply = reply
        self._calendar_id = calendar_id
        self._tz = timezone
        self._now = now

    def kind(self) -> JobKind:
        return JobKind(self)

    def __call__(self, payload: dict[str, Any]) -> None:
        try:
            event_id = uuid.UUID(str(payload["event_id"]))
        except (KeyError, ValueError):
            raise PermanentJobError("bad_payload") from None
        view = self._repo.load(event_id)
        if view is None:
            raise PermanentJobError("event_missing")
        if view.status == "cancelled" or view.deleted or view.google_event_id:
            logger.info("calendar push %s: nothing to do", event_id)
            return
        body = build_event_body(
            event_id=event_id.hex,
            title=view.title,
            starts_at=view.starts_at,
            ends_at=view.ends_at,
            all_day=view.all_day,
            location=view.location,
            organisation=view.organisation,
            prep_items=view.prep_items,
            file_name=view.file_name,
            timezone=self._tz,
        )
        try:
            result = self._client.insert(self._calendar_id, event_id.hex, body)
        except AuthExpired as exc:
            self._tell_auth_lost(event_id, view.message_id)
            logger.warning("calendar push %s: access denied (%s)", event_id, exc.code)
            raise PermanentJobError("google_auth") from None
        except GoogleTemporary as exc:
            raise JobError(exc.code) from None
        self._repo.mark_synced(
            event_id, self._calendar_id, result.google_event_id, result.etag, self._now()
        )
        logger.info("calendar push %s: %s", event_id, "created" if result.created else "existed")

    def _tell_auth_lost(self, event_id: uuid.UUID, message_id: uuid.UUID) -> None:
        """One message per 24 h: the failed job (with this reason) is the timestamp."""
        if not self._repo.auth_notice_due(self._now()):
            return
        try:
            self._reply(message_id, AUTH_MESSAGE)
        except Exception as exc:  # noqa: BLE001 - the job still fails for the right reason
            logger.warning("calendar push %s: notice not queued (%s)", event_id, type(exc).__name__)
