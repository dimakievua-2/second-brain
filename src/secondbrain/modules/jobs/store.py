"""Job queue storage: a Protocol (faked in unit tests) and the SQLAlchemy version.

Claim = one short transaction with `FOR UPDATE SKIP LOCKED`; handlers run outside of it.
`last_error` holds a class name and a fixed reason only, never text or file names.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from secondbrain.db.models import Job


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
    def recover_stale(self, now: datetime, older_than: timedelta) -> int: ...


def enqueue(session: Session, kind: str, payload: dict[str, Any]) -> uuid.UUID:
    """Add a pending job inside the caller's transaction. Payloads carry ids only."""
    job = Job(kind=kind, payload=payload)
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
                .order_by(Job.run_after)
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
