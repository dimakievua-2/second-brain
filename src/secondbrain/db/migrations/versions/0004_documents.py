"""documents: document, message_document, channel_message.file_name

Revision ID: 0004_documents
Revises: 0003_simplex_pairing
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_documents"
down_revision: str | None = "0003_simplex_pairing"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("channel_message", sa.Column("file_name", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_channel_message_file_name_len"),
        "channel_message",
        "file_name IS NULL OR char_length(file_name) <= 255",
    )

    op.create_table(
        "document",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("mime", sa.Text(), nullable=False),
        sa.Column("original_filename", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("text_status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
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
        sa.CheckConstraint("sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_document_sha256_hex")),
        sa.CheckConstraint(
            "original_filename IS NULL OR char_length(original_filename) <= 255",
            name=op.f("ck_document_original_filename_len"),
        ),
        sa.CheckConstraint(
            "text_status IN ('pending','done','failed','none')",
            name=op.f("ck_document_text_status_valid"),
        ),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_document_size_nonneg")),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name=op.f("fk_document_user_id_app_user")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document"),
        sa.UniqueConstraint("sha256", name=op.f("uq_document_sha256")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_document_storage_key")),
    )

    op.create_table(
        "message_document",
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["message_id"],
            ["channel_message.id"],
            name=op.f("fk_message_document_message_id_channel_message"),
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["document.id"], name=op.f("fk_message_document_document_id_document")
        ),
        sa.PrimaryKeyConstraint("message_id", "document_id", name="pk_message_document"),
    )


def downgrade() -> None:
    op.drop_table("message_document")
    op.drop_table("document")
    op.drop_constraint(op.f("ck_channel_message_file_name_len"), "channel_message", type_="check")
    op.drop_column("channel_message", "file_name")
