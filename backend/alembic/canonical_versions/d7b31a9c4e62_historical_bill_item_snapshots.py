"""Preserve the original product identity on bill items.

Revision ID: d7b31a9c4e62
Revises: c8f0a2d4e6b1

Older bills deliberately retain NULL: current catalog data cannot reliably
reconstruct the item descriptions recorded when those bills were created.
"""

from alembic import op
import sqlalchemy as sa


revision = "d7b31a9c4e62"
down_revision = "c8f0a2d4e6b1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "bill_items",
        sa.Column("receipt_product_name", sa.String(200), nullable=True),
        schema="public",
    )
    op.add_column(
        "bill_items",
        sa.Column("receipt_size", sa.String(20), nullable=True),
        schema="public",
    )
    op.add_column(
        "bill_items",
        sa.Column("receipt_color", sa.String(50), nullable=True),
        schema="public",
    )


def downgrade():
    raise RuntimeError(
        "Historical bill item identity snapshots must not be deleted by a downgrade."
    )
