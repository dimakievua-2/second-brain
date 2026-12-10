"""In-memory fakes for document and job tests. Sample content is hand-written."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from secondbrain.modules.documents.keyring import KeyringError
from secondbrain.modules.documents.repo import DocInfo, MessageInfo, Recorded
from secondbrain.modules.jobs.store import JobRecord, kind_priority

PDF_BYTES = b"%PDF-1.7\nhello document\n%%EOF\n"
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 40
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
T0 = datetime(2026, 12, 8, 23, 30, tzinfo=UTC)  # 00:30 on 2026-12-09 in Berlin


class FakeCrypto:
    """Reversible stand-in for GPG: 'ENC:' + reversed bytes. Counts calls."""

    def __init__(self) -> None:
        self.encrypts = 0
        self.fail_encrypt = False

    def encrypt(self, src, dest: Path) -> None:
        if self.fail_encrypt:
            raise KeyringError("encrypt_failed")
        self.encrypts += 1
        data = b""
        while chunk := src.read(7):  # small chunks: exercises the streaming path
            data += chunk
        dest.write_bytes(b"ENC:" + data[::-1])

    def decrypt(self, path: Path) -> bytes:
        raw = path.read_bytes()
        if not raw.startswith(b"ENC:"):
            raise KeyringError("decrypt_failed")
        return raw[4:][::-1]


class FakeRepo:
    def __init__(self) -> None:
        self.messages: dict[uuid.UUID, MessageInfo] = {}
        self.docs: dict[str, DocInfo] = {}
        self.links: set[tuple[uuid.UUID, uuid.UUID]] = set()
        self.names: dict[uuid.UUID, str | None] = {}  # document id -> original filename

    def add_message(self, file_name: str | None = None) -> MessageInfo:
        m = MessageInfo(uuid.uuid4(), uuid.uuid4(), file_name)
        self.messages[m.id] = m
        return m

    def get_message(self, message_id):
        return self.messages.get(message_id)

    def has_link(self, message_id):
        return any(m == message_id for m, _ in self.links)

    def find_by_sha(self, sha256):
        return self.docs.get(sha256)

    def record(self, message, sha256, storage_key, size_bytes, mime):
        doc = self.docs.get(sha256)
        new = doc is None
        if doc is None:
            doc = DocInfo(uuid.uuid4(), sha256, storage_key, size_bytes, mime, T0)
            self.docs[sha256] = doc
            self.names[doc.id] = message.file_name
        link = (message.id, doc.id)
        link_new = link not in self.links
        self.links.add(link)
        return Recorded(doc, new, link_new)

    def get(self, document_id):
        return next((d for d in self.docs.values() if d.id == document_id), None)

    def list_ids(self):
        return [d.id for d in self.docs.values()]


class FakeJobStore:
    def __init__(self) -> None:
        self.jobs: dict[uuid.UUID, dict] = {}

    def add(
        self, kind: str, payload: dict | None = None, run_after=T0, status="pending"
    ) -> uuid.UUID:
        job_id = uuid.uuid4()
        self.jobs[job_id] = {
            "kind": kind,
            "payload": payload or {},
            "status": status,
            "run_after": run_after,
            "attempts": 0,
            "last_error": None,
            "locked_at": None,
        }
        return job_id

    def claim(self, now):
        due = [
            (kind_priority(j["kind"]), j["run_after"], i)
            for i, j in self.jobs.items()
            if j["status"] == "pending" and j["run_after"] <= now
        ]
        if not due:
            return None
        job_id = min(due)[2]
        job = self.jobs[job_id]
        job.update(status="running", locked_at=now, attempts=job["attempts"] + 1)
        return JobRecord(job_id, job["kind"], dict(job["payload"]), job["attempts"])

    def complete(self, job_id, now):
        self.jobs[job_id].update(status="done", locked_at=None, last_error=None)

    def retry(self, job_id, run_after, error, now):
        self.jobs[job_id].update(
            status="pending", locked_at=None, run_after=run_after, last_error=error
        )

    def fail(self, job_id, error, now):
        self.jobs[job_id].update(status="failed", locked_at=None, last_error=error)

    def defer(self, job_id, now, run_after=None):
        job = self.jobs[job_id]
        job.update(
            status="pending",
            locked_at=None,
            run_after=run_after or now,
            attempts=max(job["attempts"] - 1, 0),
        )

    def recover_stale(self, now, older_than: timedelta):
        n = 0
        for job in self.jobs.values():
            if job["status"] == "running" and job["locked_at"] < now - older_than:
                job.update(status="pending", locked_at=None)
                n += 1
        return n
