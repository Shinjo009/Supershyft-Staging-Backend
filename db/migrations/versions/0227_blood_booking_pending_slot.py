"""Pending reschedule slot and unconfirmed provider booking id on participant_blood_bookings.

Revision ID: 0227_blood_booking_pending_slot
Revises: 0226_users_consent_nullable
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision = "0227_blood_booking_pending_slot"
down_revision = "0226_users_consent_nullable"
branch_labels = None
depends_on = None

_TABLE = "participant_blood_bookings"
_COLUMNS = (
    ("pending_collection_date", sa.Date()),
    ("pending_collection_time", sa.Time()),
    ("pending_collection_time_slot_id", sa.String()),
    ("unconfirmed_booking_id", sa.String()),
)


def _existing_columns() -> set[str]:
    inspector = inspect(op.get_bind())
    if _TABLE not in inspector.get_table_names():
        return set()
    return {col["name"] for col in inspector.get_columns(_TABLE)}


def upgrade() -> None:
    existing = _existing_columns()
    for name, col_type in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, col_type, nullable=True))


def downgrade() -> None:
    existing = _existing_columns()
    for name, _ in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
