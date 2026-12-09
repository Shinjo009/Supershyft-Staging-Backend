"""Add ops_camp_crew and expert_camp_crew to employee_department_enum."""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0222_camp_crew_departments"
down_revision = "0221_booking_fulfillment_status"
branch_labels = None
depends_on = None

_DEPARTMENT_ENUM = "employee_department_enum"


def upgrade() -> None:
    op.execute(text(f"ALTER TYPE {_DEPARTMENT_ENUM} ADD VALUE IF NOT EXISTS 'ops_camp_crew'"))
    op.execute(text(f"ALTER TYPE {_DEPARTMENT_ENUM} ADD VALUE IF NOT EXISTS 'expert_camp_crew'"))


def downgrade() -> None:
    pass