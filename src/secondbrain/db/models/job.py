from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin, TimestampMixin

JOB_STATUSES = ("pending", "running", "done", "failed", "cancelled")

# Must never hold document or message text, only short technical reasons.
LAST_ERROR_COMMENT = "Short technical error only. Must never hold document or message text."


class Job(IdMixin, TimestampMixin, Base):
    """Queue table (no deleted_at: queue, not user data)."""

    __tablename__ = "job"

    kind: Mapped[str] = mapped_column(nullable=False)
    payload: Mapped[Any] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(nullable=False, server_default=text("'pending'"))
    run_after: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    attempts: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(nullable=True, comment=LAST_ERROR_COMMENT)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('" + "','".join(JOB_STATUSES) + "')",
            name="status_valid",
        ),
        Index("ix_job_status_run_after", "status", "run_after"),
    )
