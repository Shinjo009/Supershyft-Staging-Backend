"""Add S3 object-key fields for Blood and Bio-AI reports.

Revision ID: 0222_reports_s3_object_keys
Revises: 0221_booking_fulfillment_status

Existing report URL fields remain unchanged.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect, text

revision = "0222_reports_s3_object_keys"
down_revision = "0221_booking_fulfillment_status"
branch_labels = None
depends_on = None


def _column_exists(
    inspector: sa.Inspector,
    table_name: str,
    column_name: str,
) -> bool:
    if table_name not in inspector.get_table_names():
        return False

    return any(
        column["name"] == column_name
        for column in inspector.get_columns(table_name)
    )


def upgrade() -> None:
    connection = op.get_bind()
    inspector = inspect(connection)

    if not _column_exists(
        inspector,
        "participant_blood_bookings",
        "diagnostic_report_s3_key",
    ):
        op.add_column(
            "participant_blood_bookings",
            sa.Column("diagnostic_report_s3_key", sa.Text(), nullable=True),
        )

    inspector = inspect(connection)

    if not _column_exists(
        inspector,
        "individual_health_report",
        "report_s3_key",
    ):
        op.add_column(
            "individual_health_report",
            sa.Column("report_s3_key", sa.Text(), nullable=True),
        )


def downgrade() -> None:
    connection = op.get_bind()
    inspector = inspect(connection)

    if _column_exists(
        inspector,
        "individual_health_report",
        "report_s3_key",
    ):
        populated = connection.execute(
            text(
                "SELECT EXISTS ("
                "SELECT 1 FROM individual_health_report "
                "WHERE report_s3_key IS NOT NULL"
                ")"
            )
        ).scalar()

        if populated:
            raise RuntimeError(
                "Cannot downgrade: individual_health_report contains S3 keys."
            )

        op.drop_column("individual_health_report", "report_s3_key")

    inspector = inspect(connection)

    if _column_exists(
        inspector,
        "participant_blood_bookings",
        "diagnostic_report_s3_key",
    ):
        populated = connection.execute(
            text(
                "SELECT EXISTS ("
                "SELECT 1 FROM participant_blood_bookings "
                "WHERE diagnostic_report_s3_key IS NOT NULL"
                ")"
            )
        ).scalar()

        if populated:
            raise RuntimeError(
                "Cannot downgrade: participant_blood_bookings contains S3 keys."
            )

        op.drop_column(
            "participant_blood_bookings",
            "diagnostic_report_s3_key",
        )
