"""Indexes for command overview heavy count SQL paths.

Revision ID: 0220_cmd_overview_count_indexes
Revises: 0219_partners_phone_role_unique

Safe on existing data: CREATE INDEX IF NOT EXISTS / DROP INDEX IF EXISTS.
"""

from __future__ import annotations

from alembic import op

revision = "0220_cmd_overview_count_indexes"
down_revision = "0219_partners_phone_role_unique"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_assessment_instances_assigned_at "
        "ON assessment_instances (assigned_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_assessment_instances_engagement_user "
        "ON assessment_instances (engagement_id, user_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_acp_instance_completed_at "
        "ON assessment_category_progress (assessment_instance_id, completed_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_pbb_curr_booking_lookup "
        "ON participant_blood_bookings (engagement_participant_id, status, relation, collected_at DESC NULLS LAST, id DESC)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_pbb_curr_booking_lookup")
    op.execute("DROP INDEX IF EXISTS ix_acp_instance_completed_at")
    op.execute("DROP INDEX IF EXISTS ix_assessment_instances_engagement_user")
    op.execute("DROP INDEX IF EXISTS ix_assessment_instances_assigned_at")
