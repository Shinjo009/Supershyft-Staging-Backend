"""App "Download" buttons serve a short-lived private S3 link when a trusted S3 copy exists."""

from __future__ import annotations

import pytest

from modules.reports import report_download_url
from modules.reports import service as reports_service

BASE = "https://supershyft.com/reports"
BLOOD_URL = f"{BASE}/AaAaAaAaAaAaAaAa.pdf"
BLOOD_KEY = "blood/AaAaAaAaAaAaAaAa.pdf"
BIO_URL = "https://bio-ai-reports.supershyft.com/r/abcDEF123_-xyz"
BIO_KEY = "bioai/abcDEF123_-xyz.pdf"
PRESIGNED = "https://bucket.s3.ap-south-1.amazonaws.com/x?X-Amz-Signature=sig"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "BLOOD_REPORTS_BASE_URL", BASE, raising=False)


@pytest.fixture
def presign_calls(monkeypatch):
    calls = []

    def fake(key, *, filename=None, expires_in=None):
        calls.append((key, filename, expires_in))
        return PRESIGNED

    monkeypatch.setattr(report_download_url, "generate_presigned_report_url", fake)
    return calls


def test_bio_ai_trusted_key_returns_presigned_download(presign_calls):
    assert reports_service._app_bio_ai_download_url(BIO_URL, BIO_KEY) == PRESIGNED
    assert presign_calls == [
        (BIO_KEY, "Bio-AI-Health-Report.pdf", reports_service.APP_REPORT_DOWNLOAD_EXPIRY_SECONDS)
    ]


@pytest.mark.parametrize("key", [None, "", "bioai/other.pdf"])
def test_bio_ai_missing_or_mismatched_key_keeps_legacy_url(presign_calls, key):
    assert reports_service._app_bio_ai_download_url(BIO_URL, key) == BIO_URL
    assert presign_calls == []


def test_blood_trusted_key_returns_presigned_download(presign_calls):
    assert reports_service._app_blood_download_url(BLOOD_URL, BLOOD_KEY) == PRESIGNED
    assert presign_calls == [
        (BLOOD_KEY, "Blood-Report.pdf", reports_service.APP_REPORT_DOWNLOAD_EXPIRY_SECONDS)
    ]


@pytest.mark.parametrize("key", [None, "blood/BbBbBbBbBbBbBbBb.pdf"])
def test_blood_missing_or_mismatched_key_keeps_legacy_url(presign_calls, key):
    assert reports_service._app_blood_download_url(BLOOD_URL, key) == BLOOD_URL
    assert presign_calls == []


def test_presign_failure_falls_back_to_legacy_url(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("s3 down")

    monkeypatch.setattr(report_download_url, "generate_presigned_report_url", boom)
    assert reports_service._app_bio_ai_download_url(BIO_URL, BIO_KEY) == BIO_URL
    assert reports_service._app_blood_download_url(BLOOD_URL, BLOOD_KEY) == BLOOD_URL
