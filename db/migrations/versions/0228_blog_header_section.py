"""Add posts.header_section: coloured title area with an optional side image.

Revision ID: 0228_blog_header_section
Revises: 0227_blood_booking_pending_slot
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0228_blog_header_section"
down_revision = "0227_blood_booking_pending_slot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("posts", sa.Column("header_section", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("posts", "header_section")
