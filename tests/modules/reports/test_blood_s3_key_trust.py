"""A stored Blood ``diagnostic_report_s3_key`` is reused only for the URL it was archived as.

Archival writes ``<BLOOD_REPORTS_BASE_URL>/<name>.pdf`` and uploads the same bytes to
``blood/<name>.pdf``. A key paired with a different URL would make delivery send an
older PDF for a newer report URL.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.reports.blood_report_archival import (
    resolve_blood_report_archive_result,
    trusted_blood_s3_key,
)
from modules.reports.healthians_booking_resolver import HealthiansBookingSource

BASE = "https://supershyft.com/reports"
URL_A = f"{BASE}/AaAaAaAaAaAaAaAa.pdf"
KEY_A = "blood/AaAaAaAaAaAaAaAa.pdf"
URL_B = f"{BASE}/BbBbBbBbBbBbBbBb.pdf"
HEALTHIANS_URL = "https://healthians.example.com/report/123.pdf"


@pytest.fixture(autouse=True)
def _archive_settings(monkeypatch):
    monkeypatch.setattr(
        "modules.reports.blood_report_archival.settings.BLOOD_REPORTS_BASE_URL", BASE
    )
    monkeypatch.setattr("modules.reports.blood_report_archival.settings.DEBUG", False)


# ── trusted_blood_s3_key ─────────────────────────────────────────────────────


def test_matching_key_is_trusted():
    assert trusted_blood_s3_key(URL_A, KEY_A) == KEY_A
    assert trusted_blood_s3_key(f"  {URL_A} ", f" {KEY_A} ") == KEY_A


@pytest.mark.parametrize(
    "url,key",
    [
        (URL_B, KEY_A),  # key belongs to another archived PDF
        (URL_A, "blood/AaAaAaAaAaAaAaAa.PDF"),
        (URL_A, "bioai/AaAaAaAaAaAaAaAa.pdf"),
        (HEALTHIANS_URL, KEY_A),  # non-archived URL never has a trusted key
        (None, KEY_A),
        ("", KEY_A),
        (URL_A, None),
        (URL_A, "  "),
    ],
)
def test_mismatched_missing_or_malformed_key_is_dropped(url, key):
    assert trusted_blood_s3_key(url, key) is None


def test_debug_http_url_never_trusts_a_key(monkeypatch):
    monkeypatch.setattr("modules.reports.blood_report_archival.settings.DEBUG", True)
    assert trusted_blood_s3_key(HEALTHIANS_URL, KEY_A) is None


# ── resolve_blood_report_archive_result ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("is_full", [True, False])
async def test_existing_url_keeps_its_own_key(is_full):
    result = await resolve_blood_report_archive_result(
        "",
        is_full_report=is_full,
        existing_url=URL_A,
        assessment_instance_id=1,
        existing_s3_key=KEY_A,
    )
    assert result is not None
    assert (result.url, result.s3_key) == (URL_A, KEY_A)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_full", [True, False])
async def test_new_url_with_previous_rows_key_drops_key(is_full):
    """Before the fix this returned (URL_B, KEY_A): the old PDF for the new URL."""
    result = await resolve_blood_report_archive_result(
        URL_B,
        is_full_report=is_full,
        existing_url=URL_B,
        assessment_instance_id=1,
        existing_s3_key=KEY_A,
    )
    assert result is not None
    assert result.url == URL_B  # legacy URL behaviour unchanged
    assert result.s3_key is None


# ── resolve_blood_report_url (call-site level) ───────────────────────────────


@pytest.mark.asyncio
async def test_resolver_does_not_pair_provider_url_with_stale_root_key(monkeypatch):
    """Root has a stale key and no persistable URL; provider returns archived URL B."""
    from modules.reports import blood_report_resolver as resolver

    root = SimpleNamespace(
        diagnostic_report_url=None,
        diagnostic_report_s3_key=KEY_A,
        report_received_at=None,
        blood_parameters_full_report=None,
        blood_parameters_verified_at=None,
    )
    monkeypatch.setattr(resolver, "get_current_report_root", AsyncMock(return_value=root))
    monkeypatch.setattr(resolver, "_ensure_blood_storage_root", AsyncMock(return_value=root))
    monkeypatch.setattr(
        resolver,
        "resolve_healthians_booking_id",
        AsyncMock(
            return_value=SimpleNamespace(
                source=HealthiansBookingSource.METSIGHTS,
                booking_id="BK1",
                collection_data={"file": URL_B},
            )
        ),
    )
    repo = MagicMock()
    repo.resolve_blood_storage_assessment_instance_id = AsyncMock(return_value=7)
    db = MagicMock()
    db.flush = AsyncMock()

    url = await resolver.resolve_blood_report_url(
        db,
        user_id=1,
        engagement_id=2,
        assessment_instance_id=7,
        metsights_record_id="REC1",
        metsights_service=MagicMock(),
        reports_repository=repo,
        first_name="A",
        last_name="B",
    )

    assert url == URL_B
    assert root.diagnostic_report_url == URL_B
    assert root.diagnostic_report_s3_key is None
