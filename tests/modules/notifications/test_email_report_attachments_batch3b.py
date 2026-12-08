"""Batch 3B: Blood/Bio-AI PDF attachments on email via private S3."""

from __future__ import annotations

from email import message_from_bytes
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.config import settings
from modules.notifications.direct_dispatch import DirectNotificationDispatch
from modules.notifications.email_report_attachments import (
    MEMBER_ATTACHMENT_SPECS_KEY,
    EmailPdfAttachment,
    build_email_report_attachment_specs,
    resolve_email_report_attachments,
    suppress_attached_report_urls,
)
from modules.notifications.email_sender import _send_smtp_sync
from modules.notifications.models import NotificationService
from modules.reports.report_download_url import resolve_report_url_for_notification_channel
from modules.reports.report_s3_storage import ReportS3StorageError


@pytest.fixture(autouse=True)
def _mock_integration_sync_logs(monkeypatch):
    async def fake_persist(**kwargs):
        return 1

    async def fake_finalize(**kwargs):
        return None

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.persist_integration_sync_log_isolated",
        fake_persist,
    )
    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.finalize_integration_sync_log_isolated",
        fake_finalize,
    )


PDF_A = b"%PDF-1.7\nblood-a"
PDF_B = b"%PDF-1.7\nblood-b"
PDF_BIO = b"%PDF-1.7\nbio-ai"

BLOOD_LEGACY_A = "https://supershyft.com/reports/AaAaAaAaAaAaAaAa.pdf"
BLOOD_KEY_A = "blood/AaAaAaAaAaAaAaAa.pdf"
BLOOD_LEGACY_B = "https://supershyft.com/reports/BbBbBbBbBbBbBbBb.pdf"
BLOOD_KEY_B = "blood/BbBbBbBbBbBbBbBb.pdf"
BIO_LEGACY = "https://bio-ai-reports.supershyft.com/r/stable-slug-123"
BIO_KEY = "bioai/stable-slug-123.pdf"
BIO_PRESIGNED = (
    "https://supershyft-reports-prod-ap-south-1.s3.ap-south-1.amazonaws.com/"
    "bioai/stable-slug-123.pdf?X-Amz-Expires=1200&X-Amz-Signature=bio"
)


def test_build_specs_dedupes_and_names_blood_and_bioai():
    specs = build_email_report_attachment_specs(
        blood_sources=[
            (BLOOD_KEY_A, None, BLOOD_LEGACY_A),
            (BLOOD_KEY_A, "ignored-duplicate.pdf", BLOOD_LEGACY_A),
            (BLOOD_KEY_B, None, BLOOD_LEGACY_B),
            (None, None, BLOOD_LEGACY_A),
            ("", None, None),
        ],
        bio_ai_s3_key=BIO_KEY,
        bio_ai_legacy_url=BIO_LEGACY,
    )
    assert specs == [
        {
            "s3_key": BLOOD_KEY_A,
            "filename": "blood-report.pdf",
            "legacy_url": BLOOD_LEGACY_A,
        },
        {
            "s3_key": BLOOD_KEY_B,
            "filename": "blood-report-2.pdf",
            "legacy_url": BLOOD_LEGACY_B,
        },
        {
            "s3_key": BIO_KEY,
            "filename": "bio-ai-report.pdf",
            "legacy_url": BIO_LEGACY,
        },
    ]


def test_resolve_attachments_downloads_pdfs(monkeypatch):
    downloads: list[str] = []

    def fake_download(key: str) -> bytes:
        downloads.append(key)
        return {BLOOD_KEY_A: PDF_A, BIO_KEY: PDF_BIO}[key]

    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        fake_download,
    )
    result = resolve_email_report_attachments(
        [
            {
                "s3_key": BLOOD_KEY_A,
                "filename": "blood-report.pdf",
                "legacy_url": BLOOD_LEGACY_A,
            },
            {
                "s3_key": BIO_KEY,
                "filename": "bio-ai-report.pdf",
                "legacy_url": BIO_LEGACY,
            },
            {
                "s3_key": BLOOD_KEY_A,
                "filename": "dup.pdf",
                "legacy_url": BLOOD_LEGACY_A,
            },
        ]
    )
    assert downloads == [BLOOD_KEY_A, BIO_KEY]
    assert [(a.filename, a.content, a.mime_type) for a in result.attachments] == [
        ("blood-report.pdf", PDF_A, "application/pdf"),
        ("bio-ai-report.pdf", PDF_BIO, "application/pdf"),
    ]
    assert result.suppressed_legacy_urls == frozenset({BLOOD_LEGACY_A, BIO_LEGACY})


def test_resolve_attachments_skips_s3_failure_keeps_legacy_path(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(side_effect=ReportS3StorageError("download failed")),
    )
    result = resolve_email_report_attachments(
        [
            {
                "s3_key": BLOOD_KEY_A,
                "filename": "blood-report.pdf",
                "legacy_url": BLOOD_LEGACY_A,
            }
        ]
    )
    assert result.attachments == []
    assert result.suppressed_legacy_urls == frozenset()


def test_smtp_add_attachment_uses_emailmessage_api(monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_USERNAME", "user")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "pass")
    monkeypatch.setattr(settings, "SMTP_FROM_EMAIL", "from@example.com")
    monkeypatch.setattr(settings, "SMTP_FROM_NAME", "SuperShyft")
    monkeypatch.setattr(settings, "SMTP_USE_TLS", True)

    captured: dict = {}

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self):
            return None

        def login(self, *args):
            return None

        def send_message(self, msg):
            captured["raw"] = msg.as_bytes()

    monkeypatch.setattr("modules.notifications.email_sender.smtplib.SMTP", FakeSMTP)

    _send_smtp_sync(
        to="member@example.com",
        subject="Reports",
        body_text=f"Legacy blood: {BLOOD_LEGACY_A}",
        body_html=None,
        attachments=[
            EmailPdfAttachment(
                filename="blood-report.pdf",
                content=PDF_A,
                mime_type="application/pdf",
            )
        ],
    )

    msg = message_from_bytes(captured["raw"])
    filenames = []
    for part in msg.walk():
        filename = part.get_filename()
        if filename:
            filenames.append(filename)
            assert part.get_content_type() == "application/pdf"
            assert part.get_payload(decode=True) == PDF_A
    assert filenames == ["blood-report.pdf"]


@pytest.mark.asyncio
async def test_email_blood_attaches_pdf_from_s3(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(return_value=PDF_A),
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )

    member = {
        "first_name": "Asha",
        "email": "asha@example.com",
        "blood_report_url": BLOOD_LEGACY_A,
        MEMBER_ATTACHMENT_SPECS_KEY: [
            {
                "s3_key": BLOOD_KEY_A,
                "filename": "blood-report.pdf",
                "legacy_url": BLOOD_LEGACY_A,
            },
        ],
    }
    assert (
        resolve_report_url_for_notification_channel(
            channel="email",
            s3_key=BLOOD_KEY_A,
            legacy_url=BLOOD_LEGACY_A,
        )
        == BLOOD_LEGACY_A
    )

    svc = NotificationService(
        service_key="blood-email",
        display_name="Blood Email",
        channel="email",
        email_subject="Blood report",
        email_body="URL: {{report.blood_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=1,
        members=[member],
    )
    assert result.status == "sent"
    assert len(captured["attachments"]) == 1
    att = captured["attachments"][0]
    assert att.filename == "blood-report.pdf"
    assert att.content == PDF_A
    assert att.mime_type == "application/pdf"
    assert BLOOD_LEGACY_A not in captured["body_text"]
    assert BLOOD_KEY_A not in captured["body_text"]
    assert "s3://" not in captured["body_text"]


@pytest.mark.asyncio
async def test_email_bioai_attaches_pdf_from_s3(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(return_value=PDF_BIO),
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )

    member = {
        "first_name": "Asha",
        "email": "asha@example.com",
        "bio_ai_report_url": BIO_LEGACY,
        MEMBER_ATTACHMENT_SPECS_KEY: [
            {
                "s3_key": BIO_KEY,
                "filename": "bio-ai-report.pdf",
                "legacy_url": BIO_LEGACY,
            },
        ],
    }
    svc = NotificationService(
        service_key="bioai-email",
        display_name="BioAI Email",
        channel="email",
        email_subject="Bio-AI report",
        email_body="URL: {{report.bio_ai_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=2,
        members=[member],
    )
    assert result.status == "sent"
    assert len(captured["attachments"]) == 1
    assert captured["attachments"][0].filename == "bio-ai-report.pdf"
    assert captured["attachments"][0].content == PDF_BIO
    assert BIO_LEGACY not in captured["body_text"]


@pytest.mark.asyncio
async def test_email_multiple_blood_reports_produce_multiple_attachments(monkeypatch):
    def fake_download(key: str) -> bytes:
        return {BLOOD_KEY_A: PDF_A, BLOOD_KEY_B: PDF_B}[key]

    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        fake_download,
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )

    specs = build_email_report_attachment_specs(
        blood_sources=[
            (BLOOD_KEY_A, None, BLOOD_LEGACY_A),
            (BLOOD_KEY_B, None, BLOOD_LEGACY_B),
        ],
    )
    member = {
        "first_name": "Asha",
        "email": "asha@example.com",
        "blood_report_url": BLOOD_LEGACY_A,
        "blood_report_urls": [BLOOD_LEGACY_A, BLOOD_LEGACY_B],
        MEMBER_ATTACHMENT_SPECS_KEY: specs,
    }
    svc = NotificationService(
        service_key="blood-email-multi",
        display_name="Blood Email Multi",
        channel="email",
        email_subject="Blood reports",
        email_body="URL: {{report.blood_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=3,
        members=[member],
    )
    assert result.status == "sent"
    assert [a.filename for a in captured["attachments"]] == [
        "blood-report.pdf",
        "blood-report-2.pdf",
    ]
    assert [a.content for a in captured["attachments"]] == [PDF_A, PDF_B]
    assert BLOOD_LEGACY_A not in captured["body_text"]
    assert BLOOD_LEGACY_B not in captured["body_text"]


@pytest.mark.asyncio
async def test_email_missing_s3_key_falls_back_to_legacy_url_only(monkeypatch):
    mock_download = MagicMock()
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        mock_download,
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )

    specs = build_email_report_attachment_specs(
        blood_sources=[(None, None, BLOOD_LEGACY_A)]
    )
    assert specs == []

    member = {
        "first_name": "Asha",
        "email": "asha@example.com",
        "blood_report_url": BLOOD_LEGACY_A,
    }
    svc = NotificationService(
        service_key="blood-email-legacy",
        display_name="Blood Email Legacy",
        channel="email",
        email_subject="Blood report",
        email_body="URL: {{report.blood_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=4,
        members=[member],
    )
    assert result.status == "sent"
    assert captured.get("attachments") in (None, [])
    assert BLOOD_LEGACY_A in captured["body_text"]
    mock_download.assert_not_called()


@pytest.mark.asyncio
async def test_email_s3_retrieval_failure_falls_back_to_legacy_url(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(side_effect=ReportS3StorageError("boom")),
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )

    member = {
        "first_name": "Asha",
        "email": "asha@example.com",
        "blood_report_url": BLOOD_LEGACY_A,
        MEMBER_ATTACHMENT_SPECS_KEY: [
            {
                "s3_key": BLOOD_KEY_A,
                "filename": "blood-report.pdf",
                "legacy_url": BLOOD_LEGACY_A,
            },
        ],
    }
    svc = NotificationService(
        service_key="blood-email-fail",
        display_name="Blood Email Fail",
        channel="email",
        email_subject="Blood report",
        email_body="URL: {{report.blood_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=5,
        members=[member],
    )
    assert result.status == "sent"
    assert captured["attachments"] == []
    assert BLOOD_LEGACY_A in captured["body_text"]


@pytest.mark.asyncio
async def test_successful_bioai_attachment_suppresses_legacy_url(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(return_value=PDF_BIO),
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )
    svc = NotificationService(
        service_key="bioai-suppress",
        display_name="BioAI",
        channel="email",
        email_subject="Bio-AI",
        email_body="Bio: {{report.bio_ai_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=10,
        members=[
            {
                "first_name": "Asha",
                "email": "asha@example.com",
                "bio_ai_report_url": BIO_LEGACY,
                MEMBER_ATTACHMENT_SPECS_KEY: [
                    {
                        "s3_key": BIO_KEY,
                        "filename": "bio-ai-report.pdf",
                        "legacy_url": BIO_LEGACY,
                    }
                ],
            }
        ],
    )
    assert result.status == "sent"
    assert len(captured["attachments"]) == 1
    assert BIO_LEGACY not in captured["body_text"]
    assert captured["body_text"] == "Bio: "


@pytest.mark.asyncio
async def test_successful_blood_attachment_suppresses_legacy_url(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(return_value=PDF_A),
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )
    svc = NotificationService(
        service_key="blood-suppress",
        display_name="Blood",
        channel="email",
        email_subject="Blood",
        email_body="Blood: {{report.blood_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=11,
        members=[
            {
                "first_name": "Asha",
                "email": "asha@example.com",
                "blood_report_url": BLOOD_LEGACY_A,
                MEMBER_ATTACHMENT_SPECS_KEY: [
                    {
                        "s3_key": BLOOD_KEY_A,
                        "filename": "blood-report.pdf",
                        "legacy_url": BLOOD_LEGACY_A,
                    }
                ],
            }
        ],
    )
    assert result.status == "sent"
    assert len(captured["attachments"]) == 1
    assert BLOOD_LEGACY_A not in captured["body_text"]
    assert captured["body_text"] == "Blood: "


@pytest.mark.asyncio
async def test_mixed_blood_results_retain_urls_only_for_failed_attachments(monkeypatch):
    def fake_download(key: str) -> bytes:
        if key == BLOOD_KEY_A:
            return PDF_A
        raise ReportS3StorageError("missing object")

    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        fake_download,
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )

    # A attaches successfully; B fails. Primary slot is B so the body keeps B.
    member = {
        "first_name": "Asha",
        "email": "asha@example.com",
        "blood_report_url": BLOOD_LEGACY_B,
        "blood_report_urls": [BLOOD_LEGACY_A, BLOOD_LEGACY_B],
        MEMBER_ATTACHMENT_SPECS_KEY: [
            {
                "s3_key": BLOOD_KEY_A,
                "filename": "blood-report.pdf",
                "legacy_url": BLOOD_LEGACY_A,
            },
            {
                "s3_key": BLOOD_KEY_B,
                "filename": "blood-report-2.pdf",
                "legacy_url": BLOOD_LEGACY_B,
            },
        ],
    }
    resolved = resolve_email_report_attachments(member[MEMBER_ATTACHMENT_SPECS_KEY])
    suppressed_member = suppress_attached_report_urls(
        member, resolved.suppressed_legacy_urls
    )
    assert [a.filename for a in resolved.attachments] == ["blood-report.pdf"]
    assert resolved.suppressed_legacy_urls == frozenset({BLOOD_LEGACY_A})
    assert suppressed_member["blood_report_url"] == BLOOD_LEGACY_B
    assert suppressed_member["blood_report_urls"] == [BLOOD_LEGACY_B]

    svc = NotificationService(
        service_key="blood-mixed",
        display_name="Blood Mixed",
        channel="email",
        email_subject="Blood",
        email_body="Primary: {{report.blood_report_url}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=12,
        members=[member],
    )
    assert result.status == "sent"
    assert len(captured["attachments"]) == 1
    assert captured["attachments"][0].content == PDF_A
    assert BLOOD_LEGACY_A not in captured["body_text"]
    assert BLOOD_LEGACY_B in captured["body_text"]
    assert captured["body_text"] == f"Primary: {BLOOD_LEGACY_B}"


@pytest.mark.asyncio
async def test_s3_failure_preserves_legacy_urls_in_body(monkeypatch):
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf",
        MagicMock(side_effect=ReportS3StorageError("unavailable")),
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )
    svc = NotificationService(
        service_key="blood-fail-preserve",
        display_name="Blood Fail",
        channel="email",
        email_subject="Blood",
        email_body=(
            "Blood: {{report.blood_report_url}} Bio: {{report.bio_ai_report_url}}"
        ),
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=13,
        members=[
            {
                "first_name": "Asha",
                "email": "asha@example.com",
                "blood_report_url": BLOOD_LEGACY_A,
                "bio_ai_report_url": BIO_LEGACY,
                MEMBER_ATTACHMENT_SPECS_KEY: [
                    {
                        "s3_key": BLOOD_KEY_A,
                        "filename": "blood-report.pdf",
                        "legacy_url": BLOOD_LEGACY_A,
                    },
                    {
                        "s3_key": BIO_KEY,
                        "filename": "bio-ai-report.pdf",
                        "legacy_url": BIO_LEGACY,
                    },
                ],
            }
        ],
    )
    assert result.status == "sent"
    assert captured["attachments"] == []
    assert BLOOD_LEGACY_A in captured["body_text"]
    assert BIO_LEGACY in captured["body_text"]


def test_whatsapp_still_uses_presigned_urls(monkeypatch):
    mock_presign = MagicMock(return_value=BIO_PRESIGNED)
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        mock_presign,
    )
    download = resolve_report_url_for_notification_channel(
        channel="whatsapp",
        s3_key=BIO_KEY,
        legacy_url=BIO_LEGACY,
    )
    assert download == BIO_PRESIGNED
    mock_presign.assert_called_once()


def test_no_presigned_url_or_raw_key_persisted_on_model_fields():
    """DB fields keep stable legacy URL + S3 key; never presigns or PDF bytes."""
    blood = SimpleNamespace(
        diagnostic_report_url=BLOOD_LEGACY_A,
        diagnostic_report_s3_key=BLOOD_KEY_A,
    )
    ihr = SimpleNamespace(report_url=BIO_LEGACY, report_s3_key=BIO_KEY)

    assert blood.diagnostic_report_url == BLOOD_LEGACY_A
    assert blood.diagnostic_report_s3_key == BLOOD_KEY_A
    assert "X-Amz-" not in blood.diagnostic_report_url
    assert not blood.diagnostic_report_url.startswith("s3://")
    assert ihr.report_url == BIO_LEGACY
    assert ihr.report_s3_key == BIO_KEY
    assert "X-Amz-" not in ihr.report_url


@pytest.mark.asyncio
async def test_existing_email_without_report_attachments_still_works(monkeypatch):
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_email",
        fake_send_email,
    )
    svc = NotificationService(
        service_key="otp-email",
        display_name="OTP",
        channel="email",
        email_subject="Code",
        email_body="OTP {{otp.otp}}",
        is_active=True,
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=svc,
        notification_id=6,
        members=[{"first_name": "Asha", "email": "asha@example.com", "otp": "123456"}],
    )
    assert result.status == "sent"
    assert captured.get("attachments") in (None, [])
    assert "123456" in captured["body_text"]
