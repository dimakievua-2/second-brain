"""The `ingest_file` job: inbox file -> SHA-256 -> dedup or encrypt -> document row -> reply.

Payload: `{"message_id": <uuid>, "inbox_name": "<uuid>.part"}`: ids only, no file name, no text.
The inbox file is deleted after success, dedup and refusal. Replies go through `reply`
(an at-most-once hand-off to the SimpleX adapter); a failing reply never fails the job.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from secondbrain.modules.documents import inbox
from secondbrain.modules.documents.repo import DocInfo, DocumentRepo
from secondbrain.modules.documents.sniff import human_size, sniff
from secondbrain.modules.documents.store import FileStore, StoreError, hash_stream
from secondbrain.modules.jobs.registry import JobError, JobKind, PermanentJobError
from secondbrain.modules.jobs.store import JobRecord

logger = logging.getLogger(__name__)

KIND = "ingest_file"

REPLY_UNSUPPORTED = "This file type isn't supported yet."
REPLY_TOO_BIG = "This file is too big (50 MB max)."
REPLY_NOT_RECEIVED = "Couldn't receive the file, please send it again."
REPLY_NOT_SAVED = "Couldn't save the file, please send it again."

Reply = Callable[[uuid.UUID, str], None]


def reply_saved(label: str, size: int) -> str:
    return f"Saved ✓ {label}, {human_size(size)}"


def reply_already(first_saved: datetime, tz: str = "Europe/Berlin") -> str:
    day = first_saved.astimezone(ZoneInfo(tz)).date().isoformat()
    return f"Already saved ✓ (first saved {day})"


class IngestHandler:
    def __init__(
        self,
        repo: DocumentRepo,
        store: FileStore | None,
        inbox_dir: str | Path,
        reply: Reply,
        timezone: str = "Europe/Berlin",
    ) -> None:
        self._repo = repo
        self._store = store
        self._inbox = Path(inbox_dir)
        self._reply = reply
        self._tz = timezone

    def kind(self) -> JobKind:
        return JobKind(self, self.on_final_failure)

    def _say(self, message_id: uuid.UUID, text: str) -> None:
        try:
            self._reply(message_id, text)
        except Exception as exc:  # noqa: BLE001 - at-most-once: a lost reply is not a failed job
            logger.warning("ingest: reply not queued (%s)", type(exc).__name__)

    def __call__(self, payload: dict[str, Any]) -> None:
        if self._store is None:
            raise JobError("file_store_unavailable")
        try:
            message_id = uuid.UUID(str(payload["message_id"]))
            name = payload["inbox_name"]
        except (KeyError, ValueError):
            raise PermanentJobError("bad_payload") from None
        if not inbox.valid_inbox_name(name):
            raise PermanentJobError("bad_inbox_name")
        message = self._repo.get_message(message_id)
        if message is None:
            raise PermanentJobError("message_missing")
        path = self._inbox / name

        try:
            fd = inbox.open_regular(path)
        except FileNotFoundError:
            if self._repo.has_link(message_id):
                return  # an earlier attempt already finished this one
            raise JobError("inbox_file_missing") from None
        except (OSError, inbox.IntakeError):
            inbox.delete_quiet(path)
            raise PermanentJobError("inbox_file_unusable") from None

        with os.fdopen(fd, "rb") as fh:
            too_big = os.fstat(fh.fileno()).st_size > inbox.MAX_FILE_BYTES  # before reading
            file_type, sha256, size = None, "", 0
            if not too_big:
                file_type = sniff(fh.read(64))
                fh.seek(0)
                sha256, size = hash_stream(fh)
        if too_big or size > inbox.MAX_FILE_BYTES:
            inbox.delete_quiet(path)
            self._say(message_id, REPLY_TOO_BIG)
            return
        if file_type is None:
            inbox.delete_quiet(path)
            self._say(message_id, REPLY_UNSUPPORTED)
            return

        existing = self._repo.find_by_sha(sha256)
        if existing is None:
            try:
                stored = self._store.put(path, sha256, size)
            except StoreError as exc:
                raise JobError(str(exc)) from None
            storage_key = stored.storage_key
        else:
            storage_key = existing.storage_key
        recorded = self._repo.record(message, sha256, storage_key, size, file_type.mime)
        inbox.delete_quiet(path)
        if recorded.link_new:
            self._say(message_id, self._text(recorded.doc, recorded.doc_new, file_type.label, size))
        logger.info(
            "ingest: message %s -> document %s (%s)",
            message_id,
            recorded.doc.id,
            "new" if recorded.doc_new else "duplicate",
        )

    def _text(self, doc: DocInfo, doc_new: bool, label: str, size: int) -> str:
        if doc_new:
            return reply_saved(label, size)
        return reply_already(doc.created_at, self._tz)

    def on_final_failure(self, job: JobRecord) -> None:
        """Ids only: tell the owner and remove the plaintext from the inbox."""
        try:
            message_id = uuid.UUID(str(job.payload["message_id"]))
        except (KeyError, ValueError):
            return
        name = job.payload.get("inbox_name")
        if inbox.valid_inbox_name(name):
            inbox.delete_quiet(self._inbox / name)
        self._say(message_id, REPLY_NOT_SAVED)
