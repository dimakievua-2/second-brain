from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin, TimestampMixin

TEXT_STATUSES = ("pending", "done", "failed", "none")


class Document(IdMixin, TimestampMixin, Base):
    """One stored file. The content lives encrypted under `storage_key`; names are metadata only."""

    __tablename__ = "document"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app_user.id"), nullable=False
    )
    sha256: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime: Mapped[str] = mapped_column(Text, nullable=False)
    original_filename: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    text_status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex"),
        CheckConstraint(
            "original_filename IS NULL OR char_length(original_filename) <= 255",
            name="original_filename_len",
        ),
        CheckConstraint(
            "text_status IN ('" + "','".join(TEXT_STATUSES) + "')", name="text_status_valid"
        ),
        CheckConstraint("size_bytes >= 0", name="size_nonneg"),
    )


PAGE_METHODS = ("native", "ocr")
PAGE_NOTES = ("ocr_failed", "ocr_skipped_limit", "ocr_retry")


class DocumentPage(IdMixin, TimestampMixin, Base):
    """The text of one page (or one photo). `note` is a reason code, never text."""

    __tablename__ = "document_page"

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id"), nullable=False
    )
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float(24), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    tsv: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('simple', text)", persisted=True)
    )

    __table_args__ = (
        UniqueConstraint("document_id", "page_no"),
        CheckConstraint("page_no >= 1", name="page_no_positive"),
        CheckConstraint("method IN ('native','ocr')", name="method_valid"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 100)",
            name="confidence_range",
        ),
        CheckConstraint("method = 'ocr' OR confidence IS NULL", name="confidence_ocr_only"),
        CheckConstraint(
            "note IS NULL OR note IN ('ocr_failed','ocr_skipped_limit','ocr_retry')",
            name="note_valid",
        ),
        Index("ix_document_page_tsv", "tsv", postgresql_using="gin"),
        Index(
            "ix_document_page_text_trgm",
            "text",
            postgresql_using="gin",
            postgresql_ops={"text": "gin_trgm_ops"},
        ),
    )


class MessageDocument(Base):
    """Link between an incoming message and the document it carried (many messages, one file)."""

    __tablename__ = "message_document"
    __table_args__ = (Index("ix_message_document_document_id", "document_id"),)

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("channel_message.id"), primary_key=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
