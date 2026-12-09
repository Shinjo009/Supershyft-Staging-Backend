"""Unit tests for Bio-AI PDF registration → private S3 upload (Batch 2)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.exceptions import AppError
from modules.bioai_report.client import (
    BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
    BioAiPdfResult,
)
from modules.bioai_report.pdf_registration import (
    BioAiPermanentReportResult,
    bioai_s3_key_for_slug,
    register_permanent_bio_ai_report_url,
    regenerate_permanent_bio_ai_report_url,
    summarize_bioai_pdf_result,
)
from modules.reports.report_download_url import resolve_report_url_for_notification_channel
from modules.reports.report_s3_storage import ReportS3StorageError
from modules.reports.report_timestamps import apply_bioai_permanent_report_result


def _unsupported_pdf_error(status: int = 404) -> AppError:
    return AppError(
        status_code=502,
        error_code=BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
        message=f"bio-ai-reports PDF endpoint unsupported (HTTP {status})",
        details={"upstream_status": status},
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
    from contextlib import asynccontextmanager

    from core.config import settings

    class _FakeLockHandle:
        async def verify_held(self) -> None:
            return None

    @asynccontextmanager
    async def _noop_lock(*_args, **_kwargs):
        yield _FakeLockHandle()

    _patch_base_url(monkeypatch)
    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.bioai_registration_lock",
        _noop_lock,
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.require_uncertain_audit_cutover_for_create",
        AsyncMock(return_value=None),
    )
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
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.raise_if_uncertain_bio_ai_registration",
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
    # Unit tests run with db=None: record the pre-regenerate key clear instead of
    # executing SQL (its SQL is covered in test_bioai_regenerate_key_clear.py).
    clear_key = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._clear_bioai_s3_key_before_regenerate",
        clear_key,
    )
    return {
        "audit_payloads": audit_payloads,
        "clear_key": clear_key,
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
    assert result.s3_refreshed is True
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
    apply_bioai_permanent_report_result(ihr, result)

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
    apply_bioai_permanent_report_result(existing, result)

    assert result.report_url == LEGACY_URL
    assert result.s3_key == S3_KEY
    assert result.s3_refreshed is True
    assert existing.report_s3_key == S3_KEY
    upload.assert_called_once_with(PDF + b"\nv2", S3_KEY)


@pytest.mark.asyncio
async def test_regenerate_rejects_slug_mismatch_without_json_fallback(
    registration_harness, monkeypatch
):
    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            return BioAiPdfResult(
                pdf_bytes=PDF,
                slug="other-slug",
                report_url="https://bio-ai-reports.supershyft.com/r/other-slug",
            )

        async def regenerate_report(self, payload, *, slug):
            raise AssertionError("JSON fallback must not run for slug mismatch")

    upload = MagicMock()
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        upload,
    )

    with pytest.raises(AppError, match="different report slug"):
        await regenerate_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=42,
            report_url=LEGACY_URL,
            engagement_id=7,
            user_id=9,
            bio_report_service=registration_harness["bio_report_service"],
            bio_ai_reports_client=FakeClient(),
        )
    upload.assert_not_called()


@pytest.mark.asyncio
async def test_pdf_endpoint_unsupported_falls_back_to_json_url(
    registration_harness, monkeypatch
):
    class FakeClient:
        async def register_report_pdf(self, payload):
            raise _unsupported_pdf_error(404)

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
    assert result.s3_refreshed is False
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
    assert result.s3_refreshed is False


@pytest.mark.asyncio
async def test_regenerate_pdf_success_but_s3_upload_failure_clears_existing_key(
    registration_harness, monkeypatch
):
    """Hostinger PDF regen succeeded; S3 upload failed → clear stale DB key."""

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
    apply_bioai_permanent_report_result(existing, result)

    assert result.s3_key is None
    assert result.s3_refreshed is False
    assert existing.report_url == LEGACY_URL
    assert existing.report_s3_key is None


@pytest.mark.asyncio
async def test_regenerate_json_fallback_clears_existing_s3_key(
    registration_harness, monkeypatch
):
    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            raise _unsupported_pdf_error(405)

        async def regenerate_report(self, payload, *, slug):
            return {"url": LEGACY_URL, "slug": slug}

    upload = MagicMock()
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        upload,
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
    apply_bioai_permanent_report_result(existing, result)

    assert result.s3_refreshed is False
    assert result.s3_key is None
    assert existing.report_s3_key is None
    upload.assert_not_called()


@pytest.mark.asyncio
async def test_regeneration_failure_after_key_clear_leaves_no_stale_key(
    registration_harness, monkeypatch
):
    """H1: the stored key is cleared (and committed) before Hostinger is called.

    If Hostinger regenerated but our call then failed, a kept key would keep
    delivering the old PDF for this slug; with it cleared, delivery uses the URL.
    """
    clear_key = registration_harness["clear_key"]

    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            assert clear_key.await_count == 1, "key must be cleared before Hostinger"
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports PDF request failed",
            )

        async def regenerate_report(self, payload, *, slug):
            raise AssertionError("JSON fallback must not run on PDF transport failure")

    existing = SimpleNamespace(
        report_url=LEGACY_URL,
        report_s3_key=S3_KEY,
        report_received_at="kept",
    )

    with pytest.raises(AppError, match="PDF request failed"):
        await regenerate_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=42,
            report_url=LEGACY_URL,
            engagement_id=7,
            user_id=9,
            bio_report_service=registration_harness["bio_report_service"],
            bio_ai_reports_client=FakeClient(),
        )

    clear_key.assert_awaited_once_with(None, slug=SLUG)
    # Callers must not apply a result when regeneration raised: the in-memory
    # row is untouched; the database key was already cleared above.
    assert existing.report_s3_key == S3_KEY
    assert existing.report_url == LEGACY_URL


def test_cleared_s3_key_forces_legacy_url_for_email_and_whatsapp(monkeypatch):
    mock_presign = MagicMock(return_value="https://example.invalid/presigned")
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        mock_presign,
    )
    ihr = SimpleNamespace(report_url=LEGACY_URL, report_s3_key=S3_KEY)
    apply_bioai_permanent_report_result(
        ihr,
        BioAiPermanentReportResult(
            report_url=LEGACY_URL,
            s3_key=None,
            slug=SLUG,
            s3_refreshed=False,
        ),
    )
    assert ihr.report_s3_key is None

    whatsapp = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=ihr.report_s3_key,
        legacy_url=ihr.report_url,
    )
    email = resolve_report_url_for_notification_channel(
        channel="email",
        s3_key=ihr.report_s3_key,
        legacy_url=ihr.report_url,
    )
    assert whatsapp == LEGACY_URL
    assert email == LEGACY_URL
    mock_presign.assert_not_called()


@pytest.mark.asyncio
async def test_regenerate_participant_caller_clears_stale_key_on_json_fallback(
    registration_harness, monkeypatch
):
    """Exercise the same apply helper used by regenerate_participant_bio_ai."""

    class FakeClient:
        async def regenerate_report_pdf(self, payload, *, slug):
            raise _unsupported_pdf_error(415)

        async def regenerate_report(self, payload, *, slug):
            return {"url": LEGACY_URL, "slug": slug}

    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        MagicMock(),
    )
    ihr = SimpleNamespace(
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
    # Mirrors modules/engagements/regenerate_participant_bio_ai.py
    apply_bioai_permanent_report_result(ihr, result)
    returned_key = result.s3_key if result.s3_refreshed else None

    assert ihr.report_s3_key is None
    assert returned_key is None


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
        s3_refreshed=True,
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
