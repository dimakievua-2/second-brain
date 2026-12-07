from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin, TimestampMixin


class AppUser(IdMixin, TimestampMixin, Base):
    __tablename__ = "app_user"

    display_name: Mapped[str] = mapped_column(nullable=False)
    timezone: Mapped[str] = mapped_column(nullable=False, server_default=text("'Europe/Berlin'"))
    simplex_contact_id: Mapped[str | None] = mapped_column(nullable=True)
    default_reminders: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_app_user_simplex_contact_id",
            "simplex_contact_id",
            unique=True,
            postgresql_where=text("simplex_contact_id IS NOT NULL"),
        ),
    )
