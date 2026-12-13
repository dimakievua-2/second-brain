"""event, prep_item, event_document, reminder (a confirmed capture becomes an event)

Revision ID: 0007_events
Revises: 0006_capture
Create Date: 2026-12-13

The downgrade drops all four tables (reminder, event_document, prep_item, event) and their data.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_events"
down_revision: str | None = "0006_capture"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column:
    return sa.Column(
        "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
    )


def _ts(name: str) -> sa.Column:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "event",
        _id(),
        sa.Column("capture_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("all_day", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("organisation", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), server_default=sa.text("'confirmed'"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(
            "status IN ('confirmed','cancelled')", name=op.f("ck_event_status_valid")
        ),
        sa.ForeignKeyConstraint(
            ["capture_id"], ["capture.id"], name=op.f("fk_event_capture_id_capture")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name=op.f("fk_event_user_id_app_user")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_event"),
        sa.UniqueConstraint("capture_id", name=op.f("uq_event_capture_id")),
    )
    op.create_index("ix_event_user_id_starts_at", "event", ["user_id", "starts_at"])

    op.create_table(
        "prep_item",
        _id(),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("done", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint("char_length(text) <= 200", name=op.f("ck_prep_item_text_len")),
        sa.ForeignKeyConstraint(
            ["event_id"], ["event.id"], name=op.f("fk_prep_item_event_id_event")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_prep_item"),
    )
    op.create_index("ix_prep_item_event_id_sort_order", "prep_item", ["event_id", "sort_order"])

    op.create_table(
        "event_document",
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        _ts("created_at"),
        sa.CheckConstraint("role IN ('source')", name=op.f("ck_event_document_role_valid")),
        sa.ForeignKeyConstraint(
            ["event_id"], ["event.id"], name=op.f("fk_event_document_event_id_event")
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["document.id"], name=op.f("fk_event_document_document_id_document")
        ),
        sa.PrimaryKeyConstraint("event_id", "document_id", name="pk_event_document"),
    )
    op.create_index("ix_event_document_document_id", "event_document", ["document_id"])

    op.create_table(
        "reminder",
        _id(),
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("remind_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'scheduled'"), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        _ts("created_at"),
        _ts("updated_at"),
        sa.CheckConstraint(
            "kind IN ('evening_before','before')", name=op.f("ck_reminder_kind_valid")
        ),
        sa.CheckConstraint(
            "status IN ('scheduled','sent','late','skipped','cancelled')",
            name=op.f("ck_reminder_status_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["event.id"], name=op.f("fk_reminder_event_id_event")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_reminder"),
        sa.UniqueConstraint("event_id", "kind", name=op.f("uq_reminder_event_id")),
    )
    op.create_index("ix_reminder_status_remind_at", "reminder", ["status", "remind_at"])


def downgrade() -> None:
    op.drop_index("ix_reminder_status_remind_at", table_name="reminder")
    op.drop_table("reminder")
    op.drop_index("ix_event_document_document_id", table_name="event_document")
    op.drop_table("event_document")
    op.drop_index("ix_prep_item_event_id_sort_order", table_name="prep_item")
    op.drop_table("prep_item")
    op.drop_index("ix_event_user_id_starts_at", table_name="event")
    op.drop_table("event")
