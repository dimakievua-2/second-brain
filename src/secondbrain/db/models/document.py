from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Text, text
from sqlalchemy.dialects.postgresql import UUID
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


class MessageDocument(Base):
    """Link between an incoming message and the document it carried (many messages, one file)."""

    __tablename__ = "message_document"

    message_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("channel_message.id"), primary_key=True
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
