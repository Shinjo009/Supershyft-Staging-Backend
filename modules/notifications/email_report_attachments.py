"""Build SMTP PDF attachments for Blood / Bio-AI reports from private S3."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from core.config import settings
from modules.reports.report_s3_storage import ReportS3StorageError, download_report_pdf

logger = logging.getLogger(__name__)

# Typical provider hard caps are ~25 MiB for the whole message (e.g. Gmail).
# Keep attachment payload under that with headroom for headers/body.
_DEFAULT_TOTAL_ATTACHMENT_MAX_MB = 20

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
    return _DEFAULT_TOTAL_ATTACHMENT_MAX_MB * 1024 * 1024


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
        if total_bytes + len(payload) > total_max:
            logger.warning(
                "Email report attachment skipped: would exceed %s MB total attachment budget",
                _DEFAULT_TOTAL_ATTACHMENT_MAX_MB,
            )
            continue

        downloaded_keys.add(key)
        total_bytes += len(payload)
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
