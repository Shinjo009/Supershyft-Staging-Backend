"""Unit tests for Bio-AI PDF registration → private S3 upload (Batch 2)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.bioai_report.client import BioAiPdfResult
from modules.bioai_report.pdf_registration import (
    BioAiPermanentReportResult,
    bioai_s3_key_for_slug,
    register_permanent_bio_ai_report_url,
    regenerate_permanent_bio_ai_report_url,
    summarize_bioai_pdf_result,
)
from modules.reports.report_s3_storage import ReportS3StorageError
from modules.reports.report_timestamps import (
    set_bioai_report_s3_key,
    set_bioai_report_url,
)


PDF = b"%PDF-1.7\nbioai mock content"
SLUG = "stable-slug-123"
LEGACY_URL = f"https://bio-ai-reports.supershyft.com/r/{SLUG}"
S3_KEY = f"bioai/{SLUG}.pdf"


def _patch_base_url(monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL",
        "https://bio-ai-reports.supershyft.com",
    )


async def _fake_tracked(
    db,
    *,
    provider,
    api_url,
    engagement_id,
    user_id,
    request_payload,
    operation,
    reraise=True,
):
    return await operation()


async def _fake_generate(*args, **kwargs):
    return {
        "patient": {"name": "Jane"},
        "report_metadata": {"record_id": "R1", "disease_count": 1, "engine_version": "t"},
    }


@pytest.fixture
def registration_harness(monkeypatch):
    _patch_base_url(monkeypatch)
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._generate_bioreport_payload",
        _fake_generate,
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_s3_key",
        AsyncMock(return_value=None),
    )
    audit_payloads: list[object] = []

    async def tracking_wrapper(
        db,
        *,
        provider,
        api_url,
        engagement_id,
        user_id,
        request_payload,
        operation,
        reraise=True,
    ):
        result = await operation()
        audit_payloads.append(result)
        return result

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.tracked_integration_call",
        tracking_wrapper,
    )
    return {
        "audit_payloads": audit_payloads,
        # Avoid importing the full BioReportService dependency graph in unit tests.
        "bio_report_service": object(),
    }


def test_bioai_s3_key_for_slug_is_stable():
    assert bioai_s3_key_for_slug(SLUG) == S3_KEY
    assert bioai_s3_key_for_slug(f" {SLUG} ") == S3_KEY


def test_summarize_bioai_pdf_result_excludes_bytes():
    pdf = BioAiPdfResult(pdf_bytes=PDF, slug=SLUG, report_url=LEGACY_URL)
    summary = summarize_bioai_pdf_result(pdf)
    assert summary == {
        "slug": SLUG,
        "report_url": LEGACY_URL,
        "pdf_bytes_length": len(PDF),
    }
    assert b"%PDF" not in str(summary).encode()
    assert "pdf_bytes" not in summary


@pytest.mark.asyncio
async def test_register_uploads_pdf_to_stable_s3_key(registration_harness, monkeypatch):
    class FakeClient:
        async def register_report_pdf(self, payload):
            return BioAiPdfResult(pdf_bytes=PDF, slug=SLUG, report_url=LEGACY_URL)

        async def register_report(self, payload):
            raise AssertionError("JSON fallback should not run when PDF succeeds")

    upload = MagicMock(return_value=S3_KEY)
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        upload,
    )

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    assert result.report_url == LEGACY_URL
    assert result.s3_key == S3_KEY
    assert result.slug == SLUG
    upload.assert_called_once_with(PDF, S3_KEY)

    # Audit payloads must never include raw PDF bytes.
    for payload in registration_harness["audit_payloads"]:
        assert not isinstance(payload, BioAiPdfResult)
        if isinstance(payload, dict):
            assert "pdf_bytes" not in payload
            assert PDF not in payload.values()


@pytest.mark.asyncio
async def test_register_persists_key_on_individual_health_report(
    registration_harness, monkeypatch
):
    class FakeClient:
        async def register_report_pdf(self, payload):
            return BioAiPdfResult(pdf_bytes=PDF, slug=SLUG, report_url=LEGACY_URL)

    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        MagicMock(return_value=S3_KEY),
    )

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    ihr = SimpleNamespace(report_url=None, report_s3_key=None, report_received_at=None)
    set_bioai_report_url(ihr, result.report_url)
    if result.s3_key:
        set_bioai_report_s3_key(ihr, result.s3_key)

    assert ihr.report_url == LEGACY_URL
    assert ihr.report_s3_key == S3_KEY
    assert ihr.report_url != S3_KEY
    assert "X-Amz-" not in (ihr.report_url or "")


@pytest.mark.asyncio
async def test_regenerate_overwrites_same_stable_key(registration_harness, monkeypatch):
    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            assert slug == SLUG
            return BioAiPdfResult(pdf_bytes=PDF + b"\nv2", slug=SLUG, report_url=LEGACY_URL)

        async def regenerate_report(self, payload, *, slug):
            raise AssertionError("JSON fallback should not run when PDF succeeds")

    upload = MagicMock(return_value=S3_KEY)
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        upload,
    )

    result = await regenerate_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        report_url=LEGACY_URL,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    assert result.report_url == LEGACY_URL
    assert result.s3_key == S3_KEY
    upload.assert_called_once_with(PDF + b"\nv2", S3_KEY)


@pytest.mark.asyncio
async def test_regenerate_rejects_slug_mismatch(registration_harness, monkeypatch):
    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            return BioAiPdfResult(
                pdf_bytes=PDF,
                slug="other-slug",
                report_url="https://bio-ai-reports.supershyft.com/r/other-slug",
            )

        async def regenerate_report(self, payload, *, slug):
            # PDF path raises before fallback assignment; fallback still available.
            return {"url": LEGACY_URL, "slug": slug}

    upload = MagicMock()
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        upload,
    )

    # Client validates expected_slug in real code; here FakeClient returns mismatch
    # from regenerate_report_pdf which our wrapper also rejects → falls back to JSON.
    result = await regenerate_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        report_url=LEGACY_URL,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    assert result.report_url == LEGACY_URL
    assert result.s3_key is None
    upload.assert_not_called()


@pytest.mark.asyncio
async def test_pdf_endpoint_failure_falls_back_to_json_url(
    registration_harness, monkeypatch
):
    class FakeClient:
        async def register_report_pdf(self, payload):
            raise RuntimeError("PDF endpoint unavailable")

        async def register_report(self, payload):
            return {"url": LEGACY_URL, "slug": SLUG}

    upload = MagicMock()
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        upload,
    )

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    assert result.report_url == LEGACY_URL
    assert result.s3_key is None
    upload.assert_not_called()


@pytest.mark.asyncio
async def test_s3_upload_failure_preserves_legacy_url(registration_harness, monkeypatch):
    class FakeClient:
        async def register_report_pdf(self, payload):
            return BioAiPdfResult(pdf_bytes=PDF, slug=SLUG, report_url=LEGACY_URL)

    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        MagicMock(side_effect=ReportS3StorageError("upload failed")),
    )

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    assert result.report_url == LEGACY_URL
    assert result.s3_key is None


@pytest.mark.asyncio
async def test_failed_regeneration_upload_does_not_clear_existing_key(
    registration_harness, monkeypatch
):
    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            return BioAiPdfResult(pdf_bytes=PDF, slug=SLUG, report_url=LEGACY_URL)

    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        MagicMock(side_effect=ReportS3StorageError("upload failed")),
    )

    existing = SimpleNamespace(
        report_url=LEGACY_URL,
        report_s3_key=S3_KEY,
        report_received_at="kept",
    )

    result = await regenerate_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        report_url=LEGACY_URL,
        engagement_id=7,
        user_id=9,
        bio_report_service=registration_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )

    # Caller must only write s3_key when present.
    set_bioai_report_url(existing, result.report_url)
    if result.s3_key:
        set_bioai_report_s3_key(existing, result.s3_key)

    assert result.s3_key is None
    assert existing.report_url == LEGACY_URL
    assert existing.report_s3_key == S3_KEY


@pytest.mark.asyncio
async def test_register_reuses_existing_without_creating_duplicate(
    monkeypatch,
):
    _patch_base_url(monkeypatch)
    create_called = {"count": 0}

    class FakeClient:
        async def register_report_pdf(self, payload):
            create_called["count"] += 1
            return BioAiPdfResult(pdf_bytes=PDF, slug="new", report_url=LEGACY_URL)

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=LEGACY_URL),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_s3_key",
        AsyncMock(return_value=S3_KEY),
    )

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=42,
        engagement_id=7,
        user_id=9,
        bio_report_service=object(),
        bio_ai_reports_client=FakeClient(),
    )

    assert result == BioAiPermanentReportResult(
        report_url=LEGACY_URL,
        s3_key=S3_KEY,
        slug=SLUG,
    )
    assert create_called["count"] == 0


@pytest.mark.asyncio
async def test_client_slug_mismatch_raises_before_s3(monkeypatch):
    """Real client regenerate_report_pdf validates expected_slug."""
    from modules.bioai_report.client import BioAiReportsClient
    from core.exceptions import AppError

    class FakeResponse:
        status_code = 200
        headers = {
            "content-type": "application/pdf",
            "X-Report-Slug": "wrong-slug",
        }
        content = PDF

        def raise_for_status(self):
            return None

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None):
            return FakeResponse()

    monkeypatch.setattr(
        "modules.bioai_report.client.settings.BIO_AI_REPORTS_BASE_URL",
        "https://bio-ai-reports.supershyft.com",
    )
    monkeypatch.setattr("modules.bioai_report.client.httpx.AsyncClient", FakeAsyncClient)

    client = BioAiReportsClient()
    with pytest.raises(AppError, match="different report slug"):
        await client.regenerate_report_pdf({"patient": {}}, slug=SLUG)
