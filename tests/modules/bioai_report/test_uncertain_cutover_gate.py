"""Cutover gating for Bio-AI uncertain-registration protection."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.config import settings
from core.exceptions import AppError
from modules.bioai_report.pdf_registration import (
    lookup_uncertain_bio_ai_registration_attempt,
    raise_if_uncertain_bio_ai_registration,
    register_permanent_bio_ai_report_url,
)
from modules.bioai_report.uncertain_cutover import (
    BIO_AI_REPORTS_CUTOVER_INVALID,
    BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE,
    BIO_AI_REPORTS_CUTOVER_REQUIRED,
    audit_created_at_is_post_cutover,
    parse_uncertain_audit_cutover,
    require_uncertain_audit_cutover_configured,
    require_uncertain_audit_cutover_for_create,
)


BASE = "https://bio-ai-reports.supershyft.com"
CUTOVER = datetime(2026, 5, 8, 12, 0, tzinfo=timezone.utc)


class _FakeLockHandle:
    async def verify_held(self) -> None:
        return None


@asynccontextmanager
async def _noop_lock(*_args, **_kwargs):
    yield _FakeLockHandle()


def _db_returning_now(when: datetime):
    class FakeDb:
        async def execute(self, stmt):
            sql = str(stmt)
            if "now()" in sql.lower():
                result = MagicMock()
                result.scalar_one = MagicMock(return_value=when)
                return result
            result = MagicMock()
            result.all = MagicMock(return_value=[])
            return result

    return FakeDb()


@pytest.fixture
def cutover_configured(monkeypatch):
    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", BASE)


def test_parse_rejects_empty_and_naive_and_invalid():
    with pytest.raises(ValueError):
        parse_uncertain_audit_cutover("")
    with pytest.raises(ValueError):
        parse_uncertain_audit_cutover("not-a-date")
    with pytest.raises(ValueError):
        parse_uncertain_audit_cutover("2026-05-08T12:00:00")  # naive
    assert parse_uncertain_audit_cutover("2026-05-08T12:00:00Z") == CUTOVER


@pytest.mark.asyncio
async def test_unset_cutover_require_create_fails(monkeypatch):
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "")
    with pytest.raises(AppError) as caught:
        await require_uncertain_audit_cutover_for_create(None)
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_REQUIRED
    assert caught.value.status_code == 503


@pytest.mark.asyncio
async def test_invalid_cutover_require_create_fails(monkeypatch):
    monkeypatch.setattr(
        settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "not-a-date"
    )
    with pytest.raises(AppError) as caught:
        require_uncertain_audit_cutover_configured()
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_INVALID
    assert caught.value.status_code == 503
    assert caught.value.details.get("retryable") is False


@pytest.mark.asyncio
async def test_naive_cutover_require_create_fails(monkeypatch):
    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00",
    )
    with pytest.raises(AppError) as caught:
        require_uncertain_audit_cutover_configured()
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_INVALID


@pytest.mark.asyncio
async def test_future_cutover_require_create_fails(cutover_configured):
    db_now = CUTOVER - timedelta(hours=1)
    with pytest.raises(AppError) as caught:
        await require_uncertain_audit_cutover_for_create(_db_returning_now(db_now))
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE
    assert caught.value.status_code == 503
    assert caught.value.details.get("retryable") is True


@pytest.mark.asyncio
async def test_cutover_equal_to_database_time_is_active(cutover_configured):
    assert (
        await require_uncertain_audit_cutover_for_create(_db_returning_now(CUTOVER))
        == CUTOVER
    )


@pytest.mark.asyncio
async def test_cutover_earlier_than_database_time_is_active(cutover_configured):
    db_now = CUTOVER + timedelta(minutes=5)
    assert (
        await require_uncertain_audit_cutover_for_create(_db_returning_now(db_now))
        == CUTOVER
    )


def test_unset_cutover_does_not_treat_rows_as_post_cutover(monkeypatch):
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "")
    assert audit_created_at_is_post_cutover(datetime.now(timezone.utc)) is False


@pytest.mark.asyncio
async def test_create_blocked_when_cutover_unset_but_reuse_works(monkeypatch):
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "")
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", BASE)
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=f"{BASE}/r/existing"),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_s3_key",
        AsyncMock(return_value=None),
    )

    reused = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=1,
        engagement_id=2,
        user_id=3,
        bio_report_service=object(),
    )
    assert reused.report_url.endswith("/r/existing")

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=None),
    )
    with pytest.raises(AppError) as caught:
        await register_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=1,
            engagement_id=2,
            user_id=3,
            bio_report_service=object(),
        )
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_REQUIRED


@pytest.mark.asyncio
async def test_existing_report_reuse_while_future_cutover_gates_creation(
    monkeypatch, cutover_configured
):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=f"{BASE}/r/reuse-future"),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_s3_key",
        AsyncMock(return_value=None),
    )
    reused = await register_permanent_bio_ai_report_url(
        db=_db_returning_now(CUTOVER - timedelta(hours=2)),
        assessment_instance_id=1,
        engagement_id=2,
        user_id=3,
        bio_report_service=object(),
    )
    assert reused.report_url.endswith("/r/reuse-future")


@pytest.mark.asyncio
async def test_future_cutover_blocks_at_create_gate_with_harness(
    monkeypatch, cutover_configured
):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.bioai_registration_lock",
        _noop_lock,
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
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._generate_bioreport_payload",
        AsyncMock(return_value={"patient": {"name": "A"}}),
    )

    async def passthrough(db, *, operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.tracked_integration_call",
        passthrough,
    )

    with pytest.raises(AppError) as caught:
        await register_permanent_bio_ai_report_url(
            db=_db_returning_now(CUTOVER - timedelta(minutes=1)),
            assessment_instance_id=1,
            engagement_id=2,
            user_id=3,
            bio_report_service=object(),
        )
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE


@pytest.mark.asyncio
async def test_registration_begins_before_cutover_but_gate_after_allows_create(
    monkeypatch, cutover_configured
):
    """Configured early; DB clock at create gate is past cutover → create proceeds."""
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.bioai_registration_lock",
        _noop_lock,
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
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._generate_bioreport_payload",
        AsyncMock(return_value={"patient": {"name": "A"}}),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._upload_bioai_pdf_bytes",
        MagicMock(return_value="bioai/x.pdf"),
    )

    class PdfResult:
        slug = "late-gate"
        report_url = f"{BASE}/r/late-gate"
        pdf_bytes = b"%PDF-1.4"

    class Client:
        async def register_report_pdf(self, _payload):
            return PdfResult()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.BioAiReportsClient",
        lambda: Client(),
    )

    async def passthrough(db, *, operation, **_kwargs):
        return await operation()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.tracked_integration_call",
        passthrough,
    )

    result = await register_permanent_bio_ai_report_url(
        db=_db_returning_now(CUTOVER + timedelta(seconds=1)),
        assessment_instance_id=1,
        engagement_id=2,
        user_id=3,
        bio_report_service=object(),
        bio_ai_reports_client=Client(),
    )
    assert result.slug == "late-gate"


@pytest.mark.asyncio
async def test_legacy_pre_cutover_rows_do_not_block(cutover_configured):
    before = CUTOVER - timedelta(seconds=1)

    class Row:
        sync_log_id = 1
        status = "pending"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = None
        error_message = None
        created_at = before

    class FakeDb:
        async def execute(self, stmt):
            return MagicMock(all=lambda: [Row()])

    assert (
        await lookup_uncertain_bio_ai_registration_attempt(
            FakeDb(), user_id=1, engagement_id=2
        )
        is None
    )


@pytest.mark.asyncio
async def test_post_cutover_pending_and_uncertain_failed_block(cutover_configured):
    after = CUTOVER + timedelta(seconds=1)

    class Pending:
        sync_log_id = 2
        status = "pending"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = None
        error_message = None
        created_at = after

    class UncertainFailed:
        sync_log_id = 3
        status = "failed"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = {
            "error_code": "BIO_AI_REPORTS_ERROR",
            "details": {"request_may_have_reached_hostinger": True},
        }
        error_message = "timeout"
        created_at = after

    class KnownSafeFailed:
        sync_log_id = 4
        status = "failed"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = {
            "error_code": "BIO_AI_REPORTS_ERROR",
            "details": {"request_may_have_reached_hostinger": False},
        }
        error_message = "validation"
        created_at = after

    class FakeDb:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, stmt):
            return MagicMock(all=lambda: self._rows)

    pending = await lookup_uncertain_bio_ai_registration_attempt(
        FakeDb([Pending()]), user_id=1, engagement_id=2
    )
    assert pending is not None and pending["sync_log_id"] == 2

    failed = await lookup_uncertain_bio_ai_registration_attempt(
        FakeDb([UncertainFailed()]), user_id=1, engagement_id=2
    )
    assert failed is not None and failed["sync_log_id"] == 3

    assert (
        await lookup_uncertain_bio_ai_registration_attempt(
            FakeDb([KnownSafeFailed()]), user_id=1, engagement_id=2
        )
        is None
    )

    with pytest.raises(AppError) as caught:
        await raise_if_uncertain_bio_ai_registration(
            FakeDb([Pending()]),
            user_id=1,
            engagement_id=2,
            assessment_instance_id=9,
        )
    assert caught.value.error_code == "BIO_AI_REPORTS_RECONCILIATION_REQUIRED"
