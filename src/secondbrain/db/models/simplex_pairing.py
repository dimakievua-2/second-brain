from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Index, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from secondbrain.db.base import Base, IdMixin, TimestampMixin

PAIRING_KINDS = ("owner", "stranger")
PAIRING_STATES = ("requested", "invited", "connected", "expired", "cancelled", "failed")

# invitation_link is a one-time secret: set only while state = 'invited', never logged.


class SimplexPairing(IdMixin, TimestampMixin, Base):
    """Hand-off between the pairing CLI and the adapter thread (different processes)."""

    __tablename__ = "simplex_pairing"

    kind: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str | None] = mapped_column(Text, nullable=True)
    replace: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    state: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'requested'"))
    invitation_link: Mapped[str | None] = mapped_column(Text, nullable=True)
    conn_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("kind IN ('" + "','".join(PAIRING_KINDS) + "')", name="kind_valid"),
        CheckConstraint("state IN ('" + "','".join(PAIRING_STATES) + "')", name="state_valid"),
        Index(
            "uq_simplex_pairing_kind_active",
            "kind",
            unique=True,
            postgresql_where=text("state IN ('requested','invited')"),
        ),
    )
