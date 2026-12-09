"""Operator reconciliation for uncertain Bio-AI Hostinger registrations.

Verification before running
---------------------------
1. Open the Hostinger Bio-AI public URL the participant should own, e.g.
   ``https://bio-ai-reports.supershyft.com/r/<slug>`` (or ``?dl=1``).
2. Confirm the PDF loads and matches the expected participant/report content.
3. Confirm the audit row (``sync_log_id``) is the uncertain create for that
   user/engagement (pending/failed on ``/api/reports`` or ``/api/reports/pdf``).
4. Only then run the reconcile command with that verified permanent URL.

This path never calls Hostinger create/regenerate and never deletes S3 objects.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.audit.models import IntegrationSyncLog
from modules.audit.repository import AuditRepository
from modules.bioai_report.pdf_registration import (
    bioai_register_audit_endpoint_urls,
    extract_slug_from_report_url,
    is_bio_ai_reports_permanent_url,
    trusted_s3_key_for_existing_report,
)
from modules.reports.report_timestamps import set_bioai_report_s3_key, set_bioai_report_url
from modules.reports.repository import ReportsRepository

logger = logging.getLogger(__name__)

_PROVIDER = "bio_ai_reports"


async def reconcile_bioai_registration_from_audit(
    db: AsyncSession,
    *,
    sync_log_id: int,
    verified_report_url: str,
    operator: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Persist a verified Hostinger URL and mark the audit row reconciled.

    Transactional: either the IHR URL update and audit status change both commit,
    or neither does (caller commits once at the end; this function flushes only).
    """
    operator_id = (operator or "").strip()
    if not operator_id:
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message="operator identity is required for reconciliation",
        )

    url = (verified_report_url or "").strip()
    if not is_bio_ai_reports_permanent_url(url):
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message="verified_report_url must be a bio-ai-reports permanent /r/<slug> URL",
        )
    slug = extract_slug_from_report_url(url)
    if not slug:
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message="verified_report_url does not contain a usable slug",
        )

    result = await db.execute(
        select(IntegrationSyncLog).where(IntegrationSyncLog.sync_log_id == int(sync_log_id))
    )
    audit = result.scalar_one_or_none()
    if audit is None:
        raise AppError(
            status_code=404,
            error_code="NOT_FOUND",
            message=f"integration_sync_logs row {sync_log_id} not found",
        )

    if (audit.provider or "") != _PROVIDER:
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message="audit row provider is not bio_ai_reports",
        )

    register_endpoints = set(bioai_register_audit_endpoint_urls())
    if (audit.api_endpoint_url or "") not in register_endpoints:
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message=(
                "audit row is not a create registration endpoint "
                "(/api/reports or /api/reports/pdf)"
            ),
        )

    status = (audit.status or "").strip().lower()
    if status == "reconciled":
        raise AppError(
            status_code=409,
            error_code="ALREADY_RECONCILED",
            message=f"sync_log_id={sync_log_id} is already reconciled",
        )
    if status == "success":
        raise AppError(
            status_code=409,
            error_code="INVALID_STATE",
            message="successful audit rows do not need URL reconciliation via this command",
        )
    if status not in {"pending", "failed"}:
        raise AppError(
            status_code=409,
            error_code="INVALID_STATE",
            message=f"audit status {status!r} cannot be reconciled",
        )

    if audit.user_id is None or audit.engagement_id is None:
        raise AppError(
            status_code=400,
            error_code="VALIDATION_ERROR",
            message="audit row is missing user_id or engagement_id",
        )

    user_id = int(audit.user_id)
    engagement_id = int(audit.engagement_id)

    # Prefer assessment_instance_id from request payload when present.
    assessment_instance_id: int | None = None
    req = audit.request_payload if isinstance(audit.request_payload, dict) else {}
    raw_aid = req.get("assessment_instance_id")
    if isinstance(raw_aid, int):
        assessment_instance_id = raw_aid
    elif isinstance(raw_aid, str) and raw_aid.strip().isdigit():
        assessment_instance_id = int(raw_aid.strip())

    # Validate URL hints from audit details when present (do not trust as authority).
    resp = audit.response_payload if isinstance(audit.response_payload, dict) else {}
    details = resp.get("details") if isinstance(resp.get("details"), dict) else {}
    observed_slug = details.get("observed_report_slug") or resp.get("slug")
    if isinstance(observed_slug, str) and observed_slug.strip() and observed_slug.strip() != slug:
        raise AppError(
            status_code=409,
            error_code="URL_MISMATCH",
            message=(
                f"verified slug {slug!r} does not match observed audit slug "
                f"{observed_slug.strip()!r}"
            ),
        )
    preserved = details.get("preserved_report_url") or resp.get("report_url") or resp.get("url")
    if isinstance(preserved, str) and is_bio_ai_reports_permanent_url(preserved):
        preserved_slug = extract_slug_from_report_url(preserved)
        if preserved_slug and preserved_slug != slug:
            raise AppError(
                status_code=409,
                error_code="URL_MISMATCH",
                message=(
                    f"verified slug {slug!r} conflicts with preserved audit URL slug "
                    f"{preserved_slug!r}"
                ),
            )

    reports_repo = ReportsRepository()
    ihr = None
    if assessment_instance_id is not None:
        ihr = await reports_repo.get_individual_report_by_assessment(
            db,
            assessment_instance_id=assessment_instance_id,
        )
    if ihr is None:
        ihr = await reports_repo.get_individual_report_by_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
    if ihr is None:
        raise AppError(
            status_code=404,
            error_code="NOT_FOUND",
            message=(
                f"No IndividualHealthReport for user_id={user_id} "
                f"engagement_id={engagement_id}"
            ),
        )

    if int(ihr.user_id) != user_id or int(ihr.engagement_id) != engagement_id:
        raise AppError(
            status_code=409,
            error_code="PARTICIPANT_MISMATCH",
            message="IndividualHealthReport does not match audit user/engagement",
        )

    existing_url = (ihr.report_url or "").strip()
    if existing_url and is_bio_ai_reports_permanent_url(existing_url):
        existing_slug = extract_slug_from_report_url(existing_url)
        if existing_slug and existing_slug != slug:
            raise AppError(
                status_code=409,
                error_code="CONFLICTING_REPORT_URL",
                message=(
                    "IndividualHealthReport already has a different permanent Bio-AI URL; "
                    "refusing to overwrite"
                ),
                details={
                    "existing_report_url": existing_url[:500],
                    "verified_report_url": url[:500],
                },
            )

    reconciled_at = datetime.now(timezone.utc).isoformat()
    summary = {
        "sync_log_id": int(sync_log_id),
        "user_id": user_id,
        "engagement_id": engagement_id,
        "assessment_instance_id": assessment_instance_id or ihr.assessment_instance_id,
        "report_id": int(ihr.report_id),
        "verified_report_url": url,
        "previous_report_url": existing_url or None,
        "operator": operator_id,
        "reconciled_at": reconciled_at,
        "dry_run": bool(dry_run),
    }

    if dry_run:
        return summary

    set_bioai_report_url(ihr, url)
    # Never set report_s3_key from an unverified Hostinger observation. Keep an
    # existing key only when it is the S3 copy of the verified slug; otherwise
    # clear it so delivery falls back to the verified URL (H1-safe).
    trusted_key, _ = trusted_s3_key_for_existing_report(
        report_url=url,
        stored_s3_key=getattr(ihr, "report_s3_key", None),
    )
    set_bioai_report_s3_key(ihr, trusted_key)
    await db.flush()

    prior_payload = dict(resp) if isinstance(resp, dict) else {}
    prior_payload["reconciliation"] = {
        "operator": operator_id,
        "reconciled_at": reconciled_at,
        "verified_report_url": url,
        "previous_report_url": existing_url or None,
    }

    await AuditRepository().update_sync_log_status(
        db,
        sync_log_id=int(sync_log_id),
        status="reconciled",
        response_payload=prior_payload,
        error_message=None,
    )
    await db.flush()

    logger.info(
        "Bio-AI registration reconciled sync_log_id=%s operator=%s user_id=%s engagement_id=%s",
        sync_log_id,
        operator_id,
        user_id,
        engagement_id,
    )
    return summary
