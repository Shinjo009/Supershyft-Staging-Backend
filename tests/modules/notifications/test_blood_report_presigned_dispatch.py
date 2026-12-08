"""Blood report WhatsApp/Meta delivery uses send-time downloadable URLs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.notifications.models import NotificationService
from modules.notifications.whatsapp_template_builder import build_whatsapp_send_payload
from modules.reports.report_download_url import (
    resolve_report_download_url,
    resolve_report_url_for_notification_channel,
)
from modules.reports.report_s3_storage import ReportS3StorageError


LEGACY_URL = "https://supershyft.com/reports/AbCdEfGhIjKlMnOp.pdf"
PRESIGNED_URL = (
    "https://supershyft-reports-prod-ap-south-1.s3.ap-south-1.amazonaws.com/"
    "blood/AbCdEfGhIjKlMnOp.pdf?X-Amz-Expires=1200&X-Amz-Signature=abc"
)
S3_KEY = "blood/AbCdEfGhIjKlMnOp.pdf"


def _blood_document_service(*, header_source: str = "report.blood_report_url"):
    return NotificationService(
        service_key="blood-report-whatsapp",
        display_name="Blood Report",
        channel="whatsapp",
        template_name="blood_report_ready",
        template_variables={
            "slots": [{"index": 1, "source": "literal", "value": "Hello"}],
            "header": {
                "source": header_source,
                "filename_source": "literal",
                "filename_value": "blood-report.pdf",
            },
        },
    )


async def _build_document_payload(*, blood_report_url: str):
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "blood_report_ready",
                    "language": "en",
                    "components": [
                        {"type": "HEADER", "format": "DOCUMENT"},
                        {"type": "BODY", "text": "Hi {{1}}"},
                    ],
                }
            ]
        }
    )
    member = {
        "first_name": "Pat",
        "blood_report_url": blood_report_url,
    }
    _, components, _ = await build_whatsapp_send_payload(
        client,
        _blood_document_service(),
        member=member,
    )
    return components


@pytest.mark.asyncio
async def test_meta_document_payload_uses_presigned_blood_report_url():
    components = await _build_document_payload(blood_report_url=PRESIGNED_URL)

    doc = components[0]["parameters"][0]["document"]
    assert doc["link"] == PRESIGNED_URL
    assert doc["filename"] == "blood-report.pdf"
    assert not doc["link"].startswith("blood/")
    assert "X-Amz-" in doc["link"] or "amazonaws.com" in doc["link"]


@pytest.mark.asyncio
async def test_meta_document_payload_uses_legacy_blood_report_url():
    components = await _build_document_payload(blood_report_url=LEGACY_URL)

    doc = components[0]["parameters"][0]["document"]
    assert doc["link"] == LEGACY_URL


def test_dispatch_member_url_resolution_prefers_presigned(monkeypatch):
    """WhatsApp/Meta Blood dispatch prefers a send-time presigned URL."""
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        MagicMock(return_value=PRESIGNED_URL),
    )
    blood_root = SimpleNamespace(
        diagnostic_report_url=LEGACY_URL,
        diagnostic_report_s3_key=S3_KEY,
    )

    download_url = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=getattr(blood_root, "diagnostic_report_s3_key", None),
        legacy_url=str(blood_root.diagnostic_report_url).strip(),
    )
    member = {"blood_report_url": download_url}

    assert member["blood_report_url"] == PRESIGNED_URL
    # DB fields remain stable keys/legacy URLs — never the temporary URL.
    assert blood_root.diagnostic_report_url == LEGACY_URL
    assert blood_root.diagnostic_report_s3_key == S3_KEY


def test_email_dispatch_member_url_keeps_legacy(monkeypatch):
    """Email Blood dispatch keeps the stable legacy URL even when an S3 key exists."""
    mock_presign = MagicMock(return_value=PRESIGNED_URL)
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        mock_presign,
    )
    blood_root = SimpleNamespace(
        diagnostic_report_url=LEGACY_URL,
        diagnostic_report_s3_key=S3_KEY,
    )

    download_url = resolve_report_url_for_notification_channel(
        channel="email",
        s3_key=blood_root.diagnostic_report_s3_key,
        legacy_url=blood_root.diagnostic_report_url,
    )

    assert download_url == LEGACY_URL
    mock_presign.assert_not_called()


def test_dispatch_member_url_resolution_falls_back_on_presign_failure(monkeypatch):
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        MagicMock(side_effect=ReportS3StorageError("unavailable")),
    )
    blood_root = SimpleNamespace(
        diagnostic_report_url=LEGACY_URL,
        diagnostic_report_s3_key=S3_KEY,
    )

    download_url = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=blood_root.diagnostic_report_s3_key,
        legacy_url=blood_root.diagnostic_report_url,
    )

    assert download_url == LEGACY_URL


@pytest.mark.asyncio
async def test_presign_uses_default_1200_second_expiry(monkeypatch):
    captured: dict = {}

    def _fake_presign(key, *, filename=None, expires_in=None):
        captured["key"] = key
        captured["expires_in"] = expires_in
        return PRESIGNED_URL

    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        _fake_presign,
    )

    result = resolve_report_download_url(s3_key=S3_KEY, legacy_url=LEGACY_URL)

    assert result == PRESIGNED_URL
    assert captured["key"] == S3_KEY
    # None means generate_presigned_report_url applies settings default (1200).
    assert captured["expires_in"] is None


@pytest.mark.asyncio
async def test_generate_presigned_report_url_default_expiry_is_1200(monkeypatch):
    from core.config import settings
    from modules.reports import report_s3_storage as storage

    client = MagicMock()
    client.generate_presigned_url.return_value = PRESIGNED_URL
    monkeypatch.setattr(storage, "_get_s3_client", lambda: client)
    monkeypatch.setattr(settings, "REPORTS_S3_BUCKET", "test-private-reports")
    monkeypatch.setattr(settings, "REPORTS_S3_URL_EXPIRY_SECONDS", 1200)

    storage.generate_presigned_report_url(S3_KEY)

    assert client.generate_presigned_url.call_args.kwargs["ExpiresIn"] == 1200
