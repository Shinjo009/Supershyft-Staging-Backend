"""Build SMTP PDF attachments for Blood / Bio-AI reports from private S3."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from core.config import settings
from modules.reports.report_s3_storage import ReportS3StorageError, download_report_pdf

logger = logging.getLogger(__name__)

# Size budget for report attachments.
#
# SMTP carries attachments base64-encoded with a CRLF every 76 characters, so
# each raw byte costs ~1.37 bytes on the wire. A 20 MiB raw budget became
# ~28.7 MB encoded, over the common 25 MB provider cap. The provider's actual
# limit is not recorded in this repository, so assume the stricter decimal
# reading (25,000,000 bytes) and reserve headroom for headers and the text and
# HTML bodies. Attachments must fit BOTH limits below; an attachment that does
# not fit is skipped whole (never truncated) and its legacy URL stays in the body.
_PROVIDER_MESSAGE_LIMIT_BYTES = 25_000_000
_MESSAGE_HEADROOM_BYTES = 512 * 1024
_ENCODED_ATTACHMENT_BUDGET_BYTES = _PROVIDER_MESSAGE_LIMIT_BYTES - _MESSAGE_HEADROOM_BYTES
_TOTAL_ATTACHMENT_RAW_MAX_BYTES = 17 * 1024 * 1024
# Per-attachment MIME part headers (boundary, Content-Type/-Disposition/-Transfer-Encoding).
_MIME_PART_OVERHEAD_BYTES = 512
_BASE64_LINE_LENGTH = 76

MEMBER_ATTACHMENT_SPECS_KEY = "report_pdf_attachment_specs"


@dataclass(frozen=True)
class EmailPdfAttachment:
    """In-memory PDF attachment for SMTP (never persisted)."""

    filename: str
    content: bytes
    mime_type: str = "application/pdf"


@dataclass(frozen=True)
class EmailAttachmentResolveResult:
    """Attachments plus legacy URLs that may be suppressed after success."""

    attachments: list[EmailPdfAttachment] = field(default_factory=list)
    suppressed_legacy_urls: frozenset[str] = frozenset()


def _safe_filename(filename: str, *, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", (filename or "").strip()).strip("._")
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{cleaned}.pdf" if cleaned else fallback
    return cleaned or fallback


def _max_single_attachment_bytes() -> int:
    return int(settings.REPORTS_S3_MAX_PDF_MB) * 1024 * 1024


def _max_total_attachment_bytes() -> int:
    """Raw (pre-encoding) budget for all report attachments of one email."""
    return _TOTAL_ATTACHMENT_RAW_MAX_BYTES


def encoded_attachment_size(raw_size: int) -> int:
    """Upper bound on the bytes one attachment adds to the SMTP message.

    Base64 (4 output bytes per 3 input bytes, rounded up) plus a CRLF after each
    76-character line, plus the MIME part headers.
    """
    if raw_size <= 0:
        return 0
    encoded = 4 * ((raw_size + 2) // 3)
    lines = (encoded + _BASE64_LINE_LENGTH - 1) // _BASE64_LINE_LENGTH
    return encoded + 2 * lines + _MIME_PART_OVERHEAD_BYTES


def build_email_report_attachment_specs(
    *,
    blood_sources: list[tuple[str | None, str | None, str | None]] | None = None,
    bio_ai_s3_key: str | None = None,
    bio_ai_legacy_url: str | None = None,
) -> list[dict[str, str]]:
    """Return deduplicated S3 attachment specs for email delivery.

    ``blood_sources`` entries are ``(s3_key, preferred_filename, legacy_url)``.
    Specs hold keys/filenames/legacy URLs only — never PDF bytes or presigned URLs.
    """
    specs: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    for raw_key, preferred_name, legacy_url in blood_sources or []:
        key = (raw_key or "").strip()
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        blood_index = sum(1 for spec in specs if spec["s3_key"].startswith("blood/")) + 1
        fallback = "blood-report.pdf" if blood_index == 1 else f"blood-report-{blood_index}.pdf"
        spec: dict[str, str] = {
            "s3_key": key,
            "filename": _safe_filename(preferred_name or fallback, fallback=fallback),
        }
        legacy = (legacy_url or "").strip()
        if legacy:
            spec["legacy_url"] = legacy
        specs.append(spec)

    bio_key = (bio_ai_s3_key or "").strip()
    if bio_key and bio_key not in seen_keys:
        seen_keys.add(bio_key)
        spec = {
            "s3_key": bio_key,
            "filename": _safe_filename("bio-ai-report.pdf", fallback="bio-ai-report.pdf"),
        }
        bio_legacy = (bio_ai_legacy_url or "").strip()
        if bio_legacy:
            spec["legacy_url"] = bio_legacy
        specs.append(spec)

    return specs


def resolve_email_report_attachments(
    specs: list[dict[str, Any]] | None,
) -> EmailAttachmentResolveResult:
    """Download PDF bytes for attachment specs.

    Only successfully attached reports contribute to ``suppressed_legacy_urls``.
    Failures leave their legacy URLs for the email body fallback.
    """
    if not specs:
        return EmailAttachmentResolveResult()

    attachments: list[EmailPdfAttachment] = []
    suppressed: set[str] = set()
    total_bytes = 0
    total_encoded = 0
    single_max = _max_single_attachment_bytes()
    total_max = _max_total_attachment_bytes()
    downloaded_keys: set[str] = set()

    for raw in specs:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("s3_key") or "").strip()
        if not key or key in downloaded_keys:
            continue
        filename = _safe_filename(
            str(raw.get("filename") or "report.pdf"),
            fallback="report.pdf",
        )
        legacy_url = str(raw.get("legacy_url") or "").strip()
        try:
            payload = download_report_pdf(key)
        except (ReportS3StorageError, ValueError) as exc:
            logger.warning(
                "Email report attachment skipped for S3 prefix %s (%s); "
                "legacy URL remains in email body",
                key.split("/", 1)[0],
                type(exc).__name__,
            )
            continue
        except Exception as exc:
            logger.warning(
                "Unexpected email report attachment failure for S3 prefix %s (%s); "
                "legacy URL remains in email body",
                key.split("/", 1)[0],
                type(exc).__name__,
            )
            continue

        if len(payload) > single_max:
            logger.warning(
                "Email report attachment skipped: PDF exceeds %s MB single-file limit",
                settings.REPORTS_S3_MAX_PDF_MB,
            )
            continue
        encoded_size = encoded_attachment_size(len(payload))
        if (
            total_bytes + len(payload) > total_max
            or total_encoded + encoded_size > _ENCODED_ATTACHMENT_BUDGET_BYTES
        ):
            # Skip the whole PDF (never a partial attachment); its legacy URL is
            # not suppressed, so the email body keeps the link.
            logger.warning(
                "Email report attachment skipped: would exceed the total attachment "
                "budget (%s bytes raw / %s bytes encoded); legacy URL remains in email body",
                total_max,
                _ENCODED_ATTACHMENT_BUDGET_BYTES,
            )
            continue

        downloaded_keys.add(key)
        total_bytes += len(payload)
        total_encoded += encoded_size
        attachments.append(
            EmailPdfAttachment(
                filename=filename,
                content=payload,
                mime_type="application/pdf",
            )
        )
        if legacy_url:
            suppressed.add(legacy_url)

    return EmailAttachmentResolveResult(
        attachments=attachments,
        suppressed_legacy_urls=frozenset(suppressed),
    )


async def resolve_email_report_attachments_async(
    specs: list[dict[str, Any]] | None,
) -> EmailAttachmentResolveResult:
    """Async ``resolve_email_report_attachments``: S3 downloads run in a worker thread.

    Same results, limits and legacy-URL fallback as the sync function. Emails
    without attachment specs skip the thread entirely.
    """
    if not specs:
        return EmailAttachmentResolveResult()
    return await asyncio.to_thread(resolve_email_report_attachments, specs)


def suppress_attached_report_urls(
    member: dict[str, Any],
    suppressed_legacy_urls: frozenset[str] | set[str],
) -> dict[str, Any]:
    """Return a shallow member copy with successfully attached report URLs cleared.

    Call only after attachment resolution so failed downloads keep their legacy URLs.
    """
    if not suppressed_legacy_urls:
        return member

    updated = dict(member)
    blood_url = str(updated.get("blood_report_url") or "").strip()
    if blood_url and blood_url in suppressed_legacy_urls:
        updated["blood_report_url"] = ""

    bio_url = str(updated.get("bio_ai_report_url") or "").strip()
    if bio_url and bio_url in suppressed_legacy_urls:
        updated["bio_ai_report_url"] = ""

    multi = updated.get("blood_report_urls")
    if isinstance(multi, list):
        remaining = [
            url
            for url in multi
            if str(url or "").strip() and str(url).strip() not in suppressed_legacy_urls
        ]
        if remaining:
            updated["blood_report_urls"] = remaining
        else:
            updated.pop("blood_report_urls", None)

    return updated
