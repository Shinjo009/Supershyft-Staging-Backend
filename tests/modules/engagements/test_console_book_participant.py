"""Tests for console book participant (`POST .../console/participants/{user_id}/book`)."""

from __future__ import annotations

from datetime import date, datetime, time
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text

from core.config import settings
from modules.assessments.models import AssessmentPackage
from modules.diagnostics.models import DiagnosticPackage
from modules.engagements.models import (
    BloodCollectionType,
    Engagement,
    EngagementParticipant,
    ParticipantBloodBooking,
)
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee
from tests.helpers.console_camp import get_current_blood_booking, upsert_camp_participant_with_schedule


def _auth_header(employee_id: int) -> dict[str, str]:
    return employee_auth_header(employee_id)


@pytest.mark.asyncio
async def test_console_book_participant_uses_engagement_external_camp_id(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")

    existing_pkg = await test_db_session.get(AssessmentPackage, 1)
    if existing_pkg is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=1,
                package_code="PKG001",
                display_name="Test Package",
                status="active",
            )
        )
    existing_diag = await test_db_session.get(DiagnosticPackage, 51)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=51,
                reference_id="REF51",
                package_name="Healthians Camp",
                diagnostic_provider="healthians",
                external_package_code="2002",
                status="active",
                bookings_count=0,
            )
        )
    else:
        existing_diag.diagnostic_provider = "healthians"
        existing_diag.external_package_code = "2002"

    await seed_employee(test_db_session, employee_id=601, role="admin", commit=False)

    existing_eng = await test_db_session.get(Engagement, 7101)
    if existing_eng is None:
        test_db_session.add(
            Engagement(
                engagement_id=7101,
                engagement_name="Camp Eng Book",
                engagement_code="CAMP7101",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=51,
                external_camp_id=3003,
                status="running",
                start_date=date.today(),
                end_date=date.today(),
                city="Delhi",
                latitude=28.6,
                longitude=77.2,
                pincode="110001",
                address="Camp Address",
            )
        )
    else:
        existing_eng.diagnostic_package_id = 51
        existing_eng.external_camp_id = 3003
        existing_eng.status = "running"
        existing_eng.latitude = 28.6
        existing_eng.longitude = 77.2
        existing_eng.pincode = "110001"
        existing_eng.address = "Camp Address"

    test_db_session.add(
        User(
            user_id=93102,
            age=35,
            phone="9310200000",
            email="pat.participant@example.com",
            status="active",
            first_name="Pat",
            last_name="Participant",
            gender="male",
            relationship="self",
        )
    )
    await test_db_session.flush()

    await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=96001,
        engagement_id=7101,
        user_id=93102,
        collection_date=date.today(),
        collection_time=time(10, 0),
        booking_id=None,
        barcode=None,
    )
    await test_db_session.commit()

    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}
    )
    mock_create_booking = AsyncMock(
        return_value={
            "status": True,
            "message": "Booking created",
            "booking_id": "1715622999",
            "lead_id": 99,
        }
    )

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_booking,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                response = await async_client.post(
                    "/engagements/7101/console/participants/93102/book",
                    json={"barcode": "BC96001"},
                    headers=_auth_header(601),
                )

    assert response.status_code == 200
    assert response.json()["data"]["booking_id"] == "1715622999"
    mock_create_booking.assert_awaited_once()
    booking_payload = mock_create_booking.await_args.args[1]
    assert booking_payload["camp_id"] == 3003
    assert booking_payload["package"] == [{"deal_id": ["package_2002"]}]
    customer = booking_payload["customer"][0]
    assert customer["age"] == 35
    assert customer["email"] == "pat.participant@example.com"
    assert booking_payload["email"] == "pat.participant@example.com"

    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96001
    )
    assert blood_row is not None
    assert blood_row.booking_id == "1715622999"
    assert blood_row.barcode == "BC96001"
    assert blood_row.collection_date == date.today()
    assert blood_row.collection_time == time(10, 0)
    assert blood_row.collected_at is not None


@pytest.mark.asyncio
async def test_console_book_participant_sync_collection_to_now(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")

    existing_pkg = await test_db_session.get(AssessmentPackage, 1)
    if existing_pkg is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=1,
                package_code="PKG001",
                display_name="Test Package",
                status="active",
            )
        )
    existing_diag = await test_db_session.get(DiagnosticPackage, 51)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=51,
                reference_id="REF51",
                package_name="Healthians Camp",
                diagnostic_provider="healthians",
                external_package_code="2002",
                status="active",
                bookings_count=0,
            )
        )
    else:
        existing_diag.diagnostic_provider = "healthians"
        existing_diag.external_package_code = "2002"

    await seed_employee(test_db_session, employee_id=602, role="admin", commit=False)

    existing_eng = await test_db_session.get(Engagement, 7103)
    if existing_eng is None:
        test_db_session.add(
            Engagement(
                engagement_id=7103,
                engagement_name="Camp Eng Sync Now",
                engagement_code="CAMP7103",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=51,
                external_camp_id=3003,
                status="running",
                start_date=date.today(),
                end_date=date.today(),
                city="Delhi",
                latitude=28.6,
                longitude=77.2,
                pincode="110001",
                address="Camp Address",
            )
        )
    else:
        existing_eng.diagnostic_package_id = 51
        existing_eng.external_camp_id = 3003
        existing_eng.status = "running"
        existing_eng.latitude = 28.6
        existing_eng.longitude = 77.2
        existing_eng.pincode = "110001"
        existing_eng.address = "Camp Address"

    test_db_session.add(
        User(
            user_id=93103,
            age=35,
            phone="9310300000",
            email="sync.participant@example.com",
            status="active",
            first_name="Sync",
            last_name="Participant",
            gender="male",
            relationship="self",
        )
    )
    await test_db_session.flush()

    original_date = date(2026, 1, 5)
    original_slot = time(9, 0, 0)
    existing_participant = await test_db_session.get(EngagementParticipant, 96003)
    if existing_participant is None:
        test_db_session.add(
            EngagementParticipant(
                engagement_participant_id=96003,
                engagement_id=7103,
                user_id=93103,
                booked_by_user_id=93103,
            )
        )
        await test_db_session.flush()
        test_db_session.add(
            ParticipantBloodBooking(
                engagement_participant_id=96003,
                collection_date=original_date,
                collection_time=original_slot,
            )
        )
    else:
        existing_participant.booked_by_user_id = 93103
        blood_row = (
            await test_db_session.execute(
                select(ParticipantBloodBooking).where(
                    ParticipantBloodBooking.engagement_participant_id == 96003
                )
            )
        ).scalars().first()
        if blood_row is None:
            test_db_session.add(
                ParticipantBloodBooking(
                    engagement_participant_id=96003,
                    collection_date=original_date,
                    collection_time=original_slot,
                )
            )
        else:
            blood_row.booking_id = None
            blood_row.barcode = None
            blood_row.collection_date = original_date
            blood_row.collection_time = original_slot
            blood_row.collected_at = None
    await test_db_session.commit()

    frozen_now = datetime(2026, 9, 19, 14, 37, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return frozen_now.replace(tzinfo=None)
            return frozen_now.astimezone(tz)

    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}
    )
    mock_create_booking = AsyncMock(
        return_value={
            "status": True,
            "message": "Booking created",
            "booking_id": "1715623010",
            "lead_id": 101,
        }
    )

    with patch(
        "modules.engagements.console.service.datetime",
        _FrozenDateTime,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
            mock_serviceability,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.create_booking_v3",
                mock_create_booking,
            ):
                with patch(
                    "modules.engagements.console.service.healthians_client.get_access_token",
                    AsyncMock(return_value="token"),
                ):
                    response = await async_client.post(
                        "/engagements/7103/console/participants/93103/book",
                        json={"barcode": "BC96003", "sync_collection_to_now": True},
                        headers=_auth_header(602),
                    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["booking_id"] == "1715623010"
    assert "engagement_date" not in data
    assert "slot_start_time" not in data
    assert data["collected_at"].startswith("2026-09-19T14:37:00")

    blood_row = (
        await test_db_session.execute(
            select(ParticipantBloodBooking).where(
                ParticipantBloodBooking.engagement_participant_id == 96003
            )
        )
    ).scalars().first()
    assert blood_row is not None
    assert blood_row.booking_id == "1715623010"
    assert blood_row.barcode == "BC96003"
    assert blood_row.collection_date == original_date
    assert blood_row.collection_time == original_slot
    assert blood_row.collected_at is not None
    assert blood_row.collected_at.astimezone(ZoneInfo("Asia/Kolkata")).replace(microsecond=0) == frozen_now


@pytest.mark.asyncio
async def test_console_home_collection_book_flow(async_client, test_db_session, monkeypatch):
    """Regression: check -> slots -> lock -> book must survive release_request_transaction."""
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")

    existing_pkg = await test_db_session.get(AssessmentPackage, 1)
    if existing_pkg is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=1,
                package_code="PKG001",
                display_name="Test Package",
                status="active",
            )
        )

    existing_diag = await test_db_session.get(DiagnosticPackage, 52)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=52,
                reference_id="REF52",
                package_name="Healthians Home",
                diagnostic_provider="healthians",
                external_package_code="2003",
                original_price=999,
                status="active",
                bookings_count=0,
            )
        )
    else:
        existing_diag.diagnostic_provider = "healthians"
        existing_diag.external_package_code = "2003"
        existing_diag.original_price = 999

    await seed_employee(test_db_session, employee_id=611, role="admin", commit=False)

    existing_eng = await test_db_session.get(Engagement, 7102)
    if existing_eng is None:
        test_db_session.add(
            Engagement(
                engagement_id=7102,
                engagement_name="Home Collection Eng",
                engagement_code="HOME7102",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=52,
                status="running",
                start_date=date.today(),
                end_date=date.today(),
                city="Bangalore",
                blood_collection_type=BloodCollectionType.home_collection,
            )
        )
    else:
        existing_eng.diagnostic_package_id = 52
        existing_eng.status = "running"
        existing_eng.blood_collection_type = BloodCollectionType.home_collection

    test_db_session.add(
        User(
            user_id=93112,
            age=28,
            phone="9311200000",
            email="home.participant@example.com",
            status="active",
            first_name="Home",
            last_name="Participant",
            gender="female",
            relationship="self",
        )
    )
    await test_db_session.flush()

    participant = await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=96002,
        engagement_id=7102,
        user_id=93112,
        collection_date=date.today(),
        collection_time=time(10, 0),
        booking_id=None,
        barcode=None,
    )
    participant.healthians_zone_id = None
    participant.latitude = None
    participant.longitude = None
    participant.address = None
    participant.pincode = None
    # BK-3: an earlier auto-booking failed; the manual console booking must clear it.
    participant.booking_fulfillment_status = "failed"
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96002
    )
    if blood_row is not None:
        blood_row.collection_time_slot_id = None
    await test_db_session.commit()

    auth = _auth_header(611)
    base = "/engagements/7102/console/participants/93112/book-home-collection"
    slot_date = date.today().isoformat()

    mock_geocode = AsyncMock(
        return_value=[
            {
                "latitude": 12.97,
                "longitude": 77.59,
                "state": "Karnataka",
                "country": "India",
            }
        ]
    )
    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 77}, "message": "ok"}
    )
    mock_slots = AsyncMock(
        return_value={
            "status": True,
            "data": [
                {
                    "end_time": "12:00:00",
                    "slot_date": slot_date,
                    "slot_time": "11:30:00",
                    "stm_id": "STM96002",
                }
            ],
        }
    )
    mock_freeze = AsyncMock(
        return_value={
            "status": True,
            "resCode": "RES0001",
            "message": "Slot locked",
            "data": {"slot_id": "STM96002", "freeze_time": "2026-08-31T11:00:00"},
        }
    )
    mock_create_booking = AsyncMock(
        return_value={
            "status": True,
            "message": "Booking created",
            "booking_id": "1715623000",
            "lead_id": 100,
        }
    )

    with patch("modules.engagements.console.service.search_places", mock_geocode):
        with patch(
            "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
            mock_serviceability,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                check_resp = await async_client.post(
                    f"{base}/check-service-availability",
                    json={
                        "address_line": "123 MG Road",
                        "city": "Bangalore",
                        "pincode": "560001",
                    },
                    headers=auth,
                )

    assert check_resp.status_code == 200
    assert check_resp.json()["data"]["zone_id"] == 77

    with patch(
        "modules.engagements.console.service.healthians_client.get_slots_by_location",
        mock_slots,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ):
            slots_resp = await async_client.post(
                f"{base}/available-slots",
                json={"blood_collection_date": slot_date},
                headers=auth,
            )

    assert slots_resp.status_code == 200
    assert slots_resp.json()["data"]["slots"][0]["stm_id"] == "STM96002"

    with patch(
        "modules.engagements.console.service.healthians_client.freeze_slot_v1",
        mock_freeze,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ):
            lock_resp = await async_client.post(
                f"{base}/lock",
                json={
                    "blood_collection_date": slot_date,
                    "blood_collection_time_slot_id": "STM96002",
                    "blood_collection_time_slot": "11:30:00",
                },
                headers=auth,
            )

    assert lock_resp.status_code == 200

    with patch(
        "modules.bookings.service.healthians_client.freeze_slot_v1",
        mock_freeze,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_booking,
        ), patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ), patch(
            "modules.bookings.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ):
            book_resp = await async_client.post(f"{base}/book", headers=auth)

    assert book_resp.status_code == 200
    assert book_resp.json()["data"]["booking_id"] == "1715623000"
    mock_create_booking.assert_awaited_once()
    booking_payload = mock_create_booking.await_args.args[1]
    assert booking_payload["customer"][0]["age"] == 28
    assert booking_payload["customer"][0]["email"] == "home.participant@example.com"
    assert booking_payload["slot"] == {"slot_id": "STM96002"}

    participant = await test_db_session.get(EngagementParticipant, 96002)
    assert participant.healthians_zone_id == "77"
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96002
    )
    assert blood_row is not None
    assert blood_row.booking_id == "1715623000"
    assert blood_row.collection_time_slot_id == "STM96002"
    fulfillment = (
        await test_db_session.execute(
            text(
                "SELECT booking_fulfillment_status FROM engagement_participants "
                "WHERE engagement_participant_id = 96002"
            )
        )
    ).scalar_one()
    assert fulfillment == "succeeded"


@pytest.mark.asyncio
async def test_console_home_collection_book_allows_blank_last_name(
    async_client, test_db_session, monkeypatch
):
    """Missing last name should not block Healthians booking; outbound name uses '-'."""
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")

    existing_diag = await test_db_session.get(DiagnosticPackage, 52)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=52,
                reference_id="REF52",
                package_name="Healthians Home",
                diagnostic_provider="healthians",
                external_package_code="2003",
                original_price=999,
                status="active",
                bookings_count=0,
            )
        )

    await seed_employee(test_db_session, employee_id=612, role="admin", commit=False)

    existing_eng = await test_db_session.get(Engagement, 7104)
    if existing_eng is None:
        test_db_session.add(
            Engagement(
                engagement_id=7104,
                engagement_name="Home Collection No Last",
                engagement_code="HOME7104",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=52,
                status="running",
                start_date=date.today(),
                end_date=date.today(),
                city="Chennai",
                blood_collection_type=BloodCollectionType.home_collection,
            )
        )

    test_db_session.add(
        User(
            user_id=93113,
            age=38,
            phone="9311300000",
            email="kanmani@example.com",
            status="active",
            first_name="Kanmani",
            last_name=None,
            gender="female",
            relationship="self",
        )
    )
    await test_db_session.flush()

    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=96003,
            engagement_id=7104,
            user_id=93113,
            booked_by_user_id=93113,
            healthians_zone_id="88",
            latitude=12.97,
            longitude=77.59,
            address="E802 Test",
            pincode="600097",
            sub_locality="",
            landmark="",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        ParticipantBloodBooking(
            engagement_participant_id=96003,
            collection_date=date.today(),
            collection_time=time(7, 30),
            collection_time_slot_id="STM96003",
        )
    )
    await test_db_session.commit()

    auth = _auth_header(612)
    base = "/engagements/7104/console/participants/93113/book-home-collection"
    mock_create_booking = AsyncMock(
        return_value={
            "status": True,
            "message": "Booking created",
            "booking_id": "1715623999",
            "lead_id": 101,
        }
    )

    mock_freeze = AsyncMock(
        return_value={
            "status": True,
            "resCode": "RES0001",
            "message": "Slot locked",
            "data": {"slot_id": "STM96003", "freeze_time": "2026-08-31T07:00:00"},
        }
    )
    with patch(
        "modules.bookings.service.healthians_client.freeze_slot_v1",
        mock_freeze,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_booking,
        ):
            book_resp = await async_client.post(f"{base}/book", headers=auth)

    assert book_resp.status_code == 200
    booking_payload = mock_create_booking.await_args.args[1]
    assert booking_payload["customer"][0]["customer_name"] == "KANMANI -"


@pytest.mark.asyncio
async def test_console_book_persists_barcode_when_healthians_fails(
    async_client, test_db_session, monkeypatch
):
    """Barcode must be saved on the participant even if createBooking_v3 fails."""
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")

    existing_pkg = await test_db_session.get(AssessmentPackage, 1)
    if existing_pkg is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=1,
                package_code="PKG001",
                display_name="Test Package",
                status="active",
            )
        )
    existing_diag = await test_db_session.get(DiagnosticPackage, 51)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=51,
                reference_id="REF51",
                package_name="Healthians Camp",
                diagnostic_provider="healthians",
                external_package_code="2002",
                status="active",
                bookings_count=0,
            )
        )
    else:
        existing_diag.diagnostic_provider = "healthians"
        existing_diag.external_package_code = "2002"

    await seed_employee(test_db_session, employee_id=621, role="admin", commit=False)

    existing_eng = await test_db_session.get(Engagement, 7105)
    if existing_eng is None:
        test_db_session.add(
            Engagement(
                engagement_id=7105,
                engagement_name="Camp Eng Book Fail",
                engagement_code="CAMP7105",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=51,
                external_camp_id=3005,
                status="running",
                start_date=date.today(),
                end_date=date.today(),
                city="Delhi",
                latitude=28.6,
                longitude=77.2,
                pincode="110001",
                address="Camp Address",
            )
        )
    else:
        existing_eng.diagnostic_package_id = 51
        existing_eng.external_camp_id = 3005
        existing_eng.status = "running"
        existing_eng.latitude = 28.6
        existing_eng.longitude = 77.2
        existing_eng.pincode = "110001"
        existing_eng.address = "Camp Address"

    test_db_session.add(
        User(
            user_id=93104,
            age=35,
            phone="9310400000",
            email="fail.participant@example.com",
            status="active",
            first_name="Fail",
            last_name="Participant",
            gender="male",
            relationship="self",
        )
    )
    await test_db_session.flush()

    await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=96004,
        engagement_id=7105,
        user_id=93104,
        collection_date=date.today(),
        collection_time=time(10, 0),
        booking_id=None,
        barcode=None,
    )
    await test_db_session.commit()

    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}
    )
    mock_create_booking = AsyncMock(
        return_value={"status": False, "message": "Healthians API unavailable"}
    )

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_booking,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                response = await async_client.post(
                    "/engagements/7105/console/participants/93104/book",
                    json={"barcode": "BC96004-KEEP"},
                    headers=_auth_header(621),
                )

    assert response.status_code == 422
    body = response.json()
    assert body["error_code"] == "HEALTHIANS_BOOKING_FAILED"
    assert body["message"] == "Healthians API unavailable"
    assert body.get("barcode_saved") is True
    assert body.get("barcode") == "BC96004-KEEP"

    # Expire cached identity so we see the early commit from book_participant.
    test_db_session.expire_all()
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96004
    )
    assert blood_row is not None
    assert blood_row.booking_id is None
    assert blood_row.barcode == "BC96004-KEEP"


async def _seed_minimal_camp_book(
    test_db_session,
    *,
    engagement_id: int,
    engagement_code: str,
    engagement_participant_id: int,
    user_id: int,
    employee_id: int,
) -> None:
    existing_pkg = await test_db_session.get(AssessmentPackage, 1)
    if existing_pkg is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=1,
                package_code="PKG001",
                display_name="Test Package",
                status="active",
            )
        )

    existing_diag = await test_db_session.get(DiagnosticPackage, 51)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=51,
                reference_id="REF51",
                package_name="Healthians Camp",
                diagnostic_provider="healthians",
                external_package_code="2002",
                status="active",
                bookings_count=0,
            )
        )

    await seed_employee(test_db_session, employee_id=employee_id, role="admin", commit=False)

    if await test_db_session.get(Engagement, engagement_id) is None:
        test_db_session.add(
            Engagement(
                engagement_id=engagement_id,
                engagement_name="Camp Eng Soft Fail",
                engagement_code=engagement_code,
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=51,
                external_camp_id=3003,
                status="running",
                start_date=date.today(),
                end_date=date.today(),
                city="Delhi",
                latitude=28.6,
                longitude=77.2,
                pincode="110001",
                address="Camp Address",
            )
        )

    if await test_db_session.get(User, user_id) is None:
        test_db_session.add(
            User(
                user_id=user_id,
                age=35,
                phone=str(9000000000 + (user_id % 100000000))[-10:],
                email=f"u{user_id}@example.com",
                status="active",
                first_name="Soft",
                last_name="Fail",
                gender="male",
                relationship="self",
            )
        )
        await test_db_session.flush()

    await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=engagement_participant_id,
        engagement_id=engagement_id,
        user_id=user_id,
        collection_date=date.today(),
        collection_time=time(10, 0),
        booking_id=None,
        barcode=None,
    )
    await test_db_session.commit()


@pytest.mark.asyncio
async def test_console_book_soft_success_when_serviceability_fails(
    async_client, test_db_session, monkeypatch
):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7106,
        engagement_code="CAMP7106",
        engagement_participant_id=96006,
        user_id=93106,
        employee_id=626,
    )

    mock_serviceability = AsyncMock(side_effect=RuntimeError("serviceability down"))

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ):
            response = await async_client.post(
                "/engagements/7106/console/participants/93106/book",
                json={"barcode": "BC96006"},
                headers=_auth_header(626),
            )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["booking_created"] is False
    assert data["barcode_saved"] is True
    assert data.get("internal_failure") is True
    test_db_session.expire_all()
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96006
    )
    assert blood_row.barcode == "BC96006"
    assert blood_row.booking_id is None


@pytest.mark.asyncio
async def test_console_book_soft_success_when_create_booking_raises(
    async_client, test_db_session, monkeypatch
):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7107,
        engagement_code="CAMP7107",
        engagement_participant_id=96007,
        user_id=93107,
        employee_id=627,
    )

    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}
    )
    mock_create_booking = AsyncMock(side_effect=RuntimeError("create booking timeout"))

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_booking,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                response = await async_client.post(
                    "/engagements/7107/console/participants/93107/book",
                    json={"barcode": "BC96007"},
                    headers=_auth_header(627),
                )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["booking_created"] is False
    assert data.get("internal_failure") is True
    test_db_session.expire_all()
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96007
    )
    assert blood_row.barcode == "BC96007"


@pytest.mark.asyncio
async def test_console_book_healthians_invalid_barcode_returns_422_with_barcode_saved(
    async_client, test_db_session, monkeypatch
):
    from modules.audit.models import IntegrationSyncLog

    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7109,
        engagement_code="CAMP7109",
        engagement_participant_id=96009,
        user_id=93109,
        employee_id=629,
    )

    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}
    )
    mock_create_booking = AsyncMock(
        return_value={
            "status": False,
            "message": "Invalid Barcode. 4544454555",
            "resCode": "RES0003",
            "caller": "validateCreateBookingV2",
        }
    )

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_booking,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                response = await async_client.post(
                    "/engagements/7109/console/participants/93109/book",
                    json={"barcode": "4544454555"},
                    headers=_auth_header(629),
                )

    assert response.status_code == 422
    body = response.json()
    assert body["error_code"] == "HEALTHIANS_BOOKING_FAILED"
    assert "Invalid Barcode" in body["message"]
    assert body.get("barcode_saved") is True
    assert body.get("barcode") == "4544454555"

    test_db_session.expire_all()
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96009
    )
    assert blood_row.barcode == "4544454555"
    assert blood_row.booking_id is None

    log_rows = (
        await test_db_session.execute(
            select(IntegrationSyncLog)
            .where(IntegrationSyncLog.engagement_id == 7109)
            .where(IntegrationSyncLog.user_id == 93109)
            .where(IntegrationSyncLog.api_endpoint_url.ilike("%createBooking_v3%"))
            .order_by(IntegrationSyncLog.sync_log_id.desc())
        )
    ).scalars().all()
    assert len(log_rows) >= 1
    assert log_rows[0].status == "failed"


@pytest.mark.asyncio
async def test_console_book_retry_after_soft_fail_creates_healthians_booking(
    async_client, test_db_session, monkeypatch
):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7108,
        engagement_code="CAMP7108",
        engagement_participant_id=96008,
        user_id=93108,
        employee_id=628,
    )

    mock_serviceability = AsyncMock(
        return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}
    )
    mock_create_fail = AsyncMock(return_value={"status": False, "message": "temporary"})
    mock_create_ok = AsyncMock(
        return_value={
            "status": True,
            "message": "ok",
            "booking_id": "1715899999",
            "lead_id": 1,
        }
    )

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_fail,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                first = await async_client.post(
                    "/engagements/7108/console/participants/93108/book",
                    json={"barcode": "BC96008"},
                    headers=_auth_header(628),
                )

    assert first.status_code == 422
    assert first.json()["error_code"] == "HEALTHIANS_BOOKING_FAILED"
    assert first.json().get("barcode_saved") is True

    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        mock_serviceability,
    ):
        with patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create_ok,
        ):
            with patch(
                "modules.engagements.console.service.healthians_client.get_access_token",
                AsyncMock(return_value="token"),
            ):
                second = await async_client.post(
                    "/engagements/7108/console/participants/93108/book",
                    json={"barcode": "BC96008"},
                    headers=_auth_header(628),
                )

    assert second.status_code == 200
    assert second.json()["data"]["booking_created"] is True
    assert second.json()["data"]["booking_id"] == "1715899999"
    test_db_session.expire_all()
    blood_row = await get_current_blood_booking(
        test_db_session, engagement_participant_id=96008
    )
    assert blood_row.barcode == "BC96008"
    assert blood_row.booking_id == "1715899999"


@pytest.mark.asyncio
async def test_console_camp_book_rejects_non_healthians_package(
    async_client, test_db_session, monkeypatch
):
    """BK-1: camp barcode booking must not send an Orange package to Healthians."""
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7120,
        engagement_code="CAMP7120",
        engagement_participant_id=96020,
        user_id=93120,
        employee_id=640,
    )
    if await test_db_session.get(DiagnosticPackage, 7120) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=7120,
                reference_id="REF7120",
                package_name="Orange Camp",
                diagnostic_provider="orange_health",
                external_package_code="OH-7120",
                status="active",
                bookings_count=0,
            )
        )
        await test_db_session.flush()
    engagement = await test_db_session.get(Engagement, 7120)
    engagement.diagnostic_package_id = 7120
    await test_db_session.commit()

    mock_create_booking = AsyncMock()
    with patch(
        "modules.engagements.console.service.healthians_client.create_booking_v3",
        mock_create_booking,
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        response = await async_client.post(
            "/engagements/7120/console/participants/93120/book",
            json={"barcode": "BC96020"},
            headers=_auth_header(640),
        )

    assert response.status_code == 422
    assert response.json()["error_code"] == "CAMP_PROVIDER_UNSUPPORTED"
    mock_create_booking.assert_not_awaited()


@pytest.mark.asyncio
async def test_console_home_collection_book_rejects_while_auto_booking_in_flight(
    async_client, test_db_session, monkeypatch
):
    """BK-3: a console booking while the auto-booking job is mid-flight would book the lab twice."""
    from datetime import timezone

    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7121,
        engagement_code="HOME7121",
        engagement_participant_id=96021,
        user_id=93121,
        employee_id=641,
    )
    engagement = await test_db_session.get(Engagement, 7121)
    engagement.blood_collection_type = BloodCollectionType.home_collection
    participant = await test_db_session.get(EngagementParticipant, 96021)
    participant.booking_fulfillment_status = "in_progress"
    participant.booking_fulfillment_updated_at = datetime.now(timezone.utc)
    await test_db_session.commit()

    mock_create_booking = AsyncMock()
    with patch(
        "modules.engagements.console.service.healthians_client.create_booking_v3",
        mock_create_booking,
    ):
        response = await async_client.post(
            "/engagements/7121/console/participants/93121/book-home-collection/book",
            headers=_auth_header(641),
        )

    assert response.status_code == 409
    assert response.json()["error_code"] == "BOOKING_IN_PROGRESS"
    mock_create_booking.assert_not_awaited()


@pytest.mark.asyncio
async def test_console_cancel_enforces_org_manager_department_scope(
    async_client, test_db_session, monkeypatch
):
    """BK-7: a department-scoped org manager must not cancel bookings outside their departments."""
    from types import SimpleNamespace

    from modules.organizations.models import Organization

    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7122,
        engagement_code="CAMP7122",
        engagement_participant_id=96022,
        user_id=93122,
        employee_id=642,
    )
    if await test_db_session.get(Organization, 7122) is None:
        test_db_session.add(Organization(organization_id=7122, name="Scoped Org", status="active"))
        await test_db_session.flush()
    engagement = await test_db_session.get(Engagement, 7122)
    engagement.organization_id = 7122
    participant = await test_db_session.get(EngagementParticipant, 96022)
    participant.participant_department = "sales"
    await test_db_session.commit()

    # Admin passes ensure_console_access; the department scope is what we exercise here.
    monkeypatch.setattr(
        "modules.employee.access_control.org_manager_contact_id",
        lambda *, employee=None, partner=None: 642,
    )
    monkeypatch.setattr(
        "modules.engagements.console.service.resolve_org_manager_scope_for_organization",
        lambda organization, contact_id: SimpleNamespace(
            participant_department_slugs_for_city=lambda city: {"hr"}
        ),
    )
    mock_cancel = AsyncMock(return_value={"cancelled": True})
    with patch("modules.bookings.service.cancel_participant_booking_by_provider", mock_cancel):
        response = await async_client.delete(
            "/engagements/7122/console/participants/93122/book",
            params={"remarks": "duplicate"},
            headers=_auth_header(642),
        )

    assert response.status_code == 403
    mock_cancel.assert_not_awaited()


async def _fulfillment_status(test_db_session, engagement_participant_id: int):
    return (
        await test_db_session.execute(
            text(
                "SELECT booking_fulfillment_status FROM engagement_participants "
                "WHERE engagement_participant_id = :id"
            ),
            {"id": engagement_participant_id},
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_console_camp_book_rejects_second_device_while_booking_in_flight(
    async_client, test_db_session, monkeypatch
):
    """BK-9: another device's booking for the same participant is mid-call to Healthians."""
    from datetime import timezone

    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7130,
        engagement_code="CAMP7130",
        engagement_participant_id=96030,
        user_id=93130,
        employee_id=650,
    )
    participant = await test_db_session.get(EngagementParticipant, 96030)
    participant.booking_fulfillment_status = "in_progress"
    participant.booking_fulfillment_updated_at = datetime.now(timezone.utc)
    blood_row = await get_current_blood_booking(test_db_session, engagement_participant_id=96030)
    blood_row.barcode = "BC-DEVICE-A"
    await test_db_session.commit()

    mock_create = AsyncMock()
    with patch(
        "modules.engagements.console.service.healthians_client.create_booking_v3", mock_create
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        response = await async_client.post(
            "/engagements/7130/console/participants/93130/book",
            json={"barcode": "BC-DEVICE-B"},
            headers=_auth_header(650),
        )

    assert response.status_code == 409
    assert response.json()["error_code"] == "BOOKING_IN_PROGRESS"
    mock_create.assert_not_awaited()
    test_db_session.expire_all()
    blood_row = await get_current_blood_booking(test_db_session, engagement_participant_id=96030)
    assert blood_row.barcode == "BC-DEVICE-A"


@pytest.mark.asyncio
async def test_console_camp_book_unknown_outcome_blocks_immediate_retry(
    async_client, test_db_session, monkeypatch
):
    """BK-9: createBooking timed out (it may exist at Healthians), so a retry must not rebook."""
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7131,
        engagement_code="CAMP7131",
        engagement_participant_id=96031,
        user_id=93131,
        employee_id=651,
    )
    serviceable = AsyncMock(return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"})
    timeout = AsyncMock(side_effect=RuntimeError("read timeout"))
    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        serviceable,
    ), patch(
        "modules.engagements.console.service.healthians_client.create_booking_v3", timeout
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        first = await async_client.post(
            "/engagements/7131/console/participants/93131/book",
            json={"barcode": "BC96031"},
            headers=_auth_header(651),
        )
    assert first.status_code == 200
    assert first.json()["data"]["booking_outcome_unknown"] is True
    assert await _fulfillment_status(test_db_session, 96031) == "in_progress"

    retry_create = AsyncMock(return_value={"status": True, "booking_id": "1715800001"})
    with patch(
        "modules.engagements.console.service.healthians_client.create_booking_v3", retry_create
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        retry = await async_client.post(
            "/engagements/7131/console/participants/93131/book",
            json={"barcode": "BC96031"},
            headers=_auth_header(651),
        )
    assert retry.status_code == 409
    assert retry.json()["error_code"] == "BOOKING_IN_PROGRESS"
    retry_create.assert_not_awaited()


@pytest.mark.asyncio
async def test_console_camp_book_rejection_releases_claim(async_client, test_db_session, monkeypatch):
    """BK-9: a definite Healthians rejection restores the prior status so a retry can book."""
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _seed_minimal_camp_book(
        test_db_session,
        engagement_id=7132,
        engagement_code="CAMP7132",
        engagement_participant_id=96032,
        user_id=93132,
        employee_id=652,
    )
    with patch(
        "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
        AsyncMock(return_value={"status": True, "data": {"zone_id": 42}, "message": "ok"}),
    ), patch(
        "modules.engagements.console.service.healthians_client.create_booking_v3",
        AsyncMock(return_value={"status": False, "message": "Invalid barcode"}),
    ), patch(
        "modules.engagements.console.service.healthians_client.get_access_token",
        AsyncMock(return_value="token"),
    ):
        response = await async_client.post(
            "/engagements/7132/console/participants/93132/book",
            json={"barcode": "BC96032"},
            headers=_auth_header(652),
        )
    assert response.status_code == 422
    assert await _fulfillment_status(test_db_session, 96032) is None
