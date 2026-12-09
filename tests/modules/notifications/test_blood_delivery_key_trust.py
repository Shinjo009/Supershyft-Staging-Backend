"""Blood delivery uses ``diagnostic_report_s3_key`` only when it matches the stored URL.

Archival writes ``<BLOOD_REPORTS_BASE_URL>/<name>.pdf`` and uploads ``blood/<name>.pdf``.
A stale key paired with a newer URL would make WhatsApp presign, or email attach,
a different PDF. Delivery must fall back to the stored URL instead. Stored URLs and
keys are never rewritten by delivery.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.notifications.email_report_attachments import MEMBER_ATTACHMENT_SPECS_KEY
from modules.notifications.service import NotificationsService
from modules.reports.blood_booking_reports import (
    list_archived_diagnostic_download_urls,
    list_archived_diagnostic_report_sources,
)

BASE = "https://supershyft.com/reports"
URL_A = f"{BASE}/AaAaAaAaAaAaAaAa.pdf"
KEY_A = "blood/AaAaAaAaAaAaAaAa.pdf"
URL_B = f"{BASE}/BbBbBbBbBbBbBbBb.pdf"
KEY_B = "blood/BbBbBbBbBbBbBbBb.pdf"


def _presign(key, **_kw):
    return f"https://bucket.s3.amazonaws.com/{key}?X-Amz-Signature=sig"


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(
        "modules.reports.blood_report_archival.settings.BLOOD_REPORTS_BASE_URL", BASE
    )
    monkeypatch.setattr("modules.reports.blood_report_archival.settings.DEBUG", False)


@pytest.fixture
def presign(monkeypatch):
    mock = MagicMock(side_effect=_presign)
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url", mock
    )
    return mock


# ── blood_booking_reports: archived report sources ───────────────────────────


def _install_roots(monkeypatch, roots):
    pending = list(roots)

    class FakeRepo:
        async def list_active_report_groups(self, db, *, engagement_participant_id):
            return [SimpleNamespace(id=i) for i in range(len(pending))]

        async def get_report_root(self, db, *, collection_row):
            return pending.pop(0)

    monkeypatch.setattr("modules.reports.blood_booking_reports.BloodBookingsRepository", FakeRepo)


def _root(url, key):
    return SimpleNamespace(diagnostic_report_url=url, diagnostic_report_s3_key=key)


@pytest.mark.asyncio
async def test_sources_keep_matching_key_and_drop_mismatched_or_missing(monkeypatch):
    c_url = f"{BASE}/CcCcCcCcCcCcCcCc.pdf"
    _install_roots(
        monkeypatch,
        [_root(URL_A, KEY_A), _root(URL_B, KEY_A), _root(c_url, None)],
    )
    sources = await list_archived_diagnostic_report_sources(
        AsyncMock(), engagement_participant_id=1
    )
    assert [(s.legacy_url, s.s3_key) for s in sources] == [
        (URL_A, KEY_A),  # matching: S3 delivery continues
        (URL_B, None),  # stale key from report A: dropped
        (c_url, None),  # missing key
    ]


@pytest.mark.asyncio
async def test_whatsapp_download_urls_presign_only_matching_keys(monkeypatch, presign):
    root_a, root_b = _root(URL_A, KEY_A), _root(URL_B, KEY_A)
    _install_roots(monkeypatch, [root_a, root_b])
    urls = await list_archived_diagnostic_download_urls(
        AsyncMock(), engagement_participant_id=1
    )
    assert urls == [_presign(KEY_A), URL_B]
    presign.assert_called_once()
    # Delivery never rewrites stored values.
    assert (root_b.diagnostic_report_url, root_b.diagnostic_report_s3_key) == (URL_B, KEY_A)


# ── NotificationsService.dispatch: member blood link + email attachments ─────


async def _dispatch_member(
    monkeypatch,
    *,
    channel: str,
    root,
    participant=None,
    archived_sources=None,
):
    svc = SimpleNamespace(
        service_key="blood-report",
        is_active=True,
        channel=channel,
        require_participant_detail=False,
        require_otp=False,
        require_session_details=False,
        require_external_link=False,
        require_blood_report_url=True,
        require_bio_ai_report_url=False,
    )
    user = SimpleNamespace(
        user_id=1, first_name="A", last_name="B", phone="9999999999", email="a@example.com"
    )
    instance = SimpleNamespace(
        assessment_instance_id=10, engagement_id=20, metsights_record_id="REC"
    )
    repo = MagicMock()
    repo.get_service_by_key = AsyncMock(return_value=svc)
    repo.get_users_by_ids = AsyncMock(return_value=[user])
    repo.get_instance_for_user = AsyncMock(return_value=instance)
    repo.get_health_report_for_instance = AsyncMock(return_value=None)
    repo.create_notification = AsyncMock(side_effect=lambda db, n: n)

    monkeypatch.setattr(
        "modules.notifications.service.get_current_report_root", AsyncMock(return_value=root)
    )
    monkeypatch.setattr(
        "modules.notifications.service.get_participant_for_user_engagement",
        AsyncMock(return_value=participant),
    )
    monkeypatch.setattr(
        "modules.notifications.service.list_archived_diagnostic_report_sources",
        AsyncMock(return_value=archived_sources or []),
    )
    monkeypatch.setattr(
        "modules.notifications.service.list_archived_diagnostic_download_urls",
        AsyncMock(return_value=[]),
    )

    service = NotificationsService(
        repo, metsights_service=MagicMock(), direct_dispatch=MagicMock()
    )
    captured: dict = {}

    async def fake_finalize(db, *, members, **kwargs):
        captured["members"] = members
        return {"status": "captured"}

    monkeypatch.setattr(service, "_finalize_dispatch", fake_finalize)
    payload = SimpleNamespace(
        service_key="blood-report",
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
    return captured["members"][0]


def _attachment_keys(member: dict) -> list[str]:
    return [spec["s3_key"] for spec in member.get(MEMBER_ATTACHMENT_SPECS_KEY) or []]


@pytest.mark.asyncio
async def test_whatsapp_matching_key_presigns_blood_link(monkeypatch, presign):
    member = await _dispatch_member(monkeypatch, channel="whatsapp", root=_root(URL_A, KEY_A))
    assert member["blood_report_url"] == _presign(KEY_A)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [KEY_B, None, "  ", "blood/../AaAaAaAaAaAaAaAa.pdf"])
async def test_whatsapp_mismatched_or_missing_key_uses_stored_url(monkeypatch, presign, key):
    root = _root(URL_A, key)
    member = await _dispatch_member(monkeypatch, channel="whatsapp", root=root)
    assert member["blood_report_url"] == URL_A
    presign.assert_not_called()
    assert (root.diagnostic_report_url, root.diagnostic_report_s3_key) == (URL_A, key)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "participant",
    [None, SimpleNamespace(engagement_participant_id=5)],
    ids=["no-participant-fallback", "no-archived-sources-fallback"],
)
async def test_email_fallbacks_attach_only_matching_key(monkeypatch, presign, participant):
    member = await _dispatch_member(
        monkeypatch, channel="email", root=_root(URL_A, KEY_A), participant=participant
    )
    assert member["blood_report_url"] == URL_A  # email body keeps the stored URL
    assert _attachment_keys(member) == [KEY_A]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "participant",
    [None, SimpleNamespace(engagement_participant_id=5)],
    ids=["no-participant-fallback", "no-archived-sources-fallback"],
)
@pytest.mark.parametrize("key", [KEY_B, None])
async def test_email_fallbacks_skip_mismatched_or_missing_key(
    monkeypatch, presign, participant, key
):
    member = await _dispatch_member(
        monkeypatch, channel="email", root=_root(URL_A, key), participant=participant
    )
    assert member["blood_report_url"] == URL_A
    assert _attachment_keys(member) == []
    assert "_email_blood_attachment_sources" not in member
