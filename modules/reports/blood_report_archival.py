"""Archive blood diagnostic PDFs to permanent supershyft.com storage."""

from __future__ import annotations

from dataclasses import dataclass

import logging
import os
import re
import secrets
import string
from pathlib import Path

import httpx

from core.config import settings

logger = logging.getLogger(__name__)

_FILENAME_ALPHABET = string.ascii_letters + string.digits
_FILENAME_LENGTH = 16
_FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9]{16}\.pdf$")


def is_archived_blood_report_url(url: str | None) -> bool:
    """Return True when ``url`` is a persisted supershyft.com blood report link."""
    if not url or not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped:
        return False
    base = (settings.BLOOD_REPORTS_BASE_URL or "").strip().rstrip("/")
    if not base:
        return False
    prefix = f"{base}/"
    if not stripped.startswith(prefix):
        return False
    filename = stripped[len(prefix):]
    return bool(_FILENAME_PATTERN.match(filename))


def is_persistable_blood_report_url(url: str | None) -> bool:
    """Return True when ``url`` is a usable stored blood report link for the current mode."""
    if is_archived_blood_report_url(url):
        return True
    if not settings.DEBUG:
        return False
    if not url or not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped:
        return False
    lower = stripped.lower()
    return lower.startswith("http://") or lower.startswith("https://")


def trusted_blood_s3_key(url: str | None, s3_key: str | None) -> str | None:
    """Return ``s3_key`` only when it is the S3 copy of the archived ``url``.

    Archival writes ``<BLOOD_REPORTS_BASE_URL>/<name>.pdf`` and uploads the same
    bytes to ``blood/<name>.pdf``. A key that does not match the URL's file name
    belongs to a different PDF, so it is dropped and delivery falls back to
    ``url``. Non-archived URLs (DEBUG/Healthians) never have a trusted key.
    """
    cleaned = (s3_key or "").strip() or None
    if cleaned is None or not is_archived_blood_report_url(url):
        return None
    expected = "blood/" + url.strip().rsplit("/", 1)[1]
    return cleaned if cleaned == expected else None


def generate_blood_report_filename() -> str:
    """Return a random 16-character alphanumeric filename (without extension)."""
    return "".join(secrets.choice(_FILENAME_ALPHABET) for _ in range(_FILENAME_LENGTH))


@dataclass(frozen=True)
class BloodReportArchiveResult:
    """Legacy local URL and optional private S3 object key."""

    url: str
    s3_key: str | None = None


async def archive_blood_report_pdf_with_s3(
    source_url: str,
    *,
    assessment_instance_id: int,
) -> BloodReportArchiveResult:
    """Archive locally first, then best-effort upload the same PDF to private S3."""
    source = (source_url or "").strip()
    if not source:
        raise ValueError("source_url is required")

    if settings.DEBUG:
        logger.info(
            "DEBUG: skipping blood report PDF download for assessment_instance_id=%s",
            assessment_instance_id,
        )
        return BloodReportArchiveResult(url=source)

    max_bytes = settings.BLOOD_REPORTS_MAX_MB * 1024 * 1024
    timeout = float(settings.BLOOD_REPORTS_TIMEOUT_SECONDS)

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(source)
            response.raise_for_status()
            payload = response.content
    except httpx.HTTPError as exc:
        logger.warning(
            "Blood report PDF download failed for assessment_instance_id=%s: %s",
            assessment_instance_id,
            exc,
        )
        raise

    if not payload:
        raise ValueError("Downloaded PDF is empty")
    if len(payload) > max_bytes:
        raise ValueError("Downloaded PDF exceeds maximum allowed size")
    if not payload.startswith(b"%PDF"):
        raise ValueError("Downloaded file is not a PDF")

    reports_root = Path(settings.BLOOD_REPORTS_ROOT)
    reports_root.mkdir(parents=True, exist_ok=True)

    filename = generate_blood_report_filename()
    final_path = reports_root / f"{filename}.pdf"
    tmp_path = reports_root / f"{filename}.pdf.tmp"

    try:
        tmp_path.write_bytes(payload)
        os.replace(tmp_path, final_path)
    except OSError as exc:
        if tmp_path.is_file():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        logger.warning(
            "Blood report PDF write failed for assessment_instance_id=%s: %s",
            assessment_instance_id,
            exc,
        )
        raise

    public_url = f"{settings.BLOOD_REPORTS_BASE_URL.rstrip('/')}/{filename}.pdf"
    s3_key = None

    try:
        from modules.reports.report_s3_storage import upload_report_pdf_async

        # Worker thread: a slow S3 call must not block the event loop.
        s3_key = await upload_report_pdf_async(payload, f"blood/{filename}.pdf")
    except Exception as exc:
        logger.warning(
            "Blood report S3 upload failed for assessment_instance_id=%s; "
            "local archive remains available: %s",
            assessment_instance_id,
            type(exc).__name__,
        )

    logger.info(
        "Archived blood report PDF locally for assessment_instance_id=%s; "
        "S3 upload %s",
        assessment_instance_id,
        "succeeded" if s3_key else "pending or unavailable",
    )
    return BloodReportArchiveResult(url=public_url, s3_key=s3_key)


async def archive_blood_report_pdf(
    source_url: str,
    *,
    assessment_instance_id: int,
) -> str:
    """Compatibility wrapper: archive locally and return the legacy public URL."""
    result = await archive_blood_report_pdf_with_s3(
        source_url,
        assessment_instance_id=assessment_instance_id,
    )
    return result.url


async def resolve_blood_report_archive_result(
    healthians_url: str,
    *,
    is_full_report: bool,
    existing_url: str | None,
    assessment_instance_id: int,
    existing_s3_key: str | None = None,
) -> BloodReportArchiveResult | None:
    """Resolve both the legacy URL and optional S3 key for a Blood report."""
    healthians = (healthians_url or "").strip()
    existing = (existing_url or "").strip()
    # Reuse a stored key only when it is the S3 copy of ``existing``; callers may
    # pair a new provider URL with the row's previous key.
    existing_key = trusted_blood_s3_key(existing, existing_s3_key)

    if not is_full_report:
        if existing and is_persistable_blood_report_url(existing):
            return BloodReportArchiveResult(url=existing, s3_key=existing_key)
        return None

    if existing and is_persistable_blood_report_url(existing):
        return BloodReportArchiveResult(url=existing, s3_key=existing_key)

    if not healthians:
        return None

    if settings.DEBUG:
        return BloodReportArchiveResult(url=healthians)

    try:
        return await archive_blood_report_pdf_with_s3(
            healthians,
            assessment_instance_id=assessment_instance_id,
        )
    except Exception as exc:
        logger.warning(
            "Blood report archival failed for assessment_instance_id=%s: %s",
            assessment_instance_id,
            type(exc).__name__,
        )
        return None


async def resolve_persistable_diagnostic_report_url(
    healthians_url: str,
    *,
    is_full_report: bool,
    existing_url: str | None,
    assessment_instance_id: int,
) -> str | None:
    """Compatibility resolver returning only the legacy Blood report URL."""
    result = await resolve_blood_report_archive_result(
        healthians_url,
        is_full_report=is_full_report,
        existing_url=existing_url,
        assessment_instance_id=assessment_instance_id,
    )
    return result.url if result is not None else None


def diagnostic_report_url_to_persist(
    *,
    is_full_report: bool,
    persistable_url: str | None,
    existing_url: str | None,
) -> str | None:
    """Canonical ``diagnostic_report_url`` value to write.

    Production never stores Healthians/S3 links. DEBUG may store the source URL for full
    reports when ``persistable_url`` is that link.
    """
    existing = (existing_url or "").strip() or None
    persistable = (persistable_url or "").strip() or None

    if persistable and is_persistable_blood_report_url(persistable):
        return persistable

    if existing and is_persistable_blood_report_url(existing):
        return existing

    return None
