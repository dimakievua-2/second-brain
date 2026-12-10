from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin, TimestampMixin

CAPTURE_STATUSES = (
    "received",
    "extracting",
    "awaiting_confirmation",
    "confirmed",
    "rejected",
    "superseded",
    "failed",
    "ignored",
)

AI_ERRORS = ("invalid_output", "timeout", "unavailable")


class Capture(IdMixin, TimestampMixin, Base):
    """One text message that went to the model, and the draft it may have produced.

    `extraction` holds personal text: it stays in the database, never in logs.
    """

    __tablename__ = "capture"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app_user.id"), nullable=False
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("channel_message.id"), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    extraction: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    # The NeedsQuestion reason code (never text).
    needs: Mapped[str | None] = mapped_column(Text, nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    correction_message_ids: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('" + "','".join(CAPTURE_STATUSES) + "')", name="status_valid"),
        Index("ix_capture_user_id_status_created_at", "user_id", "status", "created_at"),
    )


class AiExecution(IdMixin, Base):
    """One model call: numbers and a fixed error code only. Never text."""

    __tablename__ = "ai_execution"

    capture_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("capture.id"), nullable=False
    )
    route: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    valid_output: Mapped[bool] = mapped_column(Boolean, nullable=False)
    first_try_valid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    eval_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint("route IN ('local')", name="route_valid"),
        CheckConstraint(
            "error IS NULL OR error IN ('" + "','".join(AI_ERRORS) + "')", name="error_valid"
        ),
        Index("ix_ai_execution_capture_id", "capture_id"),
    )
