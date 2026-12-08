"""channel_message

Revision ID: 0002_channel_message
Revises: 0001_foundation
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_channel_message"
down_revision: str | None = "0001_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "channel_message",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("channel", sa.Text(), nullable=False),
        sa.Column("direction", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "channel IN ('simplex','web','mail')", name=op.f("ck_channel_message_channel_valid")
        ),
        sa.CheckConstraint(
            "direction IN ('in','out')", name=op.f("ck_channel_message_direction_valid")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"], name="fk_channel_message_user_id_app_user"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_channel_message"),
    )
    op.create_index(
        "uq_channel_message_channel_external_id",
        "channel_message",
        ["channel", "external_id"],
        unique=True,
        postgresql_where=sa.text("external_id IS NOT NULL"),
    )
    op.create_index(
        "ix_channel_message_user_id_received_at", "channel_message", ["user_id", "received_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_channel_message_user_id_received_at", table_name="channel_message")
    op.drop_index("uq_channel_message_channel_external_id", table_name="channel_message")
    op.drop_table("channel_message")
