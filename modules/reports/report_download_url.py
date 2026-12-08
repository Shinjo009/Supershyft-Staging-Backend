"""Resolve downloadable report URLs for delivery (WhatsApp/Meta, email, downloads).

Presigned URLs are generated at send/download time only. Callers must never
persist the returned value in the database.
"""

from __future__ import annotations

import logging

from modules.reports.report_s3_storage import (
    ReportS3StorageError,
    generate_presigned_report_url,
)

logger = logging.getLogger(__name__)


def _is_http_url(value: str) -> bool:
    lower = value.lower()
    return lower.startswith("http://") or lower.startswith("https://")


def resolve_report_download_url(
    *,
    s3_key: str | None,
    legacy_url: str | None,
    filename: str | None = None,
    expires_in: int | None = None,
) -> str | None:
    """Return a downloadable HTTP(S) URL for a report PDF.

    Preference order:
    1. Presigned GET URL for a valid private S3 object key
    2. Existing legacy report URL

    Never returns an S3 object key. Never persists the result.
    """
    key = (s3_key or "").strip() or None
    legacy = (legacy_url or "").strip() or None

    if key:
        try:
            # Default expiry comes from settings (1200s) when expires_in is None.
            presigned = generate_presigned_report_url(
                key,
                filename=filename,
                expires_in=expires_in,
            )
            if isinstance(presigned, str) and _is_http_url(presigned.strip()):
                return presigned.strip()
            logger.warning(
                "Presigned report URL was not an HTTP(S) URL; falling back to legacy"
            )
        except (ReportS3StorageError, ValueError) as exc:
            logger.warning(
                "Report S3 URL generation failed (%s); falling back to legacy URL",
                type(exc).__name__,
            )
        except Exception as exc:
            logger.warning(
                "Unexpected report S3 URL generation failure (%s); "
                "falling back to legacy URL",
                type(exc).__name__,
            )

    if legacy and _is_http_url(legacy):
        return legacy

    return None


def resolve_report_url_for_notification_channel(
    *,
    channel: str | None,
    s3_key: str | None,
    legacy_url: str | None,
    filename: str | None = None,
    expires_in: int | None = None,
) -> str | None:
    """Resolve a report URL for a notification channel.

    Meta/WhatsApp may receive a temporary presigned S3 URL.
    Email (and any non-WhatsApp channel) always receives the stable legacy URL.
    Never persists the result.
    """
    legacy = (legacy_url or "").strip() or None
    if (channel or "").strip().lower() == "whatsapp":
        return resolve_report_download_url(
            s3_key=s3_key,
            legacy_url=legacy,
            filename=filename,
            expires_in=expires_in,
        )
    if legacy and _is_http_url(legacy):
        return legacy
    return None
