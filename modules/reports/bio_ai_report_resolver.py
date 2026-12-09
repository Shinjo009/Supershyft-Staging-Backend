"""Resolve and cache MetSights BioAI report URLs for Basic/Pro assessments."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError

if TYPE_CHECKING:
    from modules.assessments.service import AssessmentsService
    from modules.metsights.sync_service import MetsightsSyncService
from modules.bioai_report.pdf_registration import (
    is_metsights_hosted_report_url,
    lookup_existing_bio_ai_report_url,
    register_permanent_bio_ai_report_url,
)
from modules.metsights.service import MetsightsService
from modules.metsights.bio_ai_report_fetch import fetch_metsights_report_json
from modules.reports.blood_booking_reports import require_archived_diagnostic_blood_report
from modules.reports.models import IndividualHealthReport
from modules.reports.repository import ReportsRepository

_BIO_AI_TYPE_CODES = {"1", "2"}

_BIO_AI_METSIGHTS_REPORT_URL_OVERRIDES: dict[str, str] = {
    "https://storages.metsights.com/reports/D6E1178CCA4F488C_Deepa_Gupta_MHR.pdf": (
        "https://api.supershyft.com/media/bio-ai/141a9b846e254200995dcbdcc1596ea5.pdf"
    ),
    "https://storages.metsights.com/reports/4334065C1F6F4027_Ms_Manali_Bhojwani_MHR.pdf": (
        "https://api.supershyft.com/media/bio-ai/f2d73e35010d4eadbf38c2ca5c4e34c9.pdf"
    ),
    "https://storages.metsights.com/reports/5890D12E4C024F2D_Apoorv_Jain_MHR.pdf": (
        "https://api.supershyft.com/media/bio-ai/91fd557d121f4768b8ad03d2e57ef0d3.pdf"
    ),
    "https://storages.metsights.com/reports/46D0D007925941B7_Kuldeep_Chobey_MHR.pdf": (
        "https://api.supershyft.com/media/bio-ai/c7e12326b7ca4dbfa5b58dce6af5b3cd.pdf"
    ),
    "https://storages.metsights.com/reports/A45996FC284642C5_Akash_Gupta_MHR.pdf": (
        "https://api.supershyft.com/media/bio-ai/9e529ee782984068813c511f7b944e26.pdf"
    ),
}


def _normalize_report_url(url: str) -> str:
    stripped = url.strip()
    return _BIO_AI_METSIGHTS_REPORT_URL_OVERRIDES.get(stripped, stripped)



async def resolve_bio_ai_report_url(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
    assessment_instance_id: int,
    metsights_record_id: str,
    assessment_type_code: str,
    metsights_service: MetsightsService,
    existing_ihr: IndividualHealthReport | None = None,
    reports_repository: ReportsRepository | None = None,
    assessments_service: "AssessmentsService | None" = None,
    sync_service: "MetsightsSyncService | None" = None,
) -> str:
    """Return a BioAI report URL, fetching from MetSights and caching when needed."""
    type_code = (assessment_type_code or "").strip()
    if type_code not in _BIO_AI_TYPE_CODES:
        raise AppError(
            status_code=422,
            error_code="INVALID_STATE",
            message=(
                "BioAI reports are only available for MetSights Basic or MetSights Pro assessments"
            ),
        )

    repo = reports_repository or ReportsRepository()

    existing_url = await lookup_existing_bio_ai_report_url(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
        assessment_instance_id=assessment_instance_id,
    )
    if existing_url:
        return _normalize_report_url(existing_url)

    assessment_report = await repo.get_individual_report_by_assessment(
        db, assessment_instance_id=assessment_instance_id
    )
    engagement_report = await repo.get_individual_report_by_engagement(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    )

    cached_ihr: IndividualHealthReport | None = None
    for candidate in (assessment_report, engagement_report, existing_ihr):
        if candidate is None:
            continue
        cached_url = (candidate.report_url or "").strip()
        if cached_url and not is_metsights_hosted_report_url(cached_url):
            return _normalize_report_url(cached_url)
        if cached_ihr is None:
            cached_ihr = candidate

    record_id = (metsights_record_id or "").strip()
    if not record_id:
        raise AppError(
            status_code=422,
            error_code="INVALID_STATE",
            message="Metsights record id is missing for this assessment",
        )

    await require_archived_diagnostic_blood_report(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    )

    if assessments_service is None:
        from modules.assessments.dependencies import get_assessments_service

        assessments_service = get_assessments_service()
    if sync_service is None:
        from modules.metsights.dependencies import get_metsights_sync_service

        sync_service = get_metsights_sync_service()

    fetched_reports, _record_incomplete = await fetch_metsights_report_json(
        db,
        metsights_service=metsights_service,
        record_id=record_id,
        type_code=type_code,
        engagement_id=engagement_id,
        user_id=user_id,
        assessment_instance_id=assessment_instance_id,
        assessments_service=assessments_service,
        sync_service=sync_service,
    )
    if fetched_reports is None:
        raise AppError(
            status_code=422,
            error_code="INVALID_STATE",
            message="Vitals required for Bio AI; could not fetch MetSights report",
        )

    target = assessment_report or engagement_report or existing_ihr or cached_ihr
    if target is None:
        target = await repo.get_or_create_individual_report_by_assessment(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=assessment_instance_id,
        )
    if fetched_reports is not None:
        target.reports = fetched_reports
        if target.assessment_instance_id is None:
            target.assessment_instance_id = assessment_instance_id
        await repo.update_individual_report(db, target)
        await db.flush()

    registration = await register_permanent_bio_ai_report_url(
        db,
        assessment_instance_id=assessment_instance_id,
        engagement_id=engagement_id,
        user_id=user_id,
    )

    report_url = _normalize_report_url(registration.report_url)

    from modules.reports.report_timestamps import (
        set_bioai_report_s3_key,
        set_bioai_report_url,
    )

    set_bioai_report_url(target, report_url)
    if registration.s3_refreshed:
        set_bioai_report_s3_key(target, registration.s3_key)
    else:
        set_bioai_report_s3_key(target, None)
    if target.assessment_instance_id is None:
        target.assessment_instance_id = assessment_instance_id
    await repo.update_individual_report(db, target)

    return report_url
