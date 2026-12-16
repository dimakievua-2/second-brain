from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin, TimestampMixin

EVENT_STATUSES = ("confirmed", "cancelled")
REMINDER_KINDS = ("evening_before", "before")
REMINDER_STATUSES = ("scheduled", "sent", "late", "skipped", "cancelled")
PREP_TEXT_MAX = 200


def _in(values: tuple[str, ...]) -> str:
    return "('" + "','".join(values) + "')"


class Event(IdMixin, TimestampMixin, Base):
    """A confirmed event, written when the owner says yes to a capture. Text stays in the DB."""

    __tablename__ = "event"

    capture_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("capture.id"), nullable=False, unique=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app_user.id"), nullable=False
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    all_day: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sql_text("false"))
    location: Mapped[str | None] = mapped_column(Text, nullable=True)
    organisation: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=sql_text("'confirmed'")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    google_calendar_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    google_event_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    google_etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    google_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint("status IN " + _in(EVENT_STATUSES), name="status_valid"),
        Index("ix_event_user_id_starts_at", "user_id", "starts_at"),
    )


class PrepItem(IdMixin, TimestampMixin, Base):
    __tablename__ = "prep_item"

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("event.id"), nullable=False
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    done: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sql_text("false"))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        CheckConstraint(f"char_length(text) <= {PREP_TEXT_MAX}", name="text_len"),
        Index("ix_prep_item_event_id_sort_order", "event_id", "sort_order"),
    )


class EventDocument(Base):
    """Link between an event and a document (the file the event came from)."""

    __tablename__ = "event_document"
    __table_args__ = (
        CheckConstraint("role IN ('source')", name="role_valid"),
        Index("ix_event_document_document_id", "document_id"),
    )

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("event.id"), primary_key=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id"), primary_key=True
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )


class Reminder(IdMixin, TimestampMixin, Base):
    __tablename__ = "reminder"

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("event.id"), nullable=False
    )
    remind_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=sql_text("'scheduled'")
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("kind IN " + _in(REMINDER_KINDS), name="kind_valid"),
        CheckConstraint("status IN " + _in(REMINDER_STATUSES), name="status_valid"),
        UniqueConstraint("event_id", "kind"),
        Index("ix_reminder_status_remind_at", "status", "remind_at"),
    )
