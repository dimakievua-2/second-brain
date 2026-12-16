"""event: Google Calendar ids (four nullable columns)

Revision ID: 0008_event_google
Revises: 0007_events
Create Date: 2026-12-16

The downgrade drops the four `google_*` columns of `event` and the values in them (the link to
the Google event). Nothing else is touched.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_event_google"
down_revision: str | None = "0007_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("event", sa.Column("google_calendar_id", sa.Text(), nullable=True))
    op.add_column("event", sa.Column("google_event_id", sa.Text(), nullable=True))
    op.add_column("event", sa.Column("google_etag", sa.Text(), nullable=True))
    op.add_column("event", sa.Column("google_synced_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("event", "google_synced_at")
    op.drop_column("event", "google_etag")
    op.drop_column("event", "google_event_id")
    op.drop_column("event", "google_calendar_id")
