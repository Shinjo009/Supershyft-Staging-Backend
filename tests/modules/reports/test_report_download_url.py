"""Unit tests for send-time report download URL resolution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.reports import report_download_url as download_url
from modules.reports.report_download_url import resolve_report_url_for_notification_channel
from modules.reports.report_s3_storage import ReportS3StorageError


LEGACY_URL = "https://supershyft.com/reports/AbCdEfGhIjKlMnOp.pdf"
PRESIGNED_URL = (
    "https://supershyft-reports-prod-ap-south-1.s3.ap-south-1.amazonaws.com/"
    "blood/AbCdEfGhIjKlMnOp.pdf?X-Amz-Expires=1200&X-Amz-Signature=abc"
)
S3_KEY = "blood/AbCdEfGhIjKlMnOp.pdf"


def test_resolve_prefers_presigned_url_when_s3_key_present(monkeypatch):
    mock_presign = MagicMock(return_value=PRESIGNED_URL)
    monkeypatch.setattr(download_url, "generate_presigned_report_url", mock_presign)

    result = download_url.resolve_report_download_url(
        s3_key=S3_KEY,
        legacy_url=LEGACY_URL,
    )

    assert result == PRESIGNED_URL
    mock_presign.assert_called_once_with(
        S3_KEY,
        filename=None,
        expires_in=None,
    )


def test_resolve_falls_back_to_legacy_when_s3_key_absent(monkeypatch):
    mock_presign = MagicMock()
    monkeypatch.setattr(download_url, "generate_presigned_report_url", mock_presign)

    result = download_url.resolve_report_download_url(
        s3_key=None,
        legacy_url=LEGACY_URL,
    )

    assert result == LEGACY_URL
    mock_presign.assert_not_called()


def test_resolve_falls_back_to_legacy_when_presign_fails(monkeypatch):
    monkeypatch.setattr(
        download_url,
        "generate_presigned_report_url",
        MagicMock(side_effect=ReportS3StorageError("boom")),
    )

    result = download_url.resolve_report_download_url(
        s3_key=S3_KEY,
        legacy_url=LEGACY_URL,
    )

    assert result == LEGACY_URL


def test_resolve_falls_back_when_presign_returns_non_http(monkeypatch):
    monkeypatch.setattr(
        download_url,
        "generate_presigned_report_url",
        MagicMock(return_value=S3_KEY),
    )

    result = download_url.resolve_report_download_url(
        s3_key=S3_KEY,
        legacy_url=LEGACY_URL,
    )

    assert result == LEGACY_URL


def test_resolve_never_returns_s3_object_key_as_url(monkeypatch):
    monkeypatch.setattr(
        download_url,
        "generate_presigned_report_url",
        MagicMock(side_effect=ValueError("bad key")),
    )

    result = download_url.resolve_report_download_url(
        s3_key=S3_KEY,
        legacy_url=S3_KEY,
    )

    assert result is None


def test_resolve_does_not_persist_presigned_url(monkeypatch):
    """Pure function: callers must not write the result to DB; assert no side effects."""
    mock_presign = MagicMock(return_value=PRESIGNED_URL)
    monkeypatch.setattr(download_url, "generate_presigned_report_url", mock_presign)
    target = SimpleNamespace(
        diagnostic_report_url=LEGACY_URL,
        diagnostic_report_s3_key=S3_KEY,
    )

    result = download_url.resolve_report_download_url(
        s3_key=target.diagnostic_report_s3_key,
        legacy_url=target.diagnostic_report_url,
    )

    assert result == PRESIGNED_URL
    assert target.diagnostic_report_url == LEGACY_URL
    assert target.diagnostic_report_s3_key == S3_KEY
    assert target.diagnostic_report_url != PRESIGNED_URL


def test_channel_helper_presigns_only_for_whatsapp(monkeypatch):
    mock_presign = MagicMock(return_value=PRESIGNED_URL)
    monkeypatch.setattr(download_url, "generate_presigned_report_url", mock_presign)

    whatsapp = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=S3_KEY,
        legacy_url=LEGACY_URL,
    )
    email = resolve_report_url_for_notification_channel(
        channel="email",
        s3_key=S3_KEY,
        legacy_url=LEGACY_URL,
    )

    assert whatsapp == PRESIGNED_URL
    assert email == LEGACY_URL
    mock_presign.assert_called_once()


@pytest.mark.asyncio
async def test_clear_blood_report_data_clears_s3_key_without_deleting_s3_object():
    from modules.reports.blood_booking_reports import clear_blood_report_data_for_participant

    row = SimpleNamespace(
        blood_parameters={"x": 1},
        blood_report_raw={"y": 2},
        diagnostic_report_url=LEGACY_URL,
        diagnostic_report_s3_key=S3_KEY,
        blood_parameters_full_report=True,
        blood_parameters_verified_at="2026-01-01",
        report_received_at="2026-01-01",
    )
    result = MagicMock()
    result.scalars.return_value.all.return_value = [row]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    db.add = MagicMock()
    db.flush = AsyncMock()

    with patch(
        "modules.reports.report_s3_storage._get_s3_client"
    ) as mock_client_factory:
        await clear_blood_report_data_for_participant(
            db,
            engagement_participant_id=42,
        )
        mock_client_factory.assert_not_called()

    assert row.diagnostic_report_url is None
    assert row.diagnostic_report_s3_key is None
    assert row.blood_parameters is None
    assert row.blood_report_raw is None
    assert row.blood_parameters_full_report is None
    assert row.blood_parameters_verified_at is None
    db.add.assert_called_once_with(row)
    db.flush.assert_awaited_once()
