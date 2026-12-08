"""Batch 3A: Bio-AI + Blood multi-report send-time presigned URL resolution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.notifications.context_builder import build_member_context
from modules.notifications.models import NotificationService
from modules.notifications.template_variables import interpolate_email_template
from modules.notifications.whatsapp_template_builder import build_whatsapp_send_payload
from modules.reports.blood_booking_reports import list_archived_diagnostic_download_urls
from modules.reports.report_download_url import (
    resolve_report_download_url,
    resolve_report_url_for_notification_channel,
)
from modules.reports.report_s3_storage import ReportS3StorageError


BIO_LEGACY = "https://bio-ai-reports.supershyft.com/r/stable-slug-123"
BIO_KEY = "bioai/stable-slug-123.pdf"
BIO_PRESIGNED = (
    "https://supershyft-reports-prod-ap-south-1.s3.ap-south-1.amazonaws.com/"
    "bioai/stable-slug-123.pdf?X-Amz-Expires=1200&X-Amz-Signature=bio"
)

BLOOD_LEGACY_A = "https://supershyft.com/reports/AaAaAaAaAaAaAaAa.pdf"
BLOOD_KEY_A = "blood/AaAaAaAaAaAaAaAa.pdf"
BLOOD_PRESIGNED_A = (
    "https://supershyft-reports-prod-ap-south-1.s3.ap-south-1.amazonaws.com/"
    "blood/AaAaAaAaAaAaAaAa.pdf?X-Amz-Expires=1200&X-Amz-Signature=a"
)
BLOOD_LEGACY_B = "https://supershyft.com/reports/BbBbBbBbBbBbBbBb.pdf"


def _document_service(*, header_source: str, filename: str = "report.pdf"):
    return NotificationService(
        service_key="report-whatsapp",
        display_name="Report",
        channel="whatsapp",
        template_name="report_ready",
        template_variables={
            "slots": [{"index": 1, "source": "literal", "value": "Hello"}],
            "header": {
                "source": header_source,
                "filename_source": "literal",
                "filename_value": filename,
            },
        },
    )


async def _meta_document_link(*, member: dict, header_source: str) -> str:
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "report_ready",
                    "language": "en",
                    "components": [
                        {"type": "HEADER", "format": "DOCUMENT"},
                        {"type": "BODY", "text": "Hi {{1}}"},
                    ],
                }
            ]
        }
    )
    _, components, _ = await build_whatsapp_send_payload(
        client,
        _document_service(header_source=header_source),
        member=member,
    )
    return components[0]["parameters"][0]["document"]["link"]


def test_whatsapp_bioai_dispatch_prefers_presigned_url(monkeypatch):
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        MagicMock(return_value=BIO_PRESIGNED),
    )
    ihr = SimpleNamespace(report_url=BIO_LEGACY, report_s3_key=BIO_KEY)

    download = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=ihr.report_s3_key,
        legacy_url=ihr.report_url,
    )
    member = {"bio_ai_report_url": download}

    assert member["bio_ai_report_url"] == BIO_PRESIGNED
    assert ihr.report_url == BIO_LEGACY
    assert ihr.report_s3_key == BIO_KEY
    assert member["bio_ai_report_url"] != BIO_KEY
    assert not member["bio_ai_report_url"].startswith("bioai/")
    assert not member["bio_ai_report_url"].startswith("s3://")


def test_email_bioai_dispatch_keeps_legacy_url_even_when_s3_key_exists(monkeypatch):
    mock_presign = MagicMock(return_value=BIO_PRESIGNED)
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        mock_presign,
    )
    ihr = SimpleNamespace(report_url=BIO_LEGACY, report_s3_key=BIO_KEY)

    download = resolve_report_url_for_notification_channel(
        channel="email",
        s3_key=ihr.report_s3_key,
        legacy_url=ihr.report_url,
    )
    member = {"bio_ai_report_url": download}
    context = build_member_context(member)
    body = interpolate_email_template(
        "Download: {{report.bio_ai_report_url}}",
        context,
    )

    assert download == BIO_LEGACY
    assert body == f"Download: {BIO_LEGACY}"
    mock_presign.assert_not_called()
    assert ihr.report_url == BIO_LEGACY
    assert ihr.report_s3_key == BIO_KEY


def test_email_blood_dispatch_keeps_legacy_url_even_when_s3_key_exists(monkeypatch):
    mock_presign = MagicMock(return_value=BLOOD_PRESIGNED_A)
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        mock_presign,
    )
    blood = SimpleNamespace(
        diagnostic_report_url=BLOOD_LEGACY_A,
        diagnostic_report_s3_key=BLOOD_KEY_A,
    )

    download = resolve_report_url_for_notification_channel(
        channel="email",
        s3_key=blood.diagnostic_report_s3_key,
        legacy_url=blood.diagnostic_report_url,
    )
    assert download == BLOOD_LEGACY_A
    mock_presign.assert_not_called()


def test_bioai_whatsapp_falls_back_when_key_missing(monkeypatch):
    mock_presign = MagicMock()
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        mock_presign,
    )
    download = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=None,
        legacy_url=BIO_LEGACY,
    )
    assert download == BIO_LEGACY
    mock_presign.assert_not_called()


def test_bioai_whatsapp_falls_back_when_presign_fails(monkeypatch):
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        MagicMock(side_effect=ReportS3StorageError("signing failed")),
    )
    ihr = SimpleNamespace(report_url=BIO_LEGACY, report_s3_key=BIO_KEY)
    download = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=ihr.report_s3_key,
        legacy_url=ihr.report_url,
    )
    assert download == BIO_LEGACY
    assert ihr.report_s3_key == BIO_KEY


@pytest.mark.asyncio
async def test_bioai_meta_document_uses_presigned_not_raw_key():
    link = await _meta_document_link(
        member={"bio_ai_report_url": BIO_PRESIGNED},
        header_source="report.bio_ai_report_url",
    )
    assert link == BIO_PRESIGNED
    assert not link.startswith("bioai/")
    assert not link.startswith("s3://")
    assert "amazonaws.com" in link or "X-Amz-" in link


@pytest.mark.asyncio
async def test_list_archived_diagnostic_download_urls_resolves_each_independently(
    monkeypatch,
):
    monkeypatch.setattr(
        "modules.reports.blood_booking_reports.is_persistable_blood_report_url",
        lambda url: bool(url and str(url).startswith("https://supershyft.com/reports/")),
    )

    roots = [
        SimpleNamespace(
            diagnostic_report_url=BLOOD_LEGACY_A,
            diagnostic_report_s3_key=BLOOD_KEY_A,
        ),
        SimpleNamespace(
            diagnostic_report_url=BLOOD_LEGACY_B,
            diagnostic_report_s3_key=None,
        ),
    ]

    class FakeRepo:
        async def list_active_report_groups(self, db, *, engagement_participant_id):
            return [SimpleNamespace(id=1), SimpleNamespace(id=2)]

        async def get_report_root(self, db, *, collection_row):
            return roots.pop(0)

    def fake_presign(key, *, filename=None, expires_in=None):
        assert key == BLOOD_KEY_A
        return BLOOD_PRESIGNED_A

    monkeypatch.setattr(
        "modules.reports.blood_booking_reports.BloodBookingsRepository",
        FakeRepo,
    )
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        fake_presign,
    )

    urls = await list_archived_diagnostic_download_urls(
        db=AsyncMock(),
        engagement_participant_id=99,
    )

    assert urls == [BLOOD_PRESIGNED_A, BLOOD_LEGACY_B]
    assert all(u.startswith("https://") for u in urls)
    assert all(not u.startswith("blood/") for u in urls)
    assert all(not u.startswith("s3://") for u in urls)


@pytest.mark.asyncio
async def test_list_archived_diagnostic_download_urls_presign_failure_uses_legacy(
    monkeypatch,
):
    monkeypatch.setattr(
        "modules.reports.blood_booking_reports.is_persistable_blood_report_url",
        lambda url: bool(url and str(url).startswith("https://supershyft.com/reports/")),
    )

    root = SimpleNamespace(
        diagnostic_report_url=BLOOD_LEGACY_A,
        diagnostic_report_s3_key=BLOOD_KEY_A,
    )

    class FakeRepo:
        async def list_active_report_groups(self, db, *, engagement_participant_id):
            return [SimpleNamespace(id=1)]

        async def get_report_root(self, db, *, collection_row):
            return root

    monkeypatch.setattr(
        "modules.reports.blood_booking_reports.BloodBookingsRepository",
        FakeRepo,
    )
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        MagicMock(side_effect=ReportS3StorageError("no credentials")),
    )

    urls = await list_archived_diagnostic_download_urls(
        db=AsyncMock(),
        engagement_participant_id=99,
    )

    assert urls == [BLOOD_LEGACY_A]
    assert root.diagnostic_report_url == BLOOD_LEGACY_A
    assert root.diagnostic_report_s3_key == BLOOD_KEY_A


def test_presigned_urls_are_not_written_back_to_db_fields(monkeypatch):
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        MagicMock(return_value=BIO_PRESIGNED),
    )
    ihr = SimpleNamespace(report_url=BIO_LEGACY, report_s3_key=BIO_KEY)
    blood = SimpleNamespace(
        diagnostic_report_url=BLOOD_LEGACY_A,
        diagnostic_report_s3_key=BLOOD_KEY_A,
    )

    bio_download = resolve_report_download_url(
        s3_key=ihr.report_s3_key,
        legacy_url=ihr.report_url,
    )
    blood_download = resolve_report_download_url(
        s3_key=blood.diagnostic_report_s3_key,
        legacy_url=blood.diagnostic_report_url,
    )

    assert bio_download == BIO_PRESIGNED
    assert blood_download.startswith("https://")
    assert ihr.report_url == BIO_LEGACY
    assert ihr.report_s3_key == BIO_KEY
    assert blood.diagnostic_report_url == BLOOD_LEGACY_A
    assert blood.diagnostic_report_s3_key == BLOOD_KEY_A
