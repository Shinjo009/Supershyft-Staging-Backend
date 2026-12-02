"""Add booking fulfillment tracking on engagement_participants.

Revision ID: 0221_booking_fulfillment_status
Revises: 0220_cmd_overview_count_indexes
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0221_booking_fulfillment_status"
down_revision = "0220_cmd_overview_count_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "engagement_participants",
        sa.Column("booking_fulfillment_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "engagement_participants",
        sa.Column(
            "booking_fulfillment_attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "engagement_participants",
        sa.Column("booking_fulfillment_error", sa.Text(), nullable=True),
    )
    op.add_column(
        "engagement_participants",
        sa.Column("booking_fulfillment_updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("engagement_participants", "booking_fulfillment_updated_at")
    op.drop_column("engagement_participants", "booking_fulfillment_error")
    op.drop_column("engagement_participants", "booking_fulfillment_attempts")
    op.drop_column("engagement_participants", "booking_fulfillment_status")