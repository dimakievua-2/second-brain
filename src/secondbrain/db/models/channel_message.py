from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin

CHANNELS = ("simplex", "web", "mail")
DIRECTIONS = ("in", "out")


class ChannelMessage(IdMixin, Base):
    """Append-only message log (no updated_at/deleted_at). The text is never logged."""

    __tablename__ = "channel_message"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app_user.id"), nullable=False
    )
    channel: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Sender's file name: metadata only, sanitised by the adapter, never a path, never logged.
    file_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )

    __table_args__ = (
        CheckConstraint("channel IN ('" + "','".join(CHANNELS) + "')", name="channel_valid"),
        CheckConstraint("direction IN ('" + "','".join(DIRECTIONS) + "')", name="direction_valid"),
        CheckConstraint("file_name IS NULL OR char_length(file_name) <= 255", name="file_name_len"),
        Index(
            "uq_channel_message_channel_external_id",
            "channel",
            "external_id",
            unique=True,
            postgresql_where=sql_text("external_id IS NOT NULL"),
        ),
        Index("ix_channel_message_user_id_received_at", "user_id", "received_at"),
    )
