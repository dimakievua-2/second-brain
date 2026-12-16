"""Job queue storage: a Protocol (faked in unit tests) and the SQLAlchemy version.

Claim = one short transaction with `FOR UPDATE SKIP LOCKED`; handlers run outside of it.
`last_error` holds a class name and a fixed reason only, never text or file names.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import Job

# Lower runs first; kinds not listed run last. The owner waits for a draft card (`ai_extract`);
# a new file must not wait behind a long OCR job. A due reminder goes before everything.
KIND_PRIORITY: dict[str, int] = {
    "send_reminder": 0,
    "ai_extract": 1,
    "calendar_push": 2,
    "ingest_file": 3,
    "extract_text": 4,
}
UNKNOWN_KIND_PRIORITY = 5


def kind_priority(kind: str) -> int:
    return KIND_PRIORITY.get(kind, UNKNOWN_KIND_PRIORITY)


@dataclass(frozen=True)
class JobRecord:
    id: uuid.UUID
    kind: str
    payload: dict[str, Any]
    attempts: int  # including the current one


class JobStore(Protocol):
    def claim(self, now: datetime) -> JobRecord | None: ...
    def complete(self, job_id: uuid.UUID, now: datetime) -> None: ...
    def retry(self, job_id: uuid.UUID, run_after: datetime, error: str, now: datetime) -> None: ...
    def fail(self, job_id: uuid.UUID, error: str, now: datetime) -> None: ...
    def defer(
        self, job_id: uuid.UUID, now: datetime, run_after: datetime | None = None
    ) -> None: ...
    def recover_stale(self, now: datetime, older_than: timedelta) -> int: ...


def enqueue(
    session: Session, kind: str, payload: dict[str, Any], *, run_after: datetime | None = None
) -> uuid.UUID:
    """Add a pending job inside the caller's transaction. Payloads carry ids only."""
    job = Job(kind=kind, payload=payload)
    if run_after is not None:
        job.run_after = run_after
    session.add(job)
    session.flush()
    return job.id


class SqlJobStore:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._sf = factory

    def claim(self, now: datetime) -> JobRecord | None:
        with self._sf.begin() as s:
            job = s.scalars(
                select(Job)
                .where(Job.status == "pending", Job.run_after <= now)
                .order_by(
                    case(KIND_PRIORITY, value=Job.kind, else_=UNKNOWN_KIND_PRIORITY),
                    Job.run_after,
                    Job.created_at,
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if job is None:
                return None
            job.status = "running"
            job.locked_at = now
            job.attempts += 1
            job.updated_at = now
            return JobRecord(job.id, job.kind, dict(job.payload or {}), job.attempts)

    def complete(self, job_id: uuid.UUID, now: datetime) -> None:
        self._set(job_id, now, status="done", locked_at=None, last_error=None)

    def retry(self, job_id: uuid.UUID, run_after: datetime, error: str, now: datetime) -> None:
        self._set(
            job_id, now, status="pending", locked_at=None, run_after=run_after, last_error=error
        )

    def fail(self, job_id: uuid.UUID, error: str, now: datetime) -> None:
        self._set(job_id, now, status="failed", locked_at=None, last_error=error)

    def defer(self, job_id: uuid.UUID, now: datetime, run_after: datetime | None = None) -> None:
        """Back to pending, due at `run_after` (default now); gives back the claimed attempt."""
        self._set(
            job_id,
            now,
            status="pending",
            locked_at=None,
            run_after=run_after or now,
            attempts=func.greatest(Job.attempts - 1, 0),
        )

    def recover_stale(self, now: datetime, older_than: timedelta) -> int:
        with self._sf.begin() as s:
            res = s.execute(
                update(Job)
                .where(Job.status == "running", Job.locked_at < now - older_than)
                .values(status="pending", locked_at=None, updated_at=now)
            )
            return res.rowcount

    def _set(self, job_id: uuid.UUID, now: datetime, **values: Any) -> None:
        with self._sf.begin() as s:
            s.execute(update(Job).where(Job.id == job_id).values(updated_at=now, **values))
