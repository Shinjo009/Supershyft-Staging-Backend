"""Unit tests for operator Bio-AI registration reconciliation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.exceptions import AppError
from modules.bioai_report.reconcile_registration import reconcile_bioai_registration_from_audit


@pytest.mark.asyncio
async def test_reconcile_refuses_conflicting_existing_url(monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL",
        "https://bio-ai-reports.supershyft.com",
    )

    audit = SimpleNamespace(
        sync_log_id=55,
        provider="bio_ai_reports",
        api_endpoint_url="https://bio-ai-reports.supershyft.com/api/reports/pdf",
        status="failed",
        user_id=9,
        engagement_id=8,
        request_payload={"assessment_instance_id": 100},
        response_payload={
            "details": {"observed_report_slug": "new-slug"},
        },
        error_message="timeout",
    )

    class FakeResult:
        def scalar_one_or_none(self):
            return audit

    db = AsyncMock()
    db.execute = AsyncMock(return_value=FakeResult())
    db.flush = AsyncMock()

    ihr = SimpleNamespace(
        report_id=1,
        user_id=9,
        engagement_id=8,
        assessment_instance_id=100,
        report_url="https://bio-ai-reports.supershyft.com/r/other-slug",
    )

    monkeypatch.setattr(
        "modules.bioai_report.reconcile_registration.ReportsRepository.get_individual_report_by_assessment",
        AsyncMock(return_value=ihr),
    )

    with pytest.raises(AppError) as caught:
        await reconcile_bioai_registration_from_audit(
            db,
            sync_log_id=55,
            verified_report_url="https://bio-ai-reports.supershyft.com/r/new-slug",
            operator="alice",
            dry_run=False,
        )
    assert caught.value.error_code == "CONFLICTING_REPORT_URL"


@pytest.mark.asyncio
async def test_reconcile_dry_run_and_apply(monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL",
        "https://bio-ai-reports.supershyft.com",
    )

    audit = SimpleNamespace(
        sync_log_id=56,
        provider="bio_ai_reports",
        api_endpoint_url="https://bio-ai-reports.supershyft.com/api/reports/pdf",
        status="pending",
        user_id=9,
        engagement_id=8,
        request_payload={"assessment_instance_id": 100},
        response_payload={},
        error_message=None,
    )

    class FakeResult:
        def scalar_one_or_none(self):
            return audit

    db = AsyncMock()
    db.execute = AsyncMock(return_value=FakeResult())
    db.flush = AsyncMock()

    ihr = SimpleNamespace(
        report_id=1,
        user_id=9,
        engagement_id=8,
        assessment_instance_id=100,
        report_url=None,
    )

    monkeypatch.setattr(
        "modules.bioai_report.reconcile_registration.ReportsRepository.get_individual_report_by_assessment",
        AsyncMock(return_value=ihr),
    )

    updates: list[dict] = []

    async def fake_update(self, db, **kwargs):
        updates.append(kwargs)

    monkeypatch.setattr(
        "modules.bioai_report.reconcile_registration.AuditRepository.update_sync_log_status",
        fake_update,
    )

    preview = await reconcile_bioai_registration_from_audit(
        db,
        sync_log_id=56,
        verified_report_url="https://bio-ai-reports.supershyft.com/r/new-slug",
        operator="alice",
        dry_run=True,
    )
    assert preview["dry_run"] is True
    assert ihr.report_url is None
    assert updates == []

    applied = await reconcile_bioai_registration_from_audit(
        db,
        sync_log_id=56,
        verified_report_url="https://bio-ai-reports.supershyft.com/r/new-slug",
        operator="alice",
        dry_run=False,
    )
    assert applied["dry_run"] is False
    assert ihr.report_url == "https://bio-ai-reports.supershyft.com/r/new-slug"
    assert updates and updates[0]["status"] == "reconciled"
    assert updates[0]["response_payload"]["reconciliation"]["operator"] == "alice"


# ── report_s3_key handling: keep only the key for the verified slug ─────────

VERIFIED_URL = "https://bio-ai-reports.supershyft.com/r/new-slug"


async def _apply_reconcile(monkeypatch, *, report_url, report_s3_key, dry_run=False):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL",
        "https://bio-ai-reports.supershyft.com",
    )
    audit = SimpleNamespace(
        sync_log_id=57,
        provider="bio_ai_reports",
        api_endpoint_url="https://bio-ai-reports.supershyft.com/api/reports/pdf",
        status="pending",
        user_id=9,
        engagement_id=8,
        request_payload={"assessment_instance_id": 100},
        response_payload={},
        error_message=None,
    )

    class FakeResult:
        def scalar_one_or_none(self):
            return audit

    db = AsyncMock()
    db.execute = AsyncMock(return_value=FakeResult())
    db.flush = AsyncMock()
    ihr = SimpleNamespace(
        report_id=1,
        user_id=9,
        engagement_id=8,
        assessment_instance_id=100,
        report_url=report_url,
        report_s3_key=report_s3_key,
    )
    monkeypatch.setattr(
        "modules.bioai_report.reconcile_registration.ReportsRepository.get_individual_report_by_assessment",
        AsyncMock(return_value=ihr),
    )

    async def fake_update(self, db, **kwargs):
        return None

    monkeypatch.setattr(
        "modules.bioai_report.reconcile_registration.AuditRepository.update_sync_log_status",
        fake_update,
    )
    await reconcile_bioai_registration_from_audit(
        db,
        sync_log_id=57,
        verified_report_url=VERIFIED_URL,
        operator="alice",
        dry_run=dry_run,
    )
    return ihr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior_url",
    [
        None,
        "https://storages.metsights.com/reports/X_MHR.pdf",
        "https://reportsauraehealth.s3.ap-south-1.amazonaws.com/auraeaireports/x.pdf",
    ],
)
async def test_reconcile_clears_key_that_does_not_match_verified_slug(monkeypatch, prior_url):
    ihr = await _apply_reconcile(
        monkeypatch, report_url=prior_url, report_s3_key="bioai/old-slug.pdf"
    )
    assert ihr.report_url == VERIFIED_URL
    assert ihr.report_s3_key is None


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_url", [None, VERIFIED_URL])
async def test_reconcile_keeps_key_for_verified_slug(monkeypatch, prior_url):
    ihr = await _apply_reconcile(
        monkeypatch, report_url=prior_url, report_s3_key="bioai/new-slug.pdf"
    )
    assert ihr.report_url == VERIFIED_URL
    assert ihr.report_s3_key == "bioai/new-slug.pdf"


@pytest.mark.asyncio
async def test_reconcile_never_invents_a_key(monkeypatch):
    ihr = await _apply_reconcile(monkeypatch, report_url=None, report_s3_key=None)
    assert ihr.report_url == VERIFIED_URL
    assert ihr.report_s3_key is None


@pytest.mark.asyncio
async def test_reconcile_dry_run_leaves_stale_key_untouched(monkeypatch):
    ihr = await _apply_reconcile(
        monkeypatch, report_url=None, report_s3_key="bioai/old-slug.pdf", dry_run=True
    )
    assert ihr.report_url is None
    assert ihr.report_s3_key == "bioai/old-slug.pdf"


@pytest.mark.asyncio
async def test_reconcile_rerun_is_idempotent(monkeypatch):
    ihr = await _apply_reconcile(
        monkeypatch, report_url=None, report_s3_key="bioai/old-slug.pdf"
    )
    ihr2 = await _apply_reconcile(
        monkeypatch, report_url=ihr.report_url, report_s3_key=ihr.report_s3_key
    )
    assert (ihr2.report_url, ihr2.report_s3_key) == (VERIFIED_URL, None)
