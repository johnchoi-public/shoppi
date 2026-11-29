"""record when a customer checked in for a work order

- work_orders.checked_in_at: set by the "Checked In" button in the Today page's
  check-in box; NULL = the customer has not been checked in.

Revision ID: e5f7a9b1c3d4
Revises: d4e6f8a0b2c3
Create Date: 2026-11-29
"""
import sqlalchemy as sa
from alembic import op

revision = "e5f7a9b1c3d4"
down_revision = "d4e6f8a0b2c3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("work_orders", sa.Column("checked_in_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("work_orders", "checked_in_at")
