"""document_page (text per page, full-text + trigram indexes), message_document(document_id) index

Revision ID: 0005_document_pages
Revises: 0004_documents
Create Date: 2026-12-10

The downgrade keeps the `pg_trgm` extension (it is created by 0001 and may be used elsewhere).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_document_pages"
down_revision: str | None = "0004_documents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.create_table(
        "document_page",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
        ),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("page_no", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("method", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(24), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('simple', text)", persisted=True),
            nullable=False,
        ),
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
        sa.CheckConstraint("page_no >= 1", name=op.f("ck_document_page_page_no_positive")),
        sa.CheckConstraint(
            "method IN ('native','ocr')", name=op.f("ck_document_page_method_valid")
        ),
        sa.CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 100)",
            name=op.f("ck_document_page_confidence_range"),
        ),
        sa.CheckConstraint(
            "method = 'ocr' OR confidence IS NULL",
            name=op.f("ck_document_page_confidence_ocr_only"),
        ),
        sa.CheckConstraint(
            "note IS NULL OR note IN ('ocr_failed','ocr_skipped_limit','ocr_retry')",
            name=op.f("ck_document_page_note_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["document_id"], ["document.id"], name=op.f("fk_document_page_document_id_document")
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_page"),
        sa.UniqueConstraint("document_id", "page_no", name=op.f("uq_document_page_document_id")),
    )
    op.create_index("ix_document_page_tsv", "document_page", ["tsv"], postgresql_using="gin")
    op.create_index(
        "ix_document_page_text_trgm",
        "document_page",
        ["text"],
        postgresql_using="gin",
        postgresql_ops={"text": "gin_trgm_ops"},
    )
    op.create_index("ix_message_document_document_id", "message_document", ["document_id"])


def downgrade() -> None:
    op.drop_index("ix_message_document_document_id", table_name="message_document")
    op.drop_index("ix_document_page_text_trgm", table_name="document_page")
    op.drop_index("ix_document_page_tsv", table_name="document_page")
    op.drop_table("document_page")
