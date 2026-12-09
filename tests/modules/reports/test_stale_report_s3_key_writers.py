"""M4: non-S3 report URL writers must not leave a stale Bio-AI ``report_s3_key``."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from modules.reports.report_download_url import resolve_report_url_for_notification_channel
from modules.reports.report_timestamps import replace_ihr_report_url_without_s3

BIO_URL = "https://bio-ai-reports.supershyft.com/r/existing-slug"
BIO_KEY = "bioai/existing-slug.pdf"
AURAE_URL = "https://reportsauraehealth.s3.ap-south-1.amazonaws.com/auraeaireports/new.pdf"
FITPRINT_URL = "https://example.com/fitprint.pdf"


# ── helper semantics ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("new_url", [AURAE_URL, FITPRINT_URL, None, ""])
def test_changed_url_clears_key(new_url):
    row = SimpleNamespace(report_url=BIO_URL, report_s3_key=BIO_KEY)
    replace_ihr_report_url_without_s3(row, new_url)
    assert row.report_url == new_url  # value assigned exactly as before
    assert row.report_s3_key is None


@pytest.mark.parametrize("same", [BIO_URL, f"  {BIO_URL}  "])
def test_same_url_reuse_keeps_valid_key(same):
    row = SimpleNamespace(report_url=BIO_URL, report_s3_key=BIO_KEY)
    replace_ihr_report_url_without_s3(row, same)
    assert row.report_s3_key == BIO_KEY


def test_url_on_row_without_url_clears_orphan_key():
    row = SimpleNamespace(report_url=None, report_s3_key=BIO_KEY)
    replace_ihr_report_url_without_s3(row, FITPRINT_URL)
    assert row.report_s3_key is None


def test_stale_key_would_have_been_delivered_instead_of_new_report(monkeypatch):
    """Why it matters: delivery prefers the S3 key over the URL for WhatsApp."""
    monkeypatch.setattr(
        "modules.reports.report_download_url.generate_presigned_report_url",
        lambda key, **kw: f"https://bucket.s3.amazonaws.com/{key}?X-Amz-Signature=x",
    )
    stale = resolve_report_url_for_notification_channel(
        channel="whatsapp", s3_key=BIO_KEY, legacy_url=AURAE_URL
    )
    assert BIO_KEY in stale  # the old Bio-AI PDF, not the Aurae report
    row = SimpleNamespace(report_url=BIO_URL, report_s3_key=BIO_KEY)
    replace_ihr_report_url_without_s3(row, AURAE_URL)
    fixed = resolve_report_url_for_notification_channel(
        channel="whatsapp", s3_key=row.report_s3_key, legacy_url=row.report_url
    )
    assert fixed == AURAE_URL


# ── FitPrint loader (real loader logic; eligibility query and session faked) ──


class _FakeDb:
    def __init__(self):
        self.flushes = 0
        self.commits = 0

    async def flush(self):
        self.flushes += 1

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_url", "fetched_url", "expected_key"),
    [
        (BIO_URL, FITPRINT_URL, None),  # incompatible replacement → key cleared
        (BIO_URL, BIO_URL, BIO_KEY),  # same report reused → key kept
    ],
)
async def test_fitprint_loader_clears_key_only_when_url_changes(
    monkeypatch, existing_url, fetched_url, expected_key
):
    from modules.notifications import load_fitprint_reports as mod

    ihr = SimpleNamespace(reports=None, report_url=existing_url, report_s3_key=BIO_KEY)

    async def fake_eligible(db, today, *, all_engagements=False):
        return [(7, 8, "MS-REC", "7", None, existing_url, 55, 66)]

    async def fake_get_or_create(db, **kwargs):
        return ihr

    async def fake_tracked(db, *, operation, **kwargs):
        return await operation()

    class _Metsights:
        async def get_report(self, *, record_id, assessment_type_code):
            return {"file": fetched_url, "sections": [{"x": 1}]}

        async def get_report_pdf(self, *, record_id, assessment_type_code):
            raise AssertionError("PDF fetch only runs when report_url is missing")

    monkeypatch.setattr(mod, "_get_eligible_participants", fake_eligible)
    monkeypatch.setattr(mod, "_get_or_create_ihr", fake_get_or_create)
    monkeypatch.setattr(mod, "tracked_integration_call", fake_tracked)

    db = _FakeDb()
    await mod.load_fitprint_reports(db, metsights_service=_Metsights())

    assert ihr.report_url == fetched_url
    assert ihr.report_s3_key == expected_key
    assert db.flushes >= 1  # url and key written in the same flush


# ── Aurae VIFC webhook (real endpoint, real PostgreSQL) ──────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("webhook_url", "expected_key"),
    [(AURAE_URL, None), (BIO_URL, BIO_KEY)],
)
async def test_aurae_report_webhook_does_not_leave_stale_bioai_key(
    async_client, test_db_session, monkeypatch, webhook_url, expected_key
):
    from modules.reports.models import IndividualHealthReport
    from tests.modules.questionnaire.test_questionnaire_user_routes import _ensure_test_engagement
    from tests.modules.webhooks.test_aurae_webhook import (
        _auth_headers,
        _configure_webhook_auth,
        _report_payload,
        _seed_vifc_instance,
        _seed_vifc_package,
        _seed_vifc_user,
    )

    _configure_webhook_auth(monkeypatch)
    await _ensure_test_engagement(test_db_session)
    uid, aid = 99161, 99162
    pkg_id = await _seed_vifc_package(test_db_session, package_id=9916)
    await _seed_vifc_user(test_db_session, user_id=uid)
    await _seed_vifc_instance(test_db_session, assessment_instance_id=aid, user_id=uid, package_id=pkg_id)
    # Row already carries a Bio-AI report with a private S3 copy.
    test_db_session.add(
        IndividualHealthReport(
            user_id=uid,
            engagement_id=1,
            assessment_instance_id=aid,
            report_url=BIO_URL,
            report_s3_key=BIO_KEY,
        )
    )
    await test_db_session.commit()

    response = await async_client.post(
        "/webhooks/aurae",
        json=_report_payload(api_customer_id=str(aid), urls=[webhook_url]),
        headers=_auth_headers(),
    )
    assert response.status_code == 200, response.text

    test_db_session.expire_all()
    ihr = (
        await test_db_session.execute(
            select(IndividualHealthReport).where(IndividualHealthReport.assessment_instance_id == aid)
        )
    ).scalar_one()
    assert ihr.report_url == webhook_url
    assert ihr.report_s3_key == expected_key
