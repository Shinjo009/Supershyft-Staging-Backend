"""Redact temporary S3 presigned URLs before they are persisted or logged.

Presigned report URLs carry a short-lived credential (``X-Amz-Credential``,
``X-Amz-Signature`` and, under an assumed role, ``X-Amz-Security-Token``).
They may be sent to WhatsApp/Meta, but must never be stored in audit rows,
notification status messages or application logs.

Only URLs carrying AWS signature query parameters are replaced. Ordinary URLs
(legacy report links, Hostinger URLs, webhook endpoints) are left unchanged.
Presigned URLs embedded percent-encoded inside another URL (for example the
WhatAPI GET fallback ``pdflink=`` parameter) are replaced in place, so the
outer URL stays readable.

All helpers return new values and never mutate their input, so callers can
redact a copy of an outbound payload without changing what is actually sent.
"""

from __future__ import annotations

import logging
import re
from typing import Any

REDACTED_PRESIGNED_URL = "[REDACTED_PRESIGNED_URL]"

# Query parameters that only appear in AWS-signed URLs (SigV4 and legacy SigV2).
_PRESIGN_MARKER = re.compile(
    r"x-amz-(?:signature|credential|security-token|date|expires|algorithm|signedheaders)"
    r"|awsaccesskeyid",
    re.IGNORECASE,
)

# A URL percent-encoded once or twice inside another URL's query string. It ends
# at the outer parameter separator ("&"), whitespace or a quote.
_ENCODED_URL = re.compile(
    r"https?(?:%3A|%253A)(?:%2F|%252F){2}[^\s\"'<>&]+",
    re.IGNORECASE,
)

# A plain URL, including JSON-escaped forms such as ``https:\/\/host\/path``.
_RAW_URL = re.compile(r"https?:(?:\\?/){2}[^\s\"'<>]+", re.IGNORECASE)


def _replace_if_presigned(match: re.Match[str]) -> str:
    token = match.group(0)
    if _PRESIGN_MARKER.search(token):
        return REDACTED_PRESIGNED_URL
    return token


def contains_presigned_url(text: str) -> bool:
    """Cheap pre-check: True when ``text`` may contain a presigned URL."""
    return bool(text) and _PRESIGN_MARKER.search(text) is not None


def redact_presigned_urls_in_text(text: str) -> str:
    """Return ``text`` with every presigned URL replaced by the redaction marker."""
    if not isinstance(text, str) or not contains_presigned_url(text):
        return text
    # Encoded (embedded) URLs first, so an outer ordinary URL is preserved.
    text = _ENCODED_URL.sub(_replace_if_presigned, text)
    return _RAW_URL.sub(_replace_if_presigned, text)


def redact_presigned_urls(value: Any) -> Any:
    """Return a redacted copy of a JSON-like value (dict / list / tuple / str).

    Dict keys are kept. Non-string scalars are returned unchanged. The input is
    never mutated.
    """
    if isinstance(value, str):
        return redact_presigned_urls_in_text(value)
    if isinstance(value, dict):
        return {key: redact_presigned_urls(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_presigned_urls(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_presigned_urls(item) for item in value)
    return value


class PresignedUrlRedactionFilter(logging.Filter):
    """Handler filter that removes presigned URLs from formatted log records.

    Covers third-party loggers too (for example ``httpx`` logs each request URL
    at INFO, which includes the WhatAPI fallback ``pdflink``).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if contains_presigned_url(message):
            record.msg = redact_presigned_urls_in_text(message)
            record.args = None
        if record.exc_info and not record.exc_text:
            exc_text = logging.Formatter().formatException(record.exc_info)
            if contains_presigned_url(exc_text):
                record.exc_text = redact_presigned_urls_in_text(exc_text)
        elif record.exc_text and contains_presigned_url(record.exc_text):
            record.exc_text = redact_presigned_urls_in_text(record.exc_text)
        return True
