"""Remove family.gift_sent / family.gift_received bindings and deactivate legacy gift services.

Revision ID: 0224_remove_family_gift_events
Revises: 0223_reports_s3_object_keys
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0224_remove_family_gift_events"
down_revision = "0223_reports_s3_object_keys"
branch_labels = None
depends_on = None

_FAMILY_GIFT_EVENTS = ("family.gift_sent", "family.gift_received")

_LEGACY_GIFT_SERVICE_KEYS = (
    "family-onboard-sender-whatsapp",
    "family-onboard-sender-email",
    "family-onboard-receiver-whatsapp",
    "family-onboard-receiver-email",
)


def upgrade() -> None:
    conn = op.get_bind()
    for code in _FAMILY_GIFT_EVENTS:
        conn.execute(
            sa.text("DELETE FROM notification_events WHERE event_code = :code"),
            {"code": code},
        )
        conn.execute(
            sa.text("DELETE FROM engagement_notifications WHERE event_code = :code"),
            {"code": code},
        )
    for sk in _LEGACY_GIFT_SERVICE_KEYS:
        conn.execute(
            sa.text(
                "UPDATE notification_services SET is_active = false WHERE service_key = :sk"
            ),
            {"sk": sk},
        )


def downgrade() -> None:
    conn = op.get_bind()
    for sk in _LEGACY_GIFT_SERVICE_KEYS:
        conn.execute(
            sa.text(
                "UPDATE notification_services SET is_active = true WHERE service_key = :sk"
            ),
            {"sk": sk},
        )
    # Global bindings from 0189 are not re-inserted here; restore via admin if needed.