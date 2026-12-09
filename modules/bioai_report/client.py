"""HTTP client for the bio-ai-reports PDF registration service."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx

from core.config import settings
from core.exceptions import AppError

# Explicit signals that the PDF route is not available on this host.
# Only these statuses may trigger legacy JSON /api/reports fallback.
PDF_ENDPOINT_UNSUPPORTED_STATUSES = frozenset({404, 405, 415})
BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT = "BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT"

# From the published Bio-AI contract, only unsupported-route statuses are known
# not to create a report. Other HTTP errors stay conservative (uncertain).
_SAFE_NO_CREATE_HTTP_STATUSES = PDF_ENDPOINT_UNSUPPORTED_STATUSES


def _headers_snapshot(response: httpx.Response | None) -> dict[str, str]:
    """Capture useful Hostinger response headers without treating them as trusted URLs."""
    if response is None:
        return {}
    out: dict[str, str] = {}
    slug = (response.headers.get("X-Report-Slug") or "").strip()
    url = (response.headers.get("X-Report-Url") or "").strip()
    if slug:
        out["observed_report_slug"] = slug[:128]
    if url:
        # Observation only — callers must not persist this as report_url until validated.
        out["observed_report_url"] = url[:500]
    return out


def _pdf_error_details(
    *,
    request_may_have_reached_hostinger: bool,
    failure_class: str,
    upstream_status: int | None = None,
    response: httpx.Response | None = None,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "failure_class": failure_class,
        "request_may_have_reached_hostinger": request_may_have_reached_hostinger,
    }
    if upstream_status is not None:
        details["upstream_status"] = upstream_status
    details.update(_headers_snapshot(response))
    return details


class BioAiReportsClient:
    """Register BioReport JSON payloads and receive permanent secret PDF links."""

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
        if not base:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="BIO_AI_REPORTS_BASE_URL is not configured",
                details={
                    "failure_class": "config",
                    "request_may_have_reached_hostinger": False,
                },
            )

        url = f"{base}{path}"
        try:
            async with httpx.AsyncClient(timeout=settings.BIO_AI_REPORTS_TIMEOUT_SECONDS) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                body = response.json()
        except httpx.PoolTimeout as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="pool_timeout",
                ),
            ) from exc
        except httpx.ConnectTimeout as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="connect_timeout",
                ),
            ) from exc
        except httpx.ConnectError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="connect",
                ),
            ) from exc
        except httpx.TimeoutException as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="timeout",
                ),
            ) from exc
        except httpx.HTTPStatusError as exc:
            status = int(exc.response.status_code)
            reached = status not in _SAFE_NO_CREATE_HTTP_STATUSES
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message=f"bio-ai-reports returned HTTP {status}",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=reached,
                    failure_class="http_status",
                    upstream_status=status,
                    response=exc.response,
                ),
            ) from exc
        except httpx.HTTPError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="transport",
                ),
            ) from exc
        except ValueError as exc:
            # JSON decode / serialization issues after a response, or local encode issues.
            # Ambiguous if a body was already accepted — treat as uncertain.
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid response",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="invalid_response",
                ),
            ) from exc

        if not isinstance(body, dict):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid response",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="invalid_response",
                ),
            )
        return body

    @staticmethod
    def _raise_pdf_http_status_error(exc: httpx.HTTPStatusError) -> None:
        status = int(exc.response.status_code)
        if status in PDF_ENDPOINT_UNSUPPORTED_STATUSES:
            raise AppError(
                status_code=502,
                error_code=BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
                message=(
                    f"bio-ai-reports PDF endpoint unsupported (HTTP {status})"
                ),
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="unsupported_endpoint",
                    upstream_status=status,
                    response=exc.response,
                ),
            ) from exc
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message=f"bio-ai-reports returned HTTP {status}",
            details=_pdf_error_details(
                # Contract does not prove non-create for 401/403/429/5xx — stay conservative.
                request_may_have_reached_hostinger=True,
                failure_class="http_status",
                upstream_status=status,
                response=exc.response,
            ),
        ) from exc

    async def _post_pdf(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        expected_slug: str | None = None,
    ) -> "BioAiPdfResult":
        """POST a BioReport payload and return validated PDF bytes and slug."""
        base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
        if not base:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="BIO_AI_REPORTS_BASE_URL is not configured",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="config",
                ),
            )

        url = f"{base}{path}"
        response: httpx.Response | None = None
        try:
            async with httpx.AsyncClient(
                timeout=settings.BIO_AI_REPORTS_TIMEOUT_SECONDS
            ) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            self._raise_pdf_http_status_error(exc)
            raise  # pragma: no cover - helper always raises
        except httpx.PoolTimeout as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="pool_timeout",
                ),
            ) from exc
        except httpx.ConnectTimeout as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="connect_timeout",
                ),
            ) from exc
        except httpx.ConnectError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=False,
                    failure_class="connect",
                ),
            ) from exc
        except httpx.TimeoutException as exc:
            # Read/write/generic timeout after send may have begun — uncertain.
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="timeout",
                    response=response,
                ),
            ) from exc
        except httpx.HTTPError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="transport",
                    response=response,
                ),
            ) from exc

        assert response is not None
        content_type = response.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        pdf_bytes = response.content

        if media_type != "application/pdf":
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports did not return a PDF content type",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="invalid_response",
                    response=response,
                ),
            )

        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid PDF file",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="invalid_response",
                    response=response,
                ),
            )

        slug = (response.headers.get("X-Report-Slug") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", slug):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports did not return a valid report slug",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="invalid_response",
                    response=response,
                ),
            )

        if expected_slug is not None and slug != expected_slug:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports regenerate returned a different report slug",
                details=_pdf_error_details(
                    request_may_have_reached_hostinger=True,
                    failure_class="slug_mismatch",
                    response=response,
                ),
            )

        report_url = (response.headers.get("X-Report-Url") or "").strip() or None
        return BioAiPdfResult(
            pdf_bytes=pdf_bytes,
            slug=slug,
            report_url=report_url,
        )

    async def register_report_pdf(self, payload: dict[str, Any]) -> "BioAiPdfResult":
        """Register a BioReport and receive its PDF bytes and new slug."""
        return await self._post_pdf("/api/reports/pdf", payload)

    async def regenerate_report_pdf(
        self,
        payload: dict[str, Any],
        *,
        slug: str,
    ) -> "BioAiPdfResult":
        """Regenerate a BioReport at its existing slug and receive the PDF."""
        public_slug = (slug or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", public_slug):
            raise AppError(
                status_code=400,
                error_code="VALIDATION_ERROR",
                message="A valid slug is required for PDF regeneration",
                details={
                    "failure_class": "validation",
                    "request_may_have_reached_hostinger": False,
                },
            )

        body = dict(payload)
        body["slug"] = public_slug
        return await self._post_pdf(
            "/api/reports/pdf/regenerate",
            body,
            expected_slug=public_slug,
        )

    async def register_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._post_json("/api/reports", payload)

    async def create_gift_card(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._post_json("/api/cards", payload)

    async def regenerate_report(self, payload: dict[str, Any], *, slug: str) -> dict[str, Any]:
        public_slug = (slug or "").strip()
        if not public_slug:
            raise AppError(
                status_code=400,
                error_code="VALIDATION_ERROR",
                message="slug is required for regenerate",
                details={
                    "failure_class": "validation",
                    "request_may_have_reached_hostinger": False,
                },
            )
        body = dict(payload)
        body["slug"] = public_slug
        return await self._post_json("/api/reports/regenerate", body)


@dataclass(frozen=True)
class BioAiPdfResult:
    """Validated PDF response from the Bio-AI registration service."""

    pdf_bytes: bytes
    slug: str
    report_url: str | None = None


def extract_gift_card_url(response: dict[str, Any]) -> str:
    """Return the public gift-card URL from a ``POST /api/cards`` response body."""
    url = response.get("url")
    if not isinstance(url, str) or not url.strip():
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports did not return a gift card url",
        )
    return url.strip()
