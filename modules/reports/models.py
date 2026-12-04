"""Reports module models.

Schema must match `instructions/db-schema.txt`.
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.types import JSON

from db.base import Base
from db.column_types import ReportsSyncStatusColumn, STATUS_REPORTS_SYNC, status_server_default


class IndividualHealthReport(Base):
    """SQLAlchemy model for `individual_health_report` table.

    One row per assessment instance when ``assessment_instance_id`` is set.
    Rows with null ``assessment_instance_id`` are allowed (e.g. blood retention).
    """

    __tablename__ = "individual_health_report"
    __table_args__ = (
        Index("ix_ihr_user_engagement", "user_id", "engagement_id"),
        Index(
            "uq_ihr_assessment_instance_id",
            "assessment_instance_id",
            unique=True,
            postgresql_where=text("assessment_instance_id IS NOT NULL"),
        ),
    )

    report_id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    assessment_instance_id = Column(
        Integer,
        ForeignKey("assessment_instances.assessment_instance_id"),
        nullable=True,
    )
    engagement_id = Column(Integer, ForeignKey("engagements.engagement_id"), nullable=False)
    reports = Column(JSON)
    report_url = Column(Text, nullable=True)
    report_s3_key = Column(Text, nullable=True)
    report_received_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class CampReport(Base):
    """SQLAlchemy model for `camp_reports` table."""

    __tablename__ = "camp_reports"

    report_id = Column(Integer, primary_key=True)
    report = Column(JSON)
    report_bts = Column(JSON, nullable=True)
    camp_no = Column(BigInteger, nullable=False, index=True)
    department = Column(String, nullable=True)
    city = Column(String, nullable=True)
    organization_id = Column(Integer, ForeignKey("organizations.organization_id"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class CampReportSection(Base):
    """SQLAlchemy model for `camp_report_sections` reference table."""

    __tablename__ = "camp_report_sections"

    report_sections = Column(Integer, primary_key=True)
    section = Column(String, nullable=False)
    section_key = Column(String, nullable=False, unique=True)
    description = Column(Text, nullable=True)


class ReportsUserSyncState(Base):
    """Tracks user-level reports sync state for non-blocking refresh."""

    __tablename__ = "reports_user_sync_state"

    sync_id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, unique=True)
    last_synced_assessment_instance_id = Column(Integer, nullable=True)
    sync_status = Column(
        ReportsSyncStatusColumn,
        nullable=False,
        default="idle",
        server_default=status_server_default("idle", STATUS_REPORTS_SYNC),
    )
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    last_sync_error = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
