"""Regression tests for booking-batch-3 (BK-4 reschedule lock, BK-5 reschedule address,
BK-6 Redcliffe unconfirmed bookings, BK-8 removal with live lab bookings)."""

from __future__ import annotations

from datetime import date, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from core.config import settings
from modules.assessments.models import AssessmentPackage
from modules.diagnostics.models import DiagnosticPackage
from modules.diagnostics.redcliffe.client import RedcliffeApiError
from modules.engagements.models import (
    BloodCollectionType,
    Engagement,
    EngagementParticipant,
    ParticipantBloodBooking,
)
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee
from tests.helpers.console_camp import upsert_camp_participant_with_schedule

BOOKED_DATE = date.today() + timedelta(days=2)
NEW_DATE = date.today() + timedelta(days=3)


async def _seed_booked_home_collection(
    session,
    *,
    engagement_id: int,
    diag_id: int,
    provider: str,
    external_code: str,
    employee_id: int,
    user_id: int,
    engagement_participant_id: int,
    booking_id: str | None = "HB-OLD",
) -> EngagementParticipant:
    if await session.get(AssessmentPackage, 1) is None:
        session.add(
            AssessmentPackage(package_id=1, package_code="PKG001", display_name="Test Package", status="active")
        )
    if await session.get(DiagnosticPackage, diag_id) is None:
        session.add(
            DiagnosticPackage(
                diagnostic_package_id=diag_id,
                reference_id=f"REF{diag_id}",
                package_name=f"{provider} home",
                diagnostic_provider=provider,
                external_package_code=external_code,
                original_price=999,
                status="active",
                bookings_count=0,
            )
        )
    await seed_employee(session, employee_id=employee_id, role="admin", commit=False)
    if await session.get(Engagement, engagement_id) is None:
        session.add(
            Engagement(
                engagement_id=engagement_id,
                engagement_name=f"Home {engagement_id}",
                engagement_code=f"HOME{engagement_id}",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=diag_id,
                status="running",
                start_date=date.today(),
                end_date=date.today() + timedelta(days=10),
                city="Bangalore",
                blood_collection_type=BloodCollectionType.home_collection,
            )
        )
    if await session.get(User, user_id) is None:
        session.add(
            User(
                user_id=user_id,
                age=30,
                phone=f"98{user_id:08d}"[-10:],
                email=f"u{user_id}@example.com",
                status="active",
                first_name="Batch",
                last_name="Three",
                gender="male",
                relationship="self",
            )
        )
    await session.flush()
    participant = await upsert_camp_participant_with_schedule(
        session,
        engagement_participant_id=engagement_participant_id,
        engagement_id=engagement_id,
        user_id=user_id,
        collection_date=BOOKED_DATE,
        collection_time=time(10, 0),
        booking_id=booking_id,
        barcode=booking_id,
    )
    participant.address = "123 MG Road"
    participant.city = "Bangalore"
    participant.pincode = "560001"
    participant.latitude = 12.97
    participant.longitude = 77.59
    row = await _current_row(session, engagement_participant_id)
    row.collection_time_slot_id = "STM_OLD" if provider == "healthians" else "11"
    await session.commit()
    return participant


async def _current_row(session, engagement_participant_id: int) -> ParticipantBloodBooking:
    return (
        await session.execute(
            select(ParticipantBloodBooking)
            .where(ParticipantBloodBooking.engagement_participant_id == engagement_participant_id)
            .where(ParticipantBloodBooking.status == "active")
            .order_by(ParticipantBloodBooking.id.desc())
        )
    ).scalars().first()


def _freeze_ok(slot_id: str) -> AsyncMock:
    return AsyncMock(
        return_value={"status": True, "resCode": "RES0001", "message": "Slot locked", "data": {"slot_id": slot_id}}
    )


async def _lock(async_client, base: str, auth: dict, slot_id: str):
    with patch(
        "modules.engagements.console.service.healthians_client.freeze_slot_v1", _freeze_ok(slot_id)
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        return await async_client.post(
            f"{base}/lock",
            json={
                "blood_collection_date": NEW_DATE.isoformat(),
                "blood_collection_time_slot_id": slot_id,
                "blood_collection_time_slot": "11:30:00",
            },
            headers=auth,
        )


async def _reschedule(async_client, base: str, auth: dict, slot_id: str, resp: dict):
    with patch(
        "modules.bookings.service.healthians_client.reschedule_booking_by_customer_v1",
        AsyncMock(return_value=resp),
    ), patch(
        "modules.bookings.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        return await async_client.patch(
            f"{base}/reschedule",
            json={
                "blood_collection_date": NEW_DATE.isoformat(),
                "blood_collection_time_slot_id": slot_id,
                "blood_collection_time_slot": "11:30:00",
                "reschedule_reason": "Customer asked for a later slot.",
            },
            headers=auth,
        )


# ─── BK-4 ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reschedule_lock_keeps_booked_slot_until_lab_confirms(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7301,
        diag_id=7301,
        provider="healthians",
        external_code="2005",
        employee_id=731,
        user_id=93301,
        engagement_participant_id=97301,
    )
    auth = employee_auth_header(731)
    base = "/engagements/7301/console/participants/93301/book-home-collection"

    lock_resp = await _lock(async_client, base, auth, "STM_NEW")
    assert lock_resp.status_code == 200

    test_db_session.expire_all()
    row = await _current_row(test_db_session, 97301)
    assert row.booking_id == "HB-OLD"
    assert row.collection_time_slot_id == "STM_OLD"
    assert row.collection_date == BOOKED_DATE
    assert row.pending_collection_time_slot_id == "STM_NEW"

    resp = await _reschedule(
        async_client,
        base,
        auth,
        "STM_NEW",
        {"status": True, "resCode": "RES0001", "message": "ok", "data": {"new_booking_id": "HB-NEW"}},
    )
    assert resp.status_code == 200

    test_db_session.expire_all()
    row = await _current_row(test_db_session, 97301)
    assert row.booking_id == "HB-NEW"
    assert row.collection_time_slot_id == "STM_NEW"
    assert row.collection_date == NEW_DATE
    assert row.pending_collection_time_slot_id is None


@pytest.mark.asyncio
async def test_failed_reschedule_leaves_booked_slot_untouched(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7302,
        diag_id=7301,
        provider="healthians",
        external_code="2005",
        employee_id=732,
        user_id=93302,
        engagement_participant_id=97302,
    )
    auth = employee_auth_header(732)
    base = "/engagements/7302/console/participants/93302/book-home-collection"

    assert (await _lock(async_client, base, auth, "STM_NEW")).status_code == 200
    resp = await _reschedule(
        async_client, base, auth, "STM_NEW", {"status": False, "resCode": "RES0002", "message": "Slot full"}
    )
    assert resp.status_code == 422

    test_db_session.expire_all()
    row = await _current_row(test_db_session, 97302)
    assert row.booking_id == "HB-OLD"
    assert row.collection_time_slot_id == "STM_OLD"
    assert row.collection_date == BOOKED_DATE
    assert row.collection_time == time(10, 0)


# ─── BK-5 ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reschedule_rejects_address_change(async_client, test_db_session):
    await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7303,
        diag_id=7301,
        provider="healthians",
        external_code="2005",
        employee_id=733,
        user_id=93303,
        engagement_participant_id=97303,
    )
    mock_geocode = AsyncMock()
    with patch("modules.engagements.console.service.search_places", mock_geocode):
        response = await async_client.post(
            "/engagements/7303/console/participants/93303/book-home-collection/check-service-availability",
            json={"address_line": "9 Other Street", "city": "Bangalore", "pincode": "560002", "for_reschedule": True},
            headers=employee_auth_header(733),
        )

    assert response.status_code == 422
    assert response.json()["error_code"] == "RESCHEDULE_ADDRESS_CHANGE_NOT_SUPPORTED"
    mock_geocode.assert_not_awaited()
    test_db_session.expire_all()
    participant = await test_db_session.get(EngagementParticipant, 97303)
    assert participant.address == "123 MG Road"
    assert participant.pincode == "560001"


@pytest.mark.asyncio
async def test_reschedule_same_address_keeps_stored_coordinates(async_client, test_db_session):
    await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7304,
        diag_id=7301,
        provider="healthians",
        external_code="2005",
        employee_id=734,
        user_id=93304,
        engagement_participant_id=97304,
    )
    mock_geocode = AsyncMock(return_value=[{"latitude": 1.0, "longitude": 2.0}])
    mock_serviceability = AsyncMock(return_value={"status": True, "data": {"zone_id": 77}, "message": "ok"})
    with patch("modules.engagements.console.service.search_places", mock_geocode), patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        response = await async_client.post(
            "/engagements/7304/console/participants/93304/book-home-collection/check-service-availability",
            json={"address_line": "123 MG Road", "city": "Bangalore", "pincode": "560001", "for_reschedule": True},
            headers=employee_auth_header(734),
        )

    assert response.status_code == 200
    mock_geocode.assert_not_awaited()
    assert mock_serviceability.await_args.kwargs["lat"] == "12.97"
    test_db_session.expire_all()
    participant = await test_db_session.get(EngagementParticipant, 97304)
    assert float(participant.latitude) == pytest.approx(12.97)


# ─── BK-6 ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_redcliffe_retry_confirms_existing_booking_instead_of_creating_another(test_db_session):
    from modules.engagements.console import home_collection_redcliffe

    participant = await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7305,
        diag_id=7305,
        provider="redcliffe",
        external_code="RC-1",
        employee_id=735,
        user_id=93305,
        engagement_participant_id=97305,
        booking_id=None,
    )
    user = await test_db_session.get(User, 93305)
    pkg = await test_db_session.get(DiagnosticPackage, 7305)

    mock_create = AsyncMock(return_value={"booking_id": "777001"})
    failing_confirm = AsyncMock(side_effect=RedcliffeApiError("confirm timed out"))
    with patch.object(home_collection_redcliffe.redcliffe_client, "center_create_booking", mock_create), patch.object(
        home_collection_redcliffe.redcliffe_client, "center_confirm_booking", failing_confirm
    ), patch.object(home_collection_redcliffe, "persist_redcliffe_sync_log_isolated", AsyncMock(return_value=1)), patch.object(
        home_collection_redcliffe, "finalize_redcliffe_sync_log_isolated", AsyncMock()
    ):
        with pytest.raises(Exception):
            await home_collection_redcliffe.create_booking(
                test_db_session,
                engagement_id=7305,
                user_id=93305,
                participant=participant,
                user=user,
                pkg=pkg,
            )
    mock_create.assert_awaited_once()

    test_db_session.expire_all()
    row = await _current_row(test_db_session, 97305)
    assert row.unconfirmed_booking_id == "777001"
    assert not (row.booking_id or "").strip()

    second_create = AsyncMock(return_value={"booking_id": "777999"})
    confirm_ok = AsyncMock(return_value={"booking_id": "777001", "booking_status": "confirmed"})
    participant = await test_db_session.get(EngagementParticipant, 97305)
    user = await test_db_session.get(User, 93305)
    pkg = await test_db_session.get(DiagnosticPackage, 7305)
    with patch.object(home_collection_redcliffe.redcliffe_client, "center_create_booking", second_create), patch.object(
        home_collection_redcliffe.redcliffe_client, "center_confirm_booking", confirm_ok
    ), patch.object(home_collection_redcliffe, "persist_redcliffe_sync_log_isolated", AsyncMock(return_value=1)), patch.object(
        home_collection_redcliffe, "finalize_redcliffe_sync_log_isolated", AsyncMock()
    ):
        result = await home_collection_redcliffe.create_booking(
            test_db_session,
            engagement_id=7305,
            user_id=93305,
            participant=participant,
            user=user,
            pkg=pkg,
        )
    await test_db_session.commit()

    second_create.assert_not_awaited()
    assert confirm_ok.await_args.kwargs["booking_id"] == "777001"
    assert result["booking_id"] == "777001"
    test_db_session.expire_all()
    row = await _current_row(test_db_session, 97305)
    assert row.booking_id == "777001"
    assert row.unconfirmed_booking_id is None


# ─── BK-8 ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_remove_participant_with_lab_booking_requires_force(async_client, test_db_session):
    await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7306,
        diag_id=7301,
        provider="healthians",
        external_code="2005",
        employee_id=736,
        user_id=93306,
        engagement_participant_id=97306,
    )
    auth = employee_auth_header(736)

    refused = await async_client.delete("/engagements/7306/participants/93306", headers=auth)
    assert refused.status_code == 409
    body = refused.json()
    assert body["error_code"] == "ACTIVE_LAB_BOOKINGS"
    assert body["participants"][0]["user_id"] == 93306
    assert body["participants"][0]["booking_id"] == "HB-OLD"
    test_db_session.expire_all()
    assert await test_db_session.get(EngagementParticipant, 97306) is not None

    forced = await async_client.delete(
        "/engagements/7306/participants/93306", params={"force": "true"}, headers=auth
    )
    assert forced.status_code == 200


@pytest.mark.asyncio
async def test_delete_engagement_with_lab_bookings_requires_force(async_client, test_db_session):
    await _seed_booked_home_collection(
        test_db_session,
        engagement_id=7307,
        diag_id=7301,
        provider="healthians",
        external_code="2005",
        employee_id=737,
        user_id=93307,
        engagement_participant_id=97307,
    )
    auth = employee_auth_header(737)

    refused = await async_client.delete("/engagements/7307", headers=auth)
    assert refused.status_code == 409
    assert refused.json()["error_code"] == "ACTIVE_LAB_BOOKINGS"
    test_db_session.expire_all()
    assert await test_db_session.get(Engagement, 7307) is not None

    forced = await async_client.delete("/engagements/7307", params={"force": "true"}, headers=auth)
    assert forced.status_code == 200
