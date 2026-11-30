"""add durable live Telegram processing

Revision ID: 20260914_03
Revises: 20260914_02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20260914_03"
down_revision = "20260914_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "telegram_processing",
        sa.Column("sequence", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("raw_message_id", sa.String(length=36), nullable=False),
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["raw_message_id"], ["raw_telegram_message_versions.id"]),
        sa.PrimaryKeyConstraint("sequence"),
        sa.UniqueConstraint("raw_message_id"),
    )
    op.create_index(
        op.f("ix_telegram_processing_channel_id"), "telegram_processing", ["channel_id"]
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_telegram_processing_channel_id"), table_name="telegram_processing")
    op.drop_table("telegram_processing")
