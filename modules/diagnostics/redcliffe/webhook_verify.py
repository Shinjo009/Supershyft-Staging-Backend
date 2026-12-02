"""Redcliffe inbound webhook optional header authentication."""

from __future__ import annotations

from typing import Mapping

from core.exceptions import AppError


def verify_redcliffe_webhook_auth(
    headers: Mapping[str, str],
    *,
    auth_header: str,
    auth_value: str,
) -> None:
    """Require configured header/value when both are set; otherwise no-op."""
    header_key = (auth_header or "").strip()
    expected = (auth_value or "").strip()
    if not header_key or not expected:
        return

    provided = ""
    for name, value in headers.items():
        if name.lower() == header_key.lower():
            provided = (value or "").strip()
            break

    if provided != expected:
        raise AppError(
            status_code=401,
            error_code="AUTH_FAILED",
            message=f"Invalid or missing {header_key} header",
        )