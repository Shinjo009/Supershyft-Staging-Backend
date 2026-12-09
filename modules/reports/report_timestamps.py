"""Stamp helpers for report_received_at / consultation_done_at KPI columns."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_url(url: str | None) -> str | None:
    value = (url or "").strip()
    return value or None


def set_diagnostic_report_url(target: Any, url: str | None) -> None:
    """Set blood diagnostic_report_url and stamp/clear report_received_at."""
    new_url = _normalize_url(url)
    old_url = _normalize_url(getattr(target, "diagnostic_report_url", None))
    target.diagnostic_report_url = new_url
    if new_url:
        if not old_url or getattr(target, "report_received_at", None) is None:
            target.report_received_at = _utcnow()
    else:
        target.report_received_at = None

def set_diagnostic_report_s3_key(target: Any, s3_key: str | None) -> None:
    """Set or clear the private S3 object key for a Blood report."""
    target.diagnostic_report_s3_key = (s3_key or "").strip() or None


def set_bioai_report_url(target: Any, url: str | None) -> None:
    """Set IHR report_url and stamp/clear report_received_at."""
    new_url = _normalize_url(url)
    old_url = _normalize_url(getattr(target, "report_url", None))
    target.report_url = new_url
    if new_url:
        if not old_url or getattr(target, "report_received_at", None) is None:
            target.report_received_at = _utcnow()
    else:
        target.report_received_at = None



def set_bioai_report_s3_key(target: Any, s3_key: str | None) -> None:
    """Set or clear the private S3 object key for a Bio-AI report."""
    target.report_s3_key = (s3_key or "").strip() or None


def replace_ihr_report_url_without_s3(target: Any, url: str | None) -> None:
    """Set IHR ``report_url`` from a writer that stores no S3 copy (Aurae, FitPrint).

    ``report_s3_key`` describes the PDF behind the *current* ``report_url``. When
    the URL changes, the key no longer matches it, so clear the key on the same
    row (one UPDATE) and delivery falls back to the new URL instead of sending
    the old Bio-AI PDF. When the URL is unchanged, the key is kept.
    The URL value itself is assigned exactly as before (no normalisation).
    """
    if _normalize_url(url) != _normalize_url(getattr(target, "report_url", None)):
        target.report_s3_key = None
    target.report_url = url


def apply_bioai_permanent_report_result(target: Any, result: Any) -> None:
    """Persist legacy URL + S3 key after a successful Bio-AI permanent report write.

    When ``result.s3_refreshed`` is True, store the (refreshed or reused) key.
    When False, clear any previous ``report_s3_key`` so WhatsApp/email fall
    back to the updated legacy URL instead of a stale S3 PDF.
    Call only after Hostinger register/regenerate succeeded; do not call when
    the operation raised.
    """
    set_bioai_report_url(target, getattr(result, "report_url", None))
    if getattr(result, "s3_refreshed", False):
        set_bioai_report_s3_key(target, getattr(result, "s3_key", None))
    else:
        set_bioai_report_s3_key(target, None)


# Backwards-compatible alias for regeneration call sites.
apply_bioai_regeneration_result = apply_bioai_permanent_report_result


def mark_consultation_done(booking: Any) -> None:
    """Flip consultation done and stamp consultation_done_at when newly done."""
    was_done = bool(getattr(booking, "done", False))
    booking.done = True
    if not was_done or getattr(booking, "consultation_done_at", None) is None:
        booking.consultation_done_at = _utcnow()
