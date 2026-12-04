"""HTTP client for the bio-ai-reports PDF registration service."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import httpx

from core.config import settings
from core.exceptions import AppError


@dataclass(frozen=True)
class BioAiPdfResult:
    """Validated PDF response from the Bio-AI registration service."""

    pdf_bytes: bytes
    slug: str
    report_url: str | None = None


class BioAiReportsClient:
    """Register BioReport JSON payloads and receive permanent secret PDF links."""

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        base = (settings.BIO_AI_REPORTS_BASE_URL or "").strip().rstrip("/")
        if not base:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="BIO_AI_REPORTS_BASE_URL is not configured",
            )

        url = f"{base}{path}"
        try:
            async with httpx.AsyncClient(timeout=settings.BIO_AI_REPORTS_TIMEOUT_SECONDS) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                body = response.json()
        except httpx.HTTPStatusError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message=f"bio-ai-reports returned HTTP {exc.response.status_code}",
            ) from exc
        except httpx.HTTPError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports request failed",
            ) from exc

        if not isinstance(body, dict):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid response",
            )
        return body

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
            )

        url = f"{base}{path}"
        try:
            async with httpx.AsyncClient(
                timeout=settings.BIO_AI_REPORTS_TIMEOUT_SECONDS
            ) as client:
                response = await client.post(url, json=payload)
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message=f"bio-ai-reports returned HTTP {exc.response.status_code}",
            ) from exc
        except httpx.HTTPError as exc:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
            ) from exc

        content_type = response.headers.get("content-type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        pdf_bytes = response.content

        if media_type != "application/pdf":
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports did not return a PDF content type",
            )

        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid PDF file",
            )

        slug = (response.headers.get("X-Report-Slug") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", slug):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports did not return a valid report slug",
            )

        if expected_slug is not None and slug != expected_slug:
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports regenerate returned a different report slug",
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
            )
        body = dict(payload)
        body["slug"] = public_slug
        return await self._post_json("/api/reports/regenerate", body)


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
