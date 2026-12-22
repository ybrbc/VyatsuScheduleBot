"""Increase the maximum length of room names.

Some schedule sources can provide room values containing links or other
metadata, which do not fit into the original 50-character column.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = "20260904_01"
down_revision = "20260903_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "rooms",
        "name",
        existing_type=sa.String(length=50),
        type_=sa.String(length=255),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "rooms",
        "name",
        existing_type=sa.String(length=255),
        type_=sa.String(length=50),
        existing_nullable=False,
    )
