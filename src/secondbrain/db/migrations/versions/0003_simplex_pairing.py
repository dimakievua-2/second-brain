"""simplex_pairing

Revision ID: 0003_simplex_pairing
Revises: 0002_channel_message
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_simplex_pairing"
down_revision: str | None = "0002_channel_message"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "simplex_pairing",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), server_default=sa.text("uuidv7()"), nullable=False
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("replace", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("state", sa.Text(), server_default=sa.text("'requested'"), nullable=False),
        sa.Column("invitation_link", sa.Text(), nullable=True),
        sa.Column("conn_id", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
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
            "kind IN ('owner','stranger')", name=op.f("ck_simplex_pairing_kind_valid")
        ),
        sa.CheckConstraint(
            "state IN ('requested','invited','connected','expired','cancelled','failed')",
            name=op.f("ck_simplex_pairing_state_valid"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_simplex_pairing"),
    )
    op.create_index(
        "uq_simplex_pairing_kind_active",
        "simplex_pairing",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("state IN ('requested','invited')"),
    )


def downgrade() -> None:
    op.drop_index("uq_simplex_pairing_kind_active", table_name="simplex_pairing")
    op.drop_table("simplex_pairing")
