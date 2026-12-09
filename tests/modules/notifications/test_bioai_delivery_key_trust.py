"""Bio-AI delivery uses ``report_s3_key`` only when it matches the report URL's slug.

``NotificationsService.dispatch`` builds each member's Bio-AI link (WhatsApp presign)
and email attachment from the IHR. A stale key would deliver a different PDF than
``report_url``; it must fall back to the legacy URL instead.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.notifications.email_report_attachments import MEMBER_ATTACHMENT_SPECS_KEY
from modules.notifications.service import NotificationsService

NEW_URL = "https://bio-ai-reports.supershyft.com/r/new-slug"
NEW_KEY = "bioai/new-slug.pdf"
OLD_KEY = "bioai/old-slug.pdf"
AURAE_URL = "https://reportsauraehealth.s3.ap-south-1.amazonaws.com/auraeaireports/x.pdf"


def _presign(key, **_kw):
    return f"https://bucket.s3.amazonaws.com/{key}?X-Amz-Signature=sig"


async def _dispatch_member(monkeypatch, *, channel: str, report_url: str, report_s3_key):
    presign = MagicMock(side_effect=_presign)
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url", presign
    )

    svc = SimpleNamespace(
        service_key="bio-ai-report",
        is_active=True,
        channel=channel,
        require_participant_detail=False,
        require_otp=False,
        require_session_details=False,
        require_external_link=False,
        require_blood_report_url=False,
        require_bio_ai_report_url=True,
    )
    user = SimpleNamespace(
        user_id=1, first_name="A", last_name="B", phone="9999999999", email="a@example.com"
    )
    instance = SimpleNamespace(
        assessment_instance_id=10, engagement_id=20, metsights_record_id="REC"
    )
    ihr = SimpleNamespace(report_url=report_url, report_s3_key=report_s3_key)

    repo = MagicMock()
    repo.get_service_by_key = AsyncMock(return_value=svc)
    repo.get_users_by_ids = AsyncMock(return_value=[user])
    repo.get_instance_for_user = AsyncMock(return_value=instance)
    repo.get_health_report_for_instance = AsyncMock(return_value=ihr)
    repo.create_notification = AsyncMock(side_effect=lambda db, n: n)

    service = NotificationsService(
        repo, metsights_service=MagicMock(), direct_dispatch=MagicMock()
    )
    captured: dict = {}

    async def fake_finalize(db, *, members, **kwargs):
        captured["members"] = members
        return {"status": "captured"}

    monkeypatch.setattr(service, "_finalize_dispatch", fake_finalize)

    payload = SimpleNamespace(
        service_key="bio-ai-report",
        user_ids=[1],
        assessment_instance_id=10,
        engagement_id=None,
        participant_details=None,
        otp=None,
        session_details=None,
        session_details_by_user_id=None,
        external_link=None,
        consultation=None,
        event_code=None,
        dedup_metadata=None,
        event_template_context=None,
    )
    await service.dispatch(MagicMock(), payload=payload)
    return captured["members"][0], presign


@pytest.mark.asyncio
async def test_whatsapp_matching_key_is_presigned(monkeypatch):
    member, presign = await _dispatch_member(
        monkeypatch, channel="whatsapp", report_url=NEW_URL, report_s3_key=NEW_KEY
    )
    assert member["bio_ai_report_url"] == _presign(NEW_KEY)
    presign.assert_called_once()


@pytest.mark.asyncio
async def test_whatsapp_stale_key_falls_back_to_report_url(monkeypatch):
    member, presign = await _dispatch_member(
        monkeypatch, channel="whatsapp", report_url=NEW_URL, report_s3_key=OLD_KEY
    )
    assert member["bio_ai_report_url"] == NEW_URL
    presign.assert_not_called()


@pytest.mark.asyncio
async def test_whatsapp_non_slug_url_ignores_key(monkeypatch):
    member, presign = await _dispatch_member(
        monkeypatch, channel="whatsapp", report_url=AURAE_URL, report_s3_key=OLD_KEY
    )
    assert member["bio_ai_report_url"] == AURAE_URL
    presign.assert_not_called()


def _bio_attachment_keys(member: dict) -> list[str]:
    return [spec["s3_key"] for spec in member.get(MEMBER_ATTACHMENT_SPECS_KEY) or []]


@pytest.mark.asyncio
async def test_email_matching_key_is_attached(monkeypatch):
    member, _ = await _dispatch_member(
        monkeypatch, channel="email", report_url=NEW_URL, report_s3_key=NEW_KEY
    )
    assert member["bio_ai_report_url"] == NEW_URL
    assert _bio_attachment_keys(member) == [NEW_KEY]


@pytest.mark.asyncio
async def test_email_stale_key_is_not_attached(monkeypatch):
    member, _ = await _dispatch_member(
        monkeypatch, channel="email", report_url=NEW_URL, report_s3_key=OLD_KEY
    )
    assert member["bio_ai_report_url"] == NEW_URL
    assert _bio_attachment_keys(member) == []
    assert "_email_bio_ai_attachment_s3_key" not in member
