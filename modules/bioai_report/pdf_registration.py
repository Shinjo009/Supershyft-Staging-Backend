"""Register permanent Bio-AI PDF links via the bio-ai-reports service."""

from __future__ import annotations

import asyncio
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
from modules.bioai_report.client import (
    BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
    BioAiPdfResult,
    BioAiReportsClient,
)
from modules.bioai_report.registration_lock import (
    RegistrationLockHandle,
    bioai_registration_lock,
)
from modules.bioai_report.report_engine.services.report_service import BioReportService
from modules.bioai_report.uncertain_cutover import (
    audit_created_at_is_post_cutover,
    require_uncertain_audit_cutover_configured,
    require_uncertain_audit_cutover_for_create,
)
from modules.engagements.models import EngagementParticipant
from modules.reports.repository import ReportsRepository

logger = logging.getLogger(__name__)

_PROVIDER = "bio_ai_reports"
_BIO_AI_TYPE_CODES = frozenset({"1", "2"})

# Known pre-transmission config failures from older audit payload shapes.
_LEGACY_CONFIG_ERROR_MARKERS = (
    "BIO_AI_REPORTS_BASE_URL is not configured",
    "BIO_AI_REPORTS_BASE_URL is not set",
)


BIO_AI_REPORTS_RECONCILIATION_REQUIRED = "BIO_AI_REPORTS_RECONCILIATION_REQUIRED"


def is_pdf_endpoint_unsupported_error(exc: BaseException) -> bool:
    """True when the PDF route explicitly signals it is unavailable (404/405/415)."""
    return (
        isinstance(exc, AppError)
        and exc.error_code == BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT
    )


def bioai_register_audit_endpoint_urls() -> tuple[str, ...]:
    """Audit URLs that count as a successful permanent-report creation."""
    return (
        bioreport_register_endpoint(),
        bioreport_register_pdf_endpoint(),
    )


def _payload_indicates_legacy_config_error(payload: Any, error_message: Any = None) -> bool:
    """True for known local config failures that never reached Hostinger."""
    texts: list[str] = []
    if isinstance(error_message, str) and error_message.strip():
        texts.append(error_message)
    if isinstance(payload, dict):
        for key in ("error_code", "integration_error", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                texts.append(value)
        if payload.get("error_code") == "CONFIG_ERROR":
            return True
    joined = " ".join(texts)
    return any(marker in joined for marker in _LEGACY_CONFIG_ERROR_MARKERS)


def _failed_registration_is_safe_to_retry(
    payload: Any,
    *,
    error_message: Any = None,
) -> bool:
    """True when a failed register audit is known not to have created a Hostinger report.

    Absence of ``request_may_have_reached_hostinger`` alone is NOT treated as safe.
    """
    if _payload_indicates_legacy_config_error(payload, error_message):
        return True
    if not isinstance(payload, dict):
        return False
    error_code = payload.get("error_code")
    if error_code == BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT:
        return True
    if error_code == "CONFIG_ERROR":
        return True
    details = payload.get("details")
    if isinstance(details, dict) and details.get("request_may_have_reached_hostinger") is False:
        return True
    upstream = details.get("upstream_status") if isinstance(details, dict) else None
    if upstream in (404, 405, 415):
        return True
    return False


def trusted_s3_key_for_existing_report(
    *,
    report_url: str,
    stored_s3_key: str | None,
) -> tuple[str | None, bool]:
    """Return ``(key, s3_refreshed)`` for an existing permanent URL reuse path.

    ``s3_refreshed`` is True only when the stored key matches the slug-derived
    expected key. Mismatch/missing/malformed → callers clear via H1.
    """
    slug = extract_slug_from_report_url(report_url)
    if not slug:
        return None, False
    expected = bioai_s3_key_for_slug(slug)
    cleaned = (stored_s3_key or "").strip() or None
    if cleaned and cleaned == expected:
        return cleaned, True
    return None, False


def build_first_registered_lookup_statement(
    *,
    user_id: int,
    engagement_id: int,
):
    """SQLAlchemy statement used by duplicate-report detection (testable)."""
    register_endpoints = bioai_register_audit_endpoint_urls()
    return (
        select(IntegrationSyncLog.response_payload)
        .where(IntegrationSyncLog.provider == _PROVIDER)
        .where(IntegrationSyncLog.user_id == user_id)
        .where(IntegrationSyncLog.engagement_id == engagement_id)
        .where(IntegrationSyncLog.status == "success")
        .where(IntegrationSyncLog.api_endpoint_url.in_(register_endpoints))
        .order_by(
            IntegrationSyncLog.created_at.asc(),
            IntegrationSyncLog.sync_log_id.asc(),
        )
        .limit(1)
    )


def build_uncertain_registration_lookup_statement(
    *,
    user_id: int,
    engagement_id: int,
):
    """Find pending/failed create attempts that may already exist on Hostinger."""
    register_endpoints = bioai_register_audit_endpoint_urls()
    return (
        select(
            IntegrationSyncLog.sync_log_id,
            IntegrationSyncLog.status,
            IntegrationSyncLog.api_endpoint_url,
            IntegrationSyncLog.response_payload,
            IntegrationSyncLog.error_message,
            IntegrationSyncLog.created_at,
        )
        .where(IntegrationSyncLog.provider == _PROVIDER)
        .where(IntegrationSyncLog.user_id == user_id)
        .where(IntegrationSyncLog.engagement_id == engagement_id)
        .where(IntegrationSyncLog.status.in_(("pending", "failed")))
        .where(IntegrationSyncLog.api_endpoint_url.in_(register_endpoints))
        .order_by(
            IntegrationSyncLog.created_at.desc(),
            IntegrationSyncLog.sync_log_id.desc(),
        )
    )


@dataclass(frozen=True)
class BioAiPermanentReportResult:
    """Legacy permanent URL plus optional private S3 object key.

    ``s3_refreshed`` is True only when the S3 object is known to match
    ``report_url`` (fresh upload succeeded, or an existing in-sync key was
    reused). Callers that persist a successful Hostinger regeneration must
    clear ``report_s3_key`` when ``s3_refreshed`` is False so delivery does
    not serve a stale PDF.
    """

    report_url: str
    s3_key: str | None = None
    slug: str | None = None
    s3_refreshed: bool = False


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


def _same_origin(url: str, base: str) -> bool:
    from urllib.parse import urlsplit

    a, b = urlsplit(url), urlsplit(base)
    return (a.scheme.lower(), a.netloc.lower()) == (b.scheme.lower(), b.netloc.lower())


def _legacy_report_url_for_slug(slug: str, *, report_url: str | None = None) -> str:
    """Permanent URL for ``slug``.

    A URL reported by Hostinger (``X-Report-Url``) is used only when it names
    the same slug and, when ``BIO_AI_REPORTS_BASE_URL`` is set, the same origin;
    otherwise the URL is built from the configured base.
    """
    cleaned_url = (report_url or "").strip()
    base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
    if (
        cleaned_url
        and is_bio_ai_reports_permanent_url(cleaned_url)
        and extract_slug_from_report_url(cleaned_url) == slug.strip()
        and (not base or _same_origin(cleaned_url, base))
    ):
        return cleaned_url
    if cleaned_url:
        logger.warning(
            "Ignoring bio-ai-reports X-Report-Url that does not match slug/origin"
        )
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


async def _upload_bioai_pdf_bytes_in_critical_section(
    pdf_bytes: bytes,
    *,
    slug: str,
) -> str | None:
    """Upload in a worker thread without ever outliving the caller's critical section.

    ``asyncio.to_thread`` cannot interrupt its worker: cancelling the awaiting
    coroutine would otherwise return control (and release the advisory lock)
    while the S3 PUT to the *stable* key ``bioai/<slug>.pdf`` is still running,
    letting an older PDF overwrite a newer one uploaded by the next lock holder.

    So the worker is started exactly once and re-awaited through any number of
    cancellations. This coroutine returns or raises only after the worker has
    finished; a requested cancellation is then re-raised (the upload result is
    discarded). The wait is bounded by the S3 client timeouts/retries.
    """
    upload = asyncio.ensure_future(
        asyncio.to_thread(_upload_bioai_pdf_bytes, pdf_bytes, slug=slug)
    )
    cancel_requested = False
    while not upload.done():
        try:
            # asyncio.wait never cancels ``upload`` when *we* are cancelled and
            # never re-raises the worker's exception (unlike shield/await).
            await asyncio.wait({upload})
        except asyncio.CancelledError:
            # Our caller was cancelled; keep waiting for the same worker.
            cancel_requested = True

    if upload.cancelled():
        raise asyncio.CancelledError()
    upload_error = upload.exception()  # also marks the exception as retrieved
    if cancel_requested:
        if upload_error is not None:
            logger.warning(
                "Bio-AI S3 upload failed after caller cancellation: %s",
                type(upload_error).__name__,
            )
        raise asyncio.CancelledError()
    if upload_error is not None:
        raise upload_error
    return upload.result()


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
    """Extract a permanent report URL from JSON or PDF audit response payloads."""
    if not isinstance(payload, dict):
        return None
    for key in ("url", "report_url"):
        value = payload.get(key)
        if isinstance(value, str) and is_bio_ai_reports_permanent_url(value):
            return value.strip()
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
    """Return the earliest successful bio-ai-reports register URL for this participant.

    Recognises both legacy ``/api/reports`` and PDF ``/api/reports/pdf`` audit rows.
    Sync logs are written on an isolated session, so a successful PDF create that
    later loses its surrounding business transaction can still be detected here.
    """
    result = await db.execute(
        build_first_registered_lookup_statement(
            user_id=user_id,
            engagement_id=engagement_id,
        )
    )
    payload = result.scalar_one_or_none()
    return _url_from_register_response_payload(payload)


async def lookup_uncertain_bio_ai_registration_attempt(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> dict[str, Any] | None:
    """Return the newest unresolved post-cutover create that may exist remotely.

    Pre-cutover pending/failed rows are ignored for auto-block (legacy) and remain
    available for a separate read-only reconciliation report. Hostinger has no
    documented idempotency keys; exactly-once creation cannot be guaranteed.
    """
    result = await db.execute(
        build_uncertain_registration_lookup_statement(
            user_id=user_id,
            engagement_id=engagement_id,
        )
    )
    for row in result.all():
        if not audit_created_at_is_post_cutover(row.created_at):
            # Legacy: do not auto-block; keep available for operator reporting.
            continue
        status = (row.status or "").strip().lower()
        if status == "pending":
            return {
                "sync_log_id": int(row.sync_log_id),
                "status": status,
                "api_endpoint_url": row.api_endpoint_url,
                "response_payload": row.response_payload,
                "error_message": row.error_message,
                "created_at": row.created_at,
            }
        if status == "failed" and not _failed_registration_is_safe_to_retry(
            row.response_payload,
            error_message=row.error_message,
        ):
            return {
                "sync_log_id": int(row.sync_log_id),
                "status": status,
                "api_endpoint_url": row.api_endpoint_url,
                "response_payload": row.response_payload,
                "error_message": row.error_message,
                "created_at": row.created_at,
            }
    return None


async def list_legacy_uncertain_bio_ai_registration_attempts(
    db: AsyncSession,
    *,
    user_id: int | None = None,
    engagement_id: int | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Read-only listing of pre-cutover pending/failed create audits for operators."""
    register_endpoints = bioai_register_audit_endpoint_urls()
    stmt = (
        select(
            IntegrationSyncLog.sync_log_id,
            IntegrationSyncLog.status,
            IntegrationSyncLog.api_endpoint_url,
            IntegrationSyncLog.response_payload,
            IntegrationSyncLog.error_message,
            IntegrationSyncLog.created_at,
            IntegrationSyncLog.user_id,
            IntegrationSyncLog.engagement_id,
        )
        .where(IntegrationSyncLog.provider == _PROVIDER)
        .where(IntegrationSyncLog.status.in_(("pending", "failed")))
        .where(IntegrationSyncLog.api_endpoint_url.in_(register_endpoints))
        .order_by(
            IntegrationSyncLog.created_at.desc(),
            IntegrationSyncLog.sync_log_id.desc(),
        )
        .limit(max(1, min(int(limit), 2000)))
    )
    if user_id is not None:
        stmt = stmt.where(IntegrationSyncLog.user_id == int(user_id))
    if engagement_id is not None:
        stmt = stmt.where(IntegrationSyncLog.engagement_id == int(engagement_id))

    result = await db.execute(stmt)
    rows: list[dict[str, Any]] = []
    for row in result.all():
        if audit_created_at_is_post_cutover(row.created_at):
            continue
        rows.append(
            {
                "sync_log_id": int(row.sync_log_id),
                "status": row.status,
                "api_endpoint_url": row.api_endpoint_url,
                "response_payload": row.response_payload,
                "error_message": row.error_message,
                "created_at": row.created_at,
                "user_id": row.user_id,
                "engagement_id": row.engagement_id,
                "legacy": True,
            }
        )
    return rows


async def raise_if_uncertain_bio_ai_registration(
    db: AsyncSession,
    *,
    user_id: int | None,
    engagement_id: int | None,
    assessment_instance_id: int,
) -> None:
    """Block automatic create when a prior register attempt is unresolved."""
    if user_id is None or engagement_id is None:
        return
    uncertain = await lookup_uncertain_bio_ai_registration_attempt(
        db,
        user_id=int(user_id),
        engagement_id=int(engagement_id),
    )
    if uncertain is None:
        return

    preserved_url = _url_from_register_response_payload(uncertain.get("response_payload"))
    raise AppError(
        status_code=409,
        error_code=BIO_AI_REPORTS_RECONCILIATION_REQUIRED,
        message=(
            "A previous Bio-AI report registration attempt is unresolved and may "
            "already exist on Hostinger. Automatic re-registration is blocked. "
            "An operator must reconcile integration_sync_logs "
            f"(sync_log_id={uncertain['sync_log_id']}) before retrying."
        ),
        details={
            "sync_log_id": uncertain["sync_log_id"],
            "audit_status": uncertain["status"],
            "api_endpoint_url": uncertain.get("api_endpoint_url"),
            "assessment_instance_id": assessment_instance_id,
            "user_id": int(user_id),
            "engagement_id": int(engagement_id),
            "preserved_report_url": preserved_url,
            "operator_action": (
                "Inspect Hostinger for an existing report for this participant. "
                "If found, persist its permanent URL on individual_health_report "
                "and leave the audit row as historical. If confirmed absent, mark "
                "the uncertain audit resolved/safe only after verification, then retry."
            ),
        },
    )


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
        trusted_key, s3_refreshed = trusted_s3_key_for_existing_report(
            report_url=existing_url,
            stored_s3_key=existing_key,
        )
        return BioAiPermanentReportResult(
            report_url=existing_url,
            s3_key=trusted_key,
            slug=extract_slug_from_report_url(existing_url),
            s3_refreshed=s3_refreshed,
        )

    # Unset cutover: fail closed early. Future-vs-DB-now is checked again at the
    # Hostinger create gate so a request that reaches the gate after cutover can proceed.
    require_uncertain_audit_cutover_configured()

    # Create path requires participant identity for cross-worker advisory locking.
    # Existing-report reuse above may still succeed without both ids.
    if user_id is None or engagement_id is None:
        raise AppError(
            status_code=503,
            error_code="BIO_AI_REGISTRATION_IDENTITY_REQUIRED",
            message=(
                "Bio-AI permanent report creation requires user_id and engagement_id "
                "for registration locking. Existing report lookup remains available."
            ),
            details={
                "assessment_instance_id": instance_id,
                "user_id": user_id,
                "engagement_id": engagement_id,
                "retryable": True,
            },
        )

    # Serialize creates for this participant across the guard → Hostinger POST window.
    # Advisory lock is held on a dedicated NullPool connection, not ``db``.
    async with bioai_registration_lock(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    ) as lock_handle:
        # Re-check under the lock so a concurrent winner is visible.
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
            trusted_key, s3_refreshed = trusted_s3_key_for_existing_report(
                report_url=existing_url,
                stored_s3_key=existing_key,
            )
            return BioAiPermanentReportResult(
                report_url=existing_url,
                s3_key=trusted_key,
                slug=extract_slug_from_report_url(existing_url),
                s3_refreshed=s3_refreshed,
            )

        # Hostinger has no documented idempotency keys. Block automatic creates while a
        # post-cutover pending/uncertain prior register attempt exists.
        await raise_if_uncertain_bio_ai_registration(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=instance_id,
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

        # Create gate: cutover must be active vs PostgreSQL now(); lock must still be held.
        # Residual race: the DB session can still drop between verify and the HTTP POST —
        # without Hostinger idempotency that window cannot be closed to exactly-once.
        await require_uncertain_audit_cutover_for_create(db)
        await lock_handle.verify_held()

        request_payload = bioreport_pdf_sync_request_payload(bioreport_payload)
        pdf_holder: dict[str, BioAiPdfResult | None] = {"result": None}

        async def _register_pdf_for_audit() -> dict[str, Any]:
            await lock_handle.verify_held()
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
            # Only fall back when the PDF route is explicitly unsupported. Timeouts,
            # connection errors, 5xx, lock-lost, and invalid PDF bodies must not call
            # JSON create — the remote host may already have created a report, or the
            # lock is gone.
            if not is_pdf_endpoint_unsupported_error(exc):
                raise
            logger.warning(
                "Bio-AI PDF register endpoint unsupported; falling back to JSON URL "
                "endpoint: %s",
                type(exc).__name__,
            )
            pdf_holder["result"] = None

        pdf_result = pdf_holder["result"]
        if pdf_result is not None:
            report_url = _legacy_report_url_for_slug(
                pdf_result.slug,
                report_url=pdf_result.report_url,
            )
            # Worker thread keeps the event loop responsive. Even if this request
            # is cancelled, the upload finishes before the lock is released.
            # Failures → None (legacy URL still valid).
            s3_key = await _upload_bioai_pdf_bytes_in_critical_section(
                pdf_result.pdf_bytes,
                slug=pdf_result.slug,
            )
            return BioAiPermanentReportResult(
                report_url=report_url,
                s3_key=s3_key,
                slug=pdf_result.slug,
                s3_refreshed=bool(s3_key),
            )

        async def _register_json_for_audit() -> dict[str, Any]:
            await lock_handle.verify_held()
            return await client.register_report(bioreport_payload)

        registration_response = await tracked_integration_call(
            db,
            provider=_PROVIDER,
            api_url=bioreport_register_endpoint(),
            engagement_id=engagement_id,
            user_id=user_id,
            request_payload=request_payload,
            operation=_register_json_for_audit,
            reraise=True,
        )
        if not isinstance(registration_response, dict):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid response",
                details={
                    "failure_class": "invalid_response",
                    "request_may_have_reached_hostinger": True,
                },
            )
        report_url = extract_registered_report_url(registration_response)
        return BioAiPermanentReportResult(
            report_url=report_url,
            s3_key=None,
            slug=extract_slug_from_report_url(report_url),
            s3_refreshed=False,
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

    # Serialize with creates and other regenerations for this participant so one
    # run's Hostinger regeneration + stable-key S3 upload cannot interleave with
    # another's (an older PDF must never overwrite a newer one). Fails closed
    # (retryable 503) when identity is missing or the lock is unavailable.
    async with bioai_registration_lock(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    ) as lock_handle:
        return await _regenerate_permanent_bio_ai_report_url_locked(
            db,
            lock_handle=lock_handle,
            slug=slug,
            service=service,
            client=client,
            instance_id=instance_id,
            existing_url=existing_url,
            engagement_id=engagement_id,
            user_id=user_id,
            assessment_date_source=assessment_date_source,
        )


async def _regenerate_permanent_bio_ai_report_url_locked(
    db: AsyncSession,
    *,
    lock_handle: RegistrationLockHandle,
    slug: str,
    service: BioReportService,
    client: BioAiReportsClient,
    instance_id: int,
    existing_url: str,
    engagement_id: int | None,
    user_id: int | None,
    assessment_date_source: Literal["original", "engagement"],
) -> BioAiPermanentReportResult:
    """Body of ``regenerate_permanent_bio_ai_report_url``; caller holds the lock."""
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

    # The regenerate call overwrites the PDF behind this slug, and the S3 key
    # is the same for every version of it. If the call then fails after Hostinger
    # already regenerated, a still-stored key would keep delivering the old PDF.
    # Clear it durably first; callers store a key again only after a fresh upload.
    await _clear_bioai_s3_key_before_regenerate(db, slug=slug)

    request_payload = bioreport_pdf_sync_request_payload(bioreport_payload, slug=slug)
    pdf_holder: dict[str, BioAiPdfResult | None] = {"result": None}

    async def _regenerate_pdf_for_audit() -> dict[str, Any]:
        await lock_handle.verify_held()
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
        if not is_pdf_endpoint_unsupported_error(exc):
            raise
        logger.warning(
            "Bio-AI PDF regenerate endpoint unsupported; falling back to JSON URL "
            "endpoint: %s",
            type(exc).__name__,
        )
        pdf_holder["result"] = None

    pdf_result = pdf_holder["result"]
    if pdf_result is not None:
        # Stable key overwrite. If upload fails, s3_refreshed=False so callers
        # clear the previous DB key and fall back to the updated Hostinger URL.
        # Finishes before the lock is released, even if this run is cancelled.
        s3_key = await _upload_bioai_pdf_bytes_in_critical_section(
            pdf_result.pdf_bytes,
            slug=slug,
        )
        return BioAiPermanentReportResult(
            report_url=existing_url,
            s3_key=s3_key,
            slug=slug,
            s3_refreshed=bool(s3_key),
        )

    async def _regenerate_json_for_audit() -> dict[str, Any]:
        await lock_handle.verify_held()
        return await client.regenerate_report(bioreport_payload, slug=slug)

    registration_response = await tracked_integration_call(
        db,
        provider=_PROVIDER,
        api_url=bioreport_regenerate_endpoint(),
        engagement_id=engagement_id,
        user_id=user_id,
        request_payload=request_payload,
        operation=_regenerate_json_for_audit,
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
    # Hostinger JSON regeneration succeeded without a fresh S3 PDF. Callers must
    # clear any previous report_s3_key (s3_refreshed=False).
    return BioAiPermanentReportResult(
        report_url=existing_url,
        s3_key=None,
        slug=slug,
        s3_refreshed=False,
    )


async def _clear_bioai_s3_key_before_regenerate(db: AsyncSession, *, slug: str) -> None:
    """Clear every stored ``report_s3_key`` for ``slug`` and commit before regenerating.

    Runs after ``_generate_bioreport_payload`` has rolled the session back, so the
    commit carries only this UPDATE. Any failure propagates and the regenerate
    call is not made (fail closed). Delivery meanwhile uses the stored URL.
    """
    from sqlalchemy import update

    from modules.reports.models import IndividualHealthReport

    key = bioai_s3_key_for_slug(slug)
    await db.execute(
        update(IndividualHealthReport)
        .where(IndividualHealthReport.report_s3_key == key)
        .values(report_s3_key=None)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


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
