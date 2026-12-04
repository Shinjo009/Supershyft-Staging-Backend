import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

import httpx

from core.config import settings
from core.exceptions import AppError
from modules.bioai_report.client import BioAiReportsClient


PDF = b"%PDF-1.7\nmock PDF content"
BASE_URL = "https://bio-ai-reports.example"


class BioAiPdfClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = BioAiReportsClient()
        self.response = MagicMock()
        self.response.headers = {"content-type": "application/pdf", "X-Report-Slug": "test-report-slug", "X-Report-Url": "https://bio-ai-reports.example/r/test-report-slug"}
        self.response.content = PDF
        self.response.raise_for_status = MagicMock()

        self.http_client = MagicMock()
        self.http_client.post = AsyncMock(return_value=self.response)

        self.http_context = MagicMock()
        self.http_context.__aenter__ = AsyncMock(return_value=self.http_client)
        self.http_context.__aexit__ = AsyncMock(return_value=None)

        self.patches = [
            patch.object(settings, "BIO_AI_REPORTS_BASE_URL", BASE_URL),
            patch.object(settings, "BIO_AI_REPORTS_TIMEOUT_SECONDS", 60),
            patch("modules.bioai_report.client.httpx.AsyncClient",
                  return_value=self.http_context),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def test_register_pdf_posts_to_pdf_endpoint(self):
        payload = {"patient": {"record_id": "TEST-1"}}

        result = await self.client.register_report_pdf(payload)

        self.assertEqual(result.pdf_bytes, PDF)
        self.assertEqual(result.slug, "test-report-slug")
        self.http_client.post.assert_awaited_once_with(
            f"{BASE_URL}/api/reports/pdf",
            json=payload,
        )

    async def test_regenerate_pdf_posts_slug_and_payload(self):
        self.response.headers["X-Report-Slug"] = "existing-slug"
        payload = {"patient": {"record_id": "TEST-2"}}

        result = await self.client.regenerate_report_pdf(
            payload,
            slug="existing-slug",
        )

        self.assertEqual(result.pdf_bytes, PDF)
        self.assertEqual(result.slug, "existing-slug")
        self.http_client.post.assert_awaited_once_with(
            f"{BASE_URL}/api/reports/pdf/regenerate",
            json={**payload, "slug": "existing-slug"},
        )
        self.assertNotIn("slug", payload)

    async def test_regenerate_rejects_blank_slug(self):
        with self.assertRaises(AppError) as caught:
            await self.client.regenerate_report_pdf({}, slug=" ")

        self.assertEqual(caught.exception.status_code, 400)
        self.http_client.post.assert_not_awaited()

    async def test_missing_base_url_is_rejected(self):
        with patch.object(settings, "BIO_AI_REPORTS_BASE_URL", ""):
            with self.assertRaises(AppError) as caught:
                await self.client.register_report_pdf({})

        self.assertEqual(caught.exception.status_code, 500)
        self.http_client.post.assert_not_awaited()

    async def test_register_rejects_missing_slug_header(self):
        self.response.headers = {"content-type": "application/pdf"}
        with self.assertRaises(AppError):
            await self.client.register_report_pdf({})

    async def test_regenerate_rejects_mismatched_slug_header(self):
        self.response.headers["X-Report-Slug"] = "different-slug"
        with self.assertRaises(AppError):
            await self.client.regenerate_report_pdf(
                {},
                slug="existing-slug",
            )

    async def test_rejects_non_pdf_content_type(self):
        self.response.headers = {"content-type": "application/json"}

        with self.assertRaises(AppError):
            await self.client.register_report_pdf({})

    async def test_rejects_invalid_pdf_signature(self):
        self.response.content = b"not a PDF"

        with self.assertRaises(AppError):
            await self.client.register_report_pdf({})

    async def test_rejects_empty_pdf(self):
        self.response.content = b""

        with self.assertRaises(AppError):
            await self.client.register_report_pdf({})

    async def test_http_status_error_is_wrapped(self):
        request = httpx.Request("POST", f"{BASE_URL}/api/reports/pdf")
        response = httpx.Response(500, request=request)
        self.response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "mock failure",
            request=request,
            response=response,
        )

        with self.assertRaises(AppError) as caught:
            await self.client.register_report_pdf({})

        self.assertEqual(caught.exception.status_code, 502)
        self.assertEqual(caught.exception.error_code, "BIO_AI_REPORTS_ERROR")

    async def test_existing_json_methods_are_unchanged(self):
        self.assertTrue(callable(self.client.register_report))
        self.assertTrue(callable(self.client.regenerate_report))


if __name__ == "__main__":
    unittest.main(verbosity=2)
