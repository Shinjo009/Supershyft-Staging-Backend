"""Register permanent Bio-AI PDF links via the bio-ai-reports service."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.exceptions import AppError
from modules.assessments.models import AssessmentInstance
from modules.audit.cron_sync_logging import tracked_integration_call
from modules.audit.models import IntegrationSyncLog
from modules.bioai_report.client import BioAiPdfResult, BioAiReportsClient
from modules.bioai_report.report_engine.services.report_service import BioReportService
from modules.engagements.models import EngagementParticipant
from modules.reports.repository import ReportsRepository

logger = logging.getLogger(__name__)

_PROVIDER = "bio_ai_reports"
_BIO_AI_TYPE_CODES = frozenset({"1", "2"})


@dataclass(frozen=True)
class BioAiPermanentReportResult:
    """Legacy permanent URL plus optional private S3 object key."""

    report_url: str
    s3_key: str | None = None
    slug: str | None = None


def is_bio_ai_assessment_type(assessment_type_code: str | None) -> bool:
    return (assessment_type_code or "").strip() in _BIO_AI_TYPE_CODES


def bioreport_generate_endpoint(assessment_instance_id: int) -> str:
    return f"internal://bioai-report/{assessment_instance_id}"


def bioreport_register_endpoint() -> str:
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    return f"{base}/api/reports"


def bioreport_register_pdf_endpoint() -> str:
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    return f"{base}/api/reports/pdf"


def bioreport_regenerate_endpoint() -> str:
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    return f"{base}/api/reports/regenerate"


def bioreport_regenerate_pdf_endpoint() -> str:
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    return f"{base}/api/reports/pdf/regenerate"


def bioreport_gift_card_endpoint() -> str:
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    return f"{base}/api/cards"


def bioai_s3_key_for_slug(slug: str) -> str:
    """Stable private S3 object key for a bio-ai-reports slug."""
    cleaned = (slug or "").strip()
    if not cleaned:
        raise ValueError("slug is required for Bio-AI S3 key")
    return f"bioai/{cleaned}.pdf"


def summarize_bioai_pdf_result(result: BioAiPdfResult) -> dict[str, Any]:
    """Safe metadata for integration_sync_logs — never includes PDF bytes."""
    return {
        "slug": result.slug,
        "report_url": result.report_url,
        "pdf_bytes_length": len(result.pdf_bytes),
    }


def _legacy_report_url_for_slug(slug: str, *, report_url: str | None = None) -> str:
    cleaned_url = (report_url or "").strip()
    if cleaned_url and is_bio_ai_reports_permanent_url(cleaned_url):
        return cleaned_url
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    if not base:
        raise AppError(
            status_code=500,
            error_code="CONFIG_ERROR",
            message="BIO_AI_REPORTS_BASE_URL is not configured",
        )
    return f"{base}/r/{slug.strip()}"


def _upload_bioai_pdf_bytes(pdf_bytes: bytes, *, slug: str) -> str | None:
    """Best-effort private S3 upload. Failures return None (legacy URL still valid)."""
    from modules.reports.report_s3_storage import ReportS3StorageError, upload_report_pdf

    key = bioai_s3_key_for_slug(slug)
    try:
        return upload_report_pdf(pdf_bytes, key)
    except (ReportS3StorageError, ValueError) as exc:
        logger.warning(
            "Bio-AI S3 upload failed for slug prefix; legacy URL remains available: %s",
            type(exc).__name__,
        )
        return None
    except Exception as exc:
        logger.warning(
            "Unexpected Bio-AI S3 upload failure; legacy URL remains available: %s",
            type(exc).__name__,
        )
        return None


def extract_slug_from_report_url(url: str | None) -> str | None:
    """Parse the public slug from a bio-ai-reports permanent URL."""
    cleaned = (url or "").strip()
    if not cleaned or "/r/" not in cleaned:
        return None
    slug = cleaned.split("/r/", 1)[1]
    slug = slug.split("?", 1)[0].split("#", 1)[0].strip().rstrip("/")
    return slug or None


def is_bio_ai_reports_permanent_url(url: str | None) -> bool:
    return extract_slug_from_report_url(url) is not None


def is_metsights_hosted_report_url(url: str | None) -> bool:
    """True when ``report_url`` points at MetSights storage, not a bio-ai-reports slug."""
    cleaned = (url or "").strip()
    if not cleaned or is_bio_ai_reports_permanent_url(cleaned):
        return False
    lowered = cleaned.lower()
    if "metsights" in lowered and (
        "/reports/" in lowered or "fitness-reports" in lowered
    ):
        return True
    base = (settings.METSIGHTS_BASE_URL or "").strip().rstrip("/").lower()
    if base and lowered.startswith(base):
        return True
    return False


def _url_from_register_response_payload(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    url = payload.get("url")
    if isinstance(url, str) and is_bio_ai_reports_permanent_url(url):
        return url.strip()
    slug = payload.get("slug")
    if isinstance(slug, str) and slug.strip():
        base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
        if base:
            return f"{base}/r/{slug.strip()}"
    return None


async def lookup_first_registered_bio_ai_report_url(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> str | None:
    """Return the earliest successful bio-ai-reports register URL for this participant."""
    register_endpoint = bioreport_register_endpoint()
    result = await db.execute(
        select(IntegrationSyncLog.response_payload)
        .where(IntegrationSyncLog.provider == _PROVIDER)
        .where(IntegrationSyncLog.user_id == user_id)
        .where(IntegrationSyncLog.engagement_id == engagement_id)
        .where(IntegrationSyncLog.status == "success")
        .where(IntegrationSyncLog.api_endpoint_url == register_endpoint)
        .order_by(
            IntegrationSyncLog.created_at.asc(),
            IntegrationSyncLog.sync_log_id.asc(),
        )
        .limit(1)
    )
    payload = result.scalar_one_or_none()
    return _url_from_register_response_payload(payload)


async def lookup_existing_bio_ai_report_url(
    db: AsyncSession,
    *,
    user_id: int | None,
    engagement_id: int | None,
    assessment_instance_id: int,
) -> str | None:
    """Return a cached permanent bio-ai-reports URL without creating a new slug."""
    if user_id is not None and engagement_id is not None:
        first_registered = await lookup_first_registered_bio_ai_report_url(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if first_registered:
            return first_registered

    repo = ReportsRepository()
    assessment_report = await repo.get_individual_report_by_assessment(
        db,
        assessment_instance_id=assessment_instance_id,
    )
    if assessment_report is not None:
        cached = (assessment_report.report_url or "").strip()
        if is_bio_ai_reports_permanent_url(cached):
            return cached

    if user_id is not None and engagement_id is not None:
        engagement_report = await repo.get_individual_report_by_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if engagement_report is not None:
            cached = (engagement_report.report_url or "").strip()
            if is_bio_ai_reports_permanent_url(cached):
                return cached

    return None


async def lookup_existing_bio_ai_report_s3_key(
    db: AsyncSession,
    *,
    user_id: int | None,
    engagement_id: int | None,
    assessment_instance_id: int,
) -> str | None:
    """Return a cached private Bio-AI S3 key without creating rows."""
    repo = ReportsRepository()
    assessment_report = await repo.get_individual_report_by_assessment(
        db,
        assessment_instance_id=assessment_instance_id,
    )
    if assessment_report is not None:
        key = (assessment_report.report_s3_key or "").strip()
        if key:
            return key

    if user_id is not None and engagement_id is not None:
        engagement_report = await repo.get_individual_report_by_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if engagement_report is not None:
            key = (engagement_report.report_s3_key or "").strip()
            if key:
                return key

    return None


async def resolve_canonical_bio_ai_report_url(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
    assessment_instance_id: int,
    report_url: str | None,
) -> str | None:
    """Prefer the first registered slug (emailed link) over later overwritten URLs."""
    existing = await lookup_existing_bio_ai_report_url(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
        assessment_instance_id=assessment_instance_id,
    )
    if existing:
        return existing

    current = (report_url or "").strip()
    if is_bio_ai_reports_permanent_url(current):
        return current
    return None


def _extract_assessment_date_from_bioreport_payload(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    patient = payload.get("patient")
    if isinstance(patient, dict):
        value = patient.get("assessment_date")
        if isinstance(value, str) and value.strip():
            return value.strip()
    summary = payload.get("executive_summary")
    if isinstance(summary, dict):
        value = summary.get("assessment_date")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def apply_assessment_date_override(payload: dict[str, Any], assessment_date: str) -> dict[str, Any]:
    """Pin participant-facing assessment date across BioReport patient blocks."""
    date_value = (assessment_date or "").strip()
    if not date_value:
        return payload
    patient = payload.get("patient")
    if isinstance(patient, dict):
        patient["assessment_date"] = date_value
    summary = payload.get("executive_summary")
    if isinstance(summary, dict):
        summary["assessment_date"] = date_value
        nested_patient = summary.get("patient")
        if isinstance(nested_patient, dict):
            nested_patient["assessment_date"] = date_value
    return payload


def _format_fallback_assessment_date(value: date | datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return value.isoformat()


async def _lookup_engagement_date_fallback(
    db: AsyncSession,
    *,
    user_id: int | None,
    engagement_id: int | None,
) -> str | None:
    if user_id is None or engagement_id is None:
        return None
    from modules.engagements.blood_bookings_repository import BloodBookingsRepository

    ep_result = await db.execute(
        select(EngagementParticipant.engagement_participant_id)
        .where(EngagementParticipant.user_id == user_id)
        .where(EngagementParticipant.engagement_id == engagement_id)
        .limit(1)
    )
    ep_id = ep_result.scalar_one_or_none()
    if ep_id is None:
        return None
    current = await BloodBookingsRepository().get_current_collection(
        db,
        engagement_participant_id=int(ep_id),
    )
    return _format_fallback_assessment_date(
        current.collection_date if current is not None else None
    )


async def _lookup_completed_at_fallback(
    db: AsyncSession,
    *,
    assessment_instance_id: int,
) -> str | None:
    result = await db.execute(
        select(AssessmentInstance.completed_at).where(
            AssessmentInstance.assessment_instance_id == assessment_instance_id
        )
    )
    return _format_fallback_assessment_date(result.scalar_one_or_none())


async def lookup_original_bio_ai_assessment_date(
    db: AsyncSession,
    *,
    assessment_instance_id: int,
    user_id: int | None = None,
    engagement_id: int | None = None,
) -> str | None:
    """Return the earliest known assessment date for regenerate (original PDF date)."""
    if db is None:
        return None

    generate_endpoint = bioreport_generate_endpoint(int(assessment_instance_id))
    result = await db.execute(
        select(IntegrationSyncLog.response_payload)
        .where(IntegrationSyncLog.provider == _PROVIDER)
        .where(IntegrationSyncLog.api_endpoint_url == generate_endpoint)
        .where(IntegrationSyncLog.status == "success")
        .order_by(
            IntegrationSyncLog.created_at.asc(),
            IntegrationSyncLog.sync_log_id.asc(),
        )
        .limit(1)
    )
    payload = result.scalar_one_or_none()
    original_date = _extract_assessment_date_from_bioreport_payload(payload)
    if original_date:
        return original_date

    engagement_date = await _lookup_engagement_date_fallback(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    )
    if engagement_date:
        return engagement_date

    return await _lookup_completed_at_fallback(
        db,
        assessment_instance_id=assessment_instance_id,
    )


def _health_trends_log_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Compact trend metadata for integration_sync_logs request rows."""
    block = payload.get("health_trends")
    if not isinstance(block, dict):
        return {"health_trends_attached": False, "health_trends_series_count": 0}
    series = block.get("series")
    if not isinstance(series, list):
        return {"health_trends_attached": True, "health_trends_series_count": 0}
    nonempty = sum(
        1
        for item in series
        if isinstance(item, dict) and isinstance(item.get("points"), list) and item.get("points")
    )
    return {
        "health_trends_attached": True,
        "health_trends_series_count": len(series),
        "health_trends_nonempty_series": nonempty,
    }


def summarize_bioreport_payload(payload: dict[str, Any]) -> dict[str, Any]:
    metadata = payload.get("report_metadata") if isinstance(payload.get("report_metadata"), dict) else {}
    patient = payload.get("patient") if isinstance(payload.get("patient"), dict) else {}
    return {
        "record_id": metadata.get("record_id"),
        "patient_name": patient.get("name"),
        "disease_count": metadata.get("disease_count"),
        "engine_version": metadata.get("engine_version"),
        "truncated": True,
        **_health_trends_log_summary(payload),
    }


def bioreport_pdf_sync_request_payload(
    payload: dict[str, Any],
    *,
    slug: str | None = None,
) -> dict[str, Any]:
    """Integration sync log body for bio-ai-reports register/regenerate requests.

    Keeps the historical summary fields and attaches the full ``health_trends``
    block so admins can audit the same trend data sent to the PDF service.
    """
    log: dict[str, Any] = summarize_bioreport_payload(payload)
    health_trends = payload.get("health_trends")
    if isinstance(health_trends, dict):
        log["health_trends"] = health_trends
    if slug:
        log["slug"] = slug.strip()
    return log


def extract_registered_report_url(response: dict[str, Any]) -> str:
    url = response.get("url")
    if not isinstance(url, str) or not url.strip():
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports did not return a report url",
        )
    return url.strip()


async def register_permanent_bio_ai_report_url(
    db: AsyncSession,
    *,
    assessment_instance_id: int,
    engagement_id: int | None = None,
    user_id: int | None = None,
    bio_report_service: BioReportService | None = None,
    bio_ai_reports_client: BioAiReportsClient | None = None,
) -> BioAiPermanentReportResult:
    """Generate BioReport JSON, register a permanent PDF, and best-effort upload to S3."""
    service = bio_report_service
    if service is None:
        from modules.bioai_report.report_engine.api.dependencies import get_bioreport_service

        service = get_bioreport_service()
    client = bio_ai_reports_client or BioAiReportsClient()
    instance_id = int(assessment_instance_id)

    existing_url = await lookup_existing_bio_ai_report_url(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
        assessment_instance_id=instance_id,
    )
    if existing_url:
        existing_key = await lookup_existing_bio_ai_report_s3_key(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=instance_id,
        )
        return BioAiPermanentReportResult(
            report_url=existing_url,
            s3_key=existing_key,
            slug=extract_slug_from_report_url(existing_url),
        )

    bioreport_payload: dict[str, Any] | None = None

    async def _generate_for_integration_log() -> dict[str, Any]:
        nonlocal bioreport_payload
        bioreport_payload = await _generate_bioreport_payload(
            service,
            assessment_instance_id=instance_id,
            db=db,
        )
        return summarize_bioreport_payload(bioreport_payload)

    await tracked_integration_call(
        db,
        provider=_PROVIDER,
        api_url=bioreport_generate_endpoint(instance_id),
        engagement_id=engagement_id,
        user_id=user_id,
        request_payload={"assessment_instance_id": instance_id},
        operation=_generate_for_integration_log,
        reraise=True,
    )
    if not isinstance(bioreport_payload, dict):
        raise AppError(
            status_code=500,
            error_code="INTERNAL_ERROR",
            message="BioReport generation returned an invalid payload",
        )

    request_payload = bioreport_pdf_sync_request_payload(bioreport_payload)
    pdf_holder: dict[str, BioAiPdfResult | None] = {"result": None}

    async def _register_pdf_for_audit() -> dict[str, Any]:
        # Capture bytes outside the audit wrapper; return metadata only.
        pdf = await client.register_report_pdf(bioreport_payload)
        pdf_holder["result"] = pdf
        return summarize_bioai_pdf_result(pdf)

    try:
        await tracked_integration_call(
            db,
            provider=_PROVIDER,
            api_url=bioreport_register_pdf_endpoint(),
            engagement_id=engagement_id,
            user_id=user_id,
            request_payload=request_payload,
            operation=_register_pdf_for_audit,
            reraise=True,
        )
    except Exception as exc:
        logger.warning(
            "Bio-AI PDF register failed; falling back to JSON URL endpoint: %s",
            type(exc).__name__,
        )
        pdf_holder["result"] = None

    pdf_result = pdf_holder["result"]
    if pdf_result is not None:
        report_url = _legacy_report_url_for_slug(
            pdf_result.slug,
            report_url=pdf_result.report_url,
        )
        s3_key = _upload_bioai_pdf_bytes(pdf_result.pdf_bytes, slug=pdf_result.slug)
        return BioAiPermanentReportResult(
            report_url=report_url,
            s3_key=s3_key,
            slug=pdf_result.slug,
        )

    registration_response = await tracked_integration_call(
        db,
        provider=_PROVIDER,
        api_url=bioreport_register_endpoint(),
        engagement_id=engagement_id,
        user_id=user_id,
        request_payload=request_payload,
        operation=lambda: client.register_report(bioreport_payload),
        reraise=True,
    )
    if not isinstance(registration_response, dict):
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned an invalid response",
        )
    report_url = extract_registered_report_url(registration_response)
    return BioAiPermanentReportResult(
        report_url=report_url,
        s3_key=None,
        slug=extract_slug_from_report_url(report_url),
    )


async def regenerate_permanent_bio_ai_report_url(
    db: AsyncSession,
    *,
    assessment_instance_id: int,
    report_url: str,
    engagement_id: int | None = None,
    user_id: int | None = None,
    bio_report_service: BioReportService | None = None,
    bio_ai_reports_client: BioAiReportsClient | None = None,
    assessment_date_source: Literal["original", "engagement"] = "original",
) -> BioAiPermanentReportResult:
    """Regenerate BioReport JSON and overwrite the PDF at an existing permanent slug."""
    slug = extract_slug_from_report_url(report_url)
    if not slug:
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message="report_url does not contain a bio-ai-reports slug",
        )

    service = bio_report_service
    if service is None:
        from modules.bioai_report.report_engine.api.dependencies import get_bioreport_service

        service = get_bioreport_service()
    client = bio_ai_reports_client or BioAiReportsClient()
    instance_id = int(assessment_instance_id)
    existing_url = report_url.strip()

    original_assessment_date: str | None = None
    if assessment_date_source == "original":
        original_assessment_date = await lookup_original_bio_ai_assessment_date(
            db,
            assessment_instance_id=instance_id,
            user_id=user_id,
            engagement_id=engagement_id,
        )

    bioreport_payload: dict[str, Any] | None = None

    async def _generate_for_integration_log() -> dict[str, Any]:
        nonlocal bioreport_payload
        bioreport_payload = await _generate_bioreport_payload(
            service,
            assessment_instance_id=instance_id,
            db=db,
        )
        return summarize_bioreport_payload(bioreport_payload)

    await tracked_integration_call(
        db,
        provider=_PROVIDER,
        api_url=bioreport_generate_endpoint(instance_id),
        engagement_id=engagement_id,
        user_id=user_id,
        request_payload={"assessment_instance_id": instance_id, "slug": slug},
        operation=_generate_for_integration_log,
        reraise=True,
    )
    if not isinstance(bioreport_payload, dict):
        raise AppError(
            status_code=500,
            error_code="INTERNAL_ERROR",
            message="BioReport generation returned an invalid payload",
        )

    date_override: str | None = None
    if assessment_date_source == "engagement":
        date_override = await _lookup_engagement_date_fallback(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if not date_override:
            date_override = await _lookup_completed_at_fallback(
                db,
                assessment_instance_id=instance_id,
            )
    elif original_assessment_date:
        date_override = original_assessment_date
    if date_override:
        apply_assessment_date_override(bioreport_payload, date_override)

    request_payload = bioreport_pdf_sync_request_payload(bioreport_payload, slug=slug)
    pdf_holder: dict[str, BioAiPdfResult | None] = {"result": None}

    async def _regenerate_pdf_for_audit() -> dict[str, Any]:
        pdf = await client.regenerate_report_pdf(bioreport_payload, slug=slug)
        if pdf.slug != slug:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports regenerate returned a different report slug",
            )
        pdf_holder["result"] = pdf
        return summarize_bioai_pdf_result(pdf)

    try:
        await tracked_integration_call(
            db,
            provider=_PROVIDER,
            api_url=bioreport_regenerate_pdf_endpoint(),
            engagement_id=engagement_id,
            user_id=user_id,
            request_payload=request_payload,
            operation=_regenerate_pdf_for_audit,
            reraise=True,
        )
    except Exception as exc:
        logger.warning(
            "Bio-AI PDF regenerate failed; falling back to JSON URL endpoint: %s",
            type(exc).__name__,
        )
        pdf_holder["result"] = None

    pdf_result = pdf_holder["result"]
    if pdf_result is not None:
        # Upload overwrites the stable key; do not clear an existing key on failure.
        s3_key = _upload_bioai_pdf_bytes(pdf_result.pdf_bytes, slug=slug)
        return BioAiPermanentReportResult(
            report_url=existing_url,
            s3_key=s3_key,
            slug=slug,
        )

    registration_response = await tracked_integration_call(
        db,
        provider=_PROVIDER,
        api_url=bioreport_regenerate_endpoint(),
        engagement_id=engagement_id,
        user_id=user_id,
        request_payload=request_payload,
        operation=lambda: client.regenerate_report(bioreport_payload, slug=slug),
        reraise=True,
    )
    if not isinstance(registration_response, dict):
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned an invalid response",
        )

    regenerated_url = extract_registered_report_url(registration_response)
    if regenerated_url.rstrip("/") != existing_url.rstrip("/"):
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports regenerate returned a different report url",
        )
    # JSON fallback succeeded; leave any existing S3 key untouched (s3_key=None).
    return BioAiPermanentReportResult(
        report_url=existing_url,
        s3_key=None,
        slug=slug,
    )


async def _generate_bioreport_payload(
    service: BioReportService,
    *,
    assessment_instance_id: int,
    db: AsyncSession,
) -> dict[str, Any]:
    report = await service.generate_for_assessment_instance(
        assessment_instance_id=assessment_instance_id,
        db=db,
    )
    payload = report.to_dict()
    try:
        await db.rollback()
    except Exception:
        logger.exception(
            "Bio-AI report could not reset DB session before trends for assessment_instance_id=%s",
            assessment_instance_id,
        )
    from modules.bioai_report.report_engine.api.dependencies import get_bioai_trend_service

    trend_service = get_bioai_trend_service()
    payload["health_trends"] = await trend_service.embed_for_assessment_instance(
        db,
        assessment_instance_id=int(assessment_instance_id),
        report_payload=payload,
    )
    return payload
