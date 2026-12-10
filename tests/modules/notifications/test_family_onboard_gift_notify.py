"""Unit tests for family-onboard gift-card URL helpers (payments.completed WA header)."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select, text

from core.exceptions import AppError
from db.column_types import STATUS_INTEGRATION_SYNC
from modules.bioai_report.client import BioAiReportsClient
from modules.engagements.models import Engagement
from modules.notifications.family_onboard_gift_notify import (
    GIFT_URL,
    _participant_details,
    _resolve_receiver_gift_card_url,
    occasion_for_discount_code,
)
from modules.users.models import User

_TEST_CARD_URL = "https://bio-ai-reports.supershyft.com/r/test-family-gift-card"


async def _seed_diagnostic_package(test_db_session) -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO assessment_packages (package_id, package_code, display_name, status) "
            "VALUES (1, 'PK-FOG', 'Package', 1) ON CONFLICT (package_id) DO NOTHING"
        )
    )
    await test_db_session.execute(
        text(
            "INSERT INTO diagnostic_package (diagnostic_package_id, reference_id, package_name, "
            "diagnostic_provider, status, bookings_count) "
            "VALUES (1, 'REF-FOG', 'Diag', 'healthians', 1, 0) "
            "ON CONFLICT (diagnostic_package_id) DO NOTHING"
        )
    )


async def _seed_engagement(test_db_session, *, engagement_id: int) -> None:
    await _seed_diagnostic_package(test_db_session)
    existing = await test_db_session.get(Engagement, engagement_id)
    if existing is None:
        test_db_session.add(
            Engagement(
                engagement_id=engagement_id,
                engagement_name="Family Gift Test",
                engagement_code=f"FG{engagement_id}",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=1,
                city="BLR",
                slot_duration=20,
                start_date=date(2026, 10, 22),
                end_date=date(2026, 10, 22),
                status="running",
            )
        )
    await test_db_session.commit()


def test_occasion_for_discount_code():
    assert occasion_for_discount_code("SUPERDIWALI") == "diwali"
    assert occasion_for_discount_code("superdiwali") == "diwali"
    assert occasion_for_discount_code("SUPERCHRISTMAS") == "christmas"
    assert occasion_for_discount_code("SAVE10") is None
    assert occasion_for_discount_code(None) is None
    assert occasion_for_discount_code("") is None


async def _reload_user(test_db_session, user_id: int) -> User:
    row = await test_db_session.execute(select(User).where(User.user_id == user_id))
    return row.scalar_one()


@pytest.mark.asyncio
async def test_participant_details_includes_gift_url(test_db_session):
    booker = User(
        user_id=88501,
        first_name="Adi",
        last_name="Kumar",
        phone="9000885001",
        email="adi@example.com",
        is_participant=True,
        status="active",
    )
    recipient = User(
        user_id=88502,
        first_name="Akash",
        last_name="Kumar",
        phone="9000885002",
        email="akash@example.com",
        is_participant=True,
        status="active",
    )
    details = _participant_details(
        booker=booker,
        recipient=recipient,
        relationship="child",
        gift_url=_TEST_CARD_URL,
    )
    assert details["gift_url"] == _TEST_CARD_URL
    assert details["booker_name"] == "Adi Kumar"
    assert details["recipient_name"] == "Akash Kumar"
    assert details["relationship"] == "Child"


@pytest.mark.asyncio
async def test_resolve_gift_card_superdiwali_creates_bio_card(test_db_session, monkeypatch):
    await _seed_engagement(test_db_session, engagement_id=88510)
    payloads: list[dict] = []

    async def _create_gift_card(self, payload):
        payloads.append(payload)
        return {"url": _TEST_CARD_URL, "payload_echo": payload}

    monkeypatch.setattr(BioAiReportsClient, "create_gift_card", _create_gift_card)

    booker = User(
        user_id=88511,
        first_name="Adi",
        last_name="Kumar",
        phone="9000885111",
        email="adi11@example.com",
        is_participant=True,
        status="active",
    )
    recipient = User(
        user_id=88512,
        first_name="Akash",
        last_name="Kumar",
        phone="9000885112",
        email="akash11@example.com",
        is_participant=True,
        status="active",
    )
    test_db_session.add_all([booker, recipient])
    await test_db_session.commit()
    booker = await _reload_user(test_db_session, 88511)
    recipient = await _reload_user(test_db_session, 88512)

    url = await _resolve_receiver_gift_card_url(
        test_db_session,
        booker=booker,
        recipient=recipient,
        engagement_id=88510,
        relationship="child",
        booker_message="Happy Diwali",
        discount_code="SUPERDIWALI",
    )
    assert url == _TEST_CARD_URL
    assert len(payloads) == 1
    assert payloads[0]["occasion"] == "diwali"

    sync_row = (
        await test_db_session.execute(
            text(
                "SELECT status, api_endpoint_url, response_payload "
                "FROM integration_sync_logs "
                "WHERE provider = 'bio_ai_reports' AND engagement_id = :eid AND user_id = :uid"
            ),
            {"eid": 88510, "uid": 88512},
        )
    ).first()
    assert sync_row is not None
    assert sync_row.status == STATUS_INTEGRATION_SYNC["success"]
    assert str(sync_row.api_endpoint_url).endswith("/api/cards")


@pytest.mark.asyncio
async def test_resolve_gift_card_superchristmas_occasion(test_db_session, monkeypatch):
    await _seed_engagement(test_db_session, engagement_id=88520)
    payloads: list[dict] = []

    async def _create_gift_card(self, payload):
        payloads.append(payload)
        return {"url": _TEST_CARD_URL}

    monkeypatch.setattr(BioAiReportsClient, "create_gift_card", _create_gift_card)

    booker = User(
        user_id=88521,
        first_name="Adi",
        last_name="Kumar",
        phone="9000885211",
        email="adi21@example.com",
        is_participant=True,
        status="active",
    )
    recipient = User(
        user_id=88522,
        first_name="Akash",
        last_name="Kumar",
        phone="9000885222",
        email="akash22@example.com",
        is_participant=True,
        status="active",
    )
    test_db_session.add_all([booker, recipient])
    await test_db_session.commit()
    booker = await _reload_user(test_db_session, 88521)
    recipient = await _reload_user(test_db_session, 88522)

    url = await _resolve_receiver_gift_card_url(
        test_db_session,
        booker=booker,
        recipient=recipient,
        engagement_id=88520,
        relationship="parent",
        discount_code="SUPERCHRISTMAS",
    )
    assert url == _TEST_CARD_URL
    assert len(payloads) == 1
    assert payloads[0]["occasion"] == "christmas"


@pytest.mark.asyncio
async def test_resolve_gift_card_skipped_without_mapped_coupon(test_db_session, monkeypatch):
    await _seed_engagement(test_db_session, engagement_id=88530)
    call_count = {"n": 0}

    async def _create_gift_card(self, payload):
        call_count["n"] += 1
        return {"url": _TEST_CARD_URL}

    monkeypatch.setattr(BioAiReportsClient, "create_gift_card", _create_gift_card)

    booker = User(
        user_id=88531,
        first_name="Adi",
        last_name="Kumar",
        phone="9000885311",
        email="adi31@example.com",
        is_participant=True,
        status="active",
    )
    recipient = User(
        user_id=88532,
        first_name="Akash",
        last_name="Kumar",
        phone="9000885322",
        email="akash32@example.com",
        is_participant=True,
        status="active",
    )
    test_db_session.add_all([booker, recipient])
    await test_db_session.commit()
    booker = await _reload_user(test_db_session, 88531)
    recipient = await _reload_user(test_db_session, 88532)

    url = await _resolve_receiver_gift_card_url(
        test_db_session,
        booker=booker,
        recipient=recipient,
        engagement_id=88530,
        relationship="child",
        discount_code="SAVE10",
    )
    assert url == GIFT_URL
    assert call_count["n"] == 0


@pytest.mark.asyncio
async def test_resolve_gift_card_api_failure_falls_back_to_app_url(test_db_session, monkeypatch):
    await _seed_engagement(test_db_session, engagement_id=88540)

    async def _fail_create(self, payload):
        raise AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports request failed",
        )

    monkeypatch.setattr(BioAiReportsClient, "create_gift_card", _fail_create)

    booker = User(
        user_id=88541,
        first_name="Aanya",
        last_name="K",
        phone="9000885441",
        email="aanya@example.com",
        is_participant=True,
        status="active",
    )
    recipient = User(
        user_id=88542,
        first_name="Rohan",
        last_name="K",
        phone="9000885442",
        email="rohan@example.com",
        is_participant=True,
        status="active",
    )
    test_db_session.add_all([booker, recipient])
    await test_db_session.commit()
    booker = await _reload_user(test_db_session, 88541)
    recipient = await _reload_user(test_db_session, 88542)

    url = await _resolve_receiver_gift_card_url(
        test_db_session,
        booker=booker,
        recipient=recipient,
        engagement_id=88540,
        relationship="sister",
        booker_message="Wishing you joy and light.",
        discount_code="SUPERDIWALI",
    )
    assert url == GIFT_URL

    failed_row = (
        await test_db_session.execute(
            text(
                "SELECT status, api_endpoint_url "
                "FROM integration_sync_logs "
                "WHERE provider = 'bio_ai_reports' AND engagement_id = :eid AND user_id = :uid"
            ),
            {"eid": 88540, "uid": 88542},
        )
    ).first()
    assert failed_row is not None
    assert failed_row.status == STATUS_INTEGRATION_SYNC["failed"]
    assert str(failed_row.api_endpoint_url).endswith("/api/cards")


@pytest.mark.asyncio
async def test_resolve_gift_card_url_reuses_session_cache(test_db_session, monkeypatch):
    """payments.completed emit must not create duplicate bio-ai cards per session."""
    await _seed_engagement(test_db_session, engagement_id=88401)
    create_calls: list[dict] = []

    async def _create_gift_card(self, payload):
        create_calls.append(payload)
        return {"url": _TEST_CARD_URL, "payload_echo": payload}

    monkeypatch.setattr(BioAiReportsClient, "create_gift_card", _create_gift_card)

    booker = User(
        user_id=88411,
        first_name="Adi",
        last_name="Kumar",
        phone="9000884111",
        email="adi411@example.com",
        is_participant=True,
        status="active",
    )
    recipient = User(
        user_id=88412,
        first_name="Akash",
        last_name="Kumar",
        phone="9000884112",
        email="akash411@example.com",
        is_participant=True,
        status="active",
    )
    test_db_session.add_all([booker, recipient])
    await test_db_session.commit()
    booker = await _reload_user(test_db_session, 88411)
    recipient = await _reload_user(test_db_session, 88412)

    first = await _resolve_receiver_gift_card_url(
        test_db_session,
        booker=booker,
        recipient=recipient,
        engagement_id=88401,
        relationship="parent",
        booker_message="Merry Christmas",
        discount_code="SUPERCHRISTMAS",
    )
    second = await _resolve_receiver_gift_card_url(
        test_db_session,
        booker=booker,
        recipient=recipient,
        engagement_id=88401,
        relationship="parent",
        booker_message="Merry Christmas",
        discount_code="SUPERCHRISTMAS",
    )
    assert first == _TEST_CARD_URL
    assert second == _TEST_CARD_URL
    assert len(create_calls) == 1
    assert create_calls[0]["occasion"] == "christmas"