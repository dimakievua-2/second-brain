"""capture and ai_execution (text message -> draft -> confirmed)

Revision ID: 0006_capture
Revises: 0005_document_pages
Create Date: 2026-12-10

The downgrade drops both tables (ai_execution first) and their data.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006_capture"
down_revision: str | None = "0005_document_pages"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = (
    "received",
    "extracting",
    "awaiting_confirmation",
    "confirmed",
    "rejected",
    "superseded",
    "failed",
    "ignored",
)


def upgrade() -> None:
    op.create_table(
        "capture",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("extraction", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("all_day", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("needs", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "correction_message_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('" + "','".join(STATUSES) + "')", name=op.f("ck_capture_status_valid")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name=op.f("fk_capture_user_id_app_user")
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["channel_message.id"],
            name=op.f("fk_capture_message_id_channel_message"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_capture"),
    )
    op.create_index(
        "ix_capture_user_id_status_created_at", "capture", ["user_id", "status", "created_at"]
    )
    op.create_table(
        "ai_execution",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
        ),
        sa.Column("capture_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("route", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("valid_output", sa.Boolean(), nullable=False),
        sa.Column("first_try_valid", sa.Boolean(), nullable=False),
        sa.Column("prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("eval_tokens", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("route IN ('local')", name=op.f("ck_ai_execution_route_valid")),
        sa.CheckConstraint(
            "error IS NULL OR error IN ('invalid_output','timeout','unavailable')",
            name=op.f("ck_ai_execution_error_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["capture_id"], ["capture.id"], name=op.f("fk_ai_execution_capture_id_capture")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_ai_execution"),
    )
    op.create_index("ix_ai_execution_capture_id", "ai_execution", ["capture_id"])


def downgrade() -> None:
    op.drop_index("ix_ai_execution_capture_id", table_name="ai_execution")
    op.drop_table("ai_execution")
    op.drop_index("ix_capture_user_id_status_created_at", table_name="capture")
    op.drop_table("capture")
