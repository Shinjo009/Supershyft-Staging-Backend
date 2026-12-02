"""Tests for Redcliffe home-collection cancel and reschedule."""

from __future__ import annotations

from datetime import date, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from modules.audit.models import IntegrationSyncLog
from modules.diagnostics.models import DiagnosticPackage
from modules.engagements.models import (
    BloodCollectionType,
    Engagement,
    EngagementParticipant,
    ParticipantBloodBooking,
)
from modules.engagements.repository import EngagementsRepository
from modules.users.models import User


async def _seed_redcliffe_fixture(test_db_session):
    engagement_id = 88201
    user_id = 88201
    participant_id = 88201
    diag_id = 88201
    await test_db_session.execute(
        text(
            "INSERT INTO assessment_packages (package_id, package_code, display_name, status) "
            "VALUES (1, 'PKG1', 'Test Package', 1) ON CONFLICT (package_id) DO NOTHING"
        )
    )
    if await test_db_session.get(DiagnosticPackage, diag_id) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=diag_id,
                reference_id="REF88201",
                package_name="Redcliffe Home",
                diagnostic_provider="redcliffe",
                external_package_code="SE046F",
                status="active",
                bookings_count=0,
            )
        )
    coll_date = date.today() + timedelta(days=3)
    if await test_db_session.get(Engagement, engagement_id) is None:
        test_db_session.add(
            Engagement(
                engagement_id=engagement_id,
                engagement_name="Redcliffe Reschedule",
                engagement_code="RC88201",
                assessment_package_id=1,
                diagnostic_package_id=diag_id,
                status="running",
                start_date=date.today(),
                end_date=date.today() + timedelta(days=7),
                city="Noida",
                blood_collection_type=BloodCollectionType.home_collection,
            )
        )
    if await test_db_session.get(User, user_id) is None:
        test_db_session.add(
            User(
                user_id=user_id,
                age=30,
                phone="8820100001",
                email="redcliffe88201@example.com",
                status="active",
                first_name="Red",
                last_name="Cliffe",
                gender="male",
                relationship="self",
            )
        )
    await test_db_session.flush()
    slot_id = "14"
    if await test_db_session.get(EngagementParticipant, participant_id) is None:
        test_db_session.add(
            EngagementParticipant(
                engagement_participant_id=participant_id,
                engagement_id=engagement_id,
                user_id=user_id,
                booked_by_user_id=user_id,
                latitude=28.6,
                longitude=77.2,
                address="123 Test St",
            )
        )
    await test_db_session.flush()
    existing_row = (
        await test_db_session.execute(
            select(ParticipantBloodBooking).where(
                ParticipantBloodBooking.engagement_participant_id == participant_id,
                ParticipantBloodBooking.status == "active",
            )
        )
    ).scalar_one_or_none()
    if existing_row is None:
        test_db_session.add(
            ParticipantBloodBooking(
                engagement_participant_id=participant_id,
                collection_date=coll_date,
                collection_time=time(15, 30),
                collection_time_slot_id=slot_id,
                booking_id="1360273",
                barcode="1360273",
                diagnostic_provider="redcliffe",
                provider_status="Scheduled",
                status="active",
            )
        )
    else:
        existing_row.collection_time_slot_id = slot_id
        existing_row.booking_id = "1360273"
        existing_row.barcode = "1360273"
        existing_row.diagnostic_provider = "redcliffe"
    await test_db_session.commit()
    return engagement_id, user_id, participant_id, coll_date, slot_id


@pytest.mark.asyncio
async def test_redcliffe_cancel_clears_booking(test_db_session):
    engagement_id, user_id, participant_id, _, _ = await _seed_redcliffe_fixture(test_db_session)
    participant = await test_db_session.get(EngagementParticipant, participant_id)
    engagement = await test_db_session.get(Engagement, engagement_id)
    repository = EngagementsRepository()

    from modules.bookings import service as booking_service

    mock_update = AsyncMock(
        return_value={
            "status": "success",
            "booking_status": "cancelled",
            "message": "Booking is cancelled",
        }
    )
    with patch("modules.bookings.service.redcliffe_client.center_update_booking", mock_update):
        result = await booking_service.cancel_redcliffe_participant_booking(
            test_db_session,
            participant=participant,
            engagement=engagement,
            remarks="Customer unavailable",
            repository=repository,
        )

    assert result["status"] is True
    assert result["booking_id"] == "1360273"
    mock_update.assert_awaited_once()
    payload = mock_update.await_args.args[0]
    assert payload["booking_status"] == "cancelled"
    assert payload["booking_id"] == 1360273
    assert payload["remark"] == "Customer unavailable"

    active = (
        await test_db_session.execute(
            select(ParticipantBloodBooking).where(
                ParticipantBloodBooking.engagement_participant_id == participant_id,
                ParticipantBloodBooking.status == "active",
            )
        )
    ).scalar_one_or_none()
    assert active is None

    logs = (
        await test_db_session.execute(
            select(IntegrationSyncLog).where(
                IntegrationSyncLog.engagement_id == engagement_id,
                IntegrationSyncLog.provider == "redcliffe",
            )
        )
    ).scalars().all()
    assert any(log.status == "success" for log in logs)


@pytest.mark.asyncio
async def test_redcliffe_reschedule_creates_reschedule_row(test_db_session):
    engagement_id, user_id, participant_id, coll_date, slot_id = await _seed_redcliffe_fixture(
        test_db_session
    )
    participant = await test_db_session.get(EngagementParticipant, participant_id)
    engagement = await test_db_session.get(Engagement, engagement_id)

    from modules.bookings import service as booking_service

    mock_update = AsyncMock(
        return_value={
            "status": "success",
            "booking_status": "rescheduled",
            "message": "Booking is rescheduled",
        }
    )
    with patch("modules.bookings.service.redcliffe_client.center_update_booking", mock_update):
        result = await booking_service.reschedule_redcliffe_participant_booking(
            test_db_session,
            participant=participant,
            engagement=engagement,
            blood_collection_date=coll_date,
            blood_collection_time_slot_id=slot_id,
            blood_collection_time_slot="03:30 PM",
            reschedule_reason="Customer request",
        )

    assert result["status"] is True
    assert result["booking_id"] == "1360273"
    payload = mock_update.await_args.args[0]
    assert payload["collection_slot"] == 14
    assert payload["collection_date"] == coll_date.isoformat()

    rows = (
        await test_db_session.execute(
            select(ParticipantBloodBooking).where(
                ParticipantBloodBooking.engagement_participant_id == participant_id
            )
        )
    ).scalars().all()
    assert len(rows) >= 2
    active = [r for r in rows if r.status == "active"]
    assert len(active) == 1
    assert active[0].relation == "reschedule"
    assert active[0].booking_id == "1360273"

    logs = (
        await test_db_session.execute(
            select(IntegrationSyncLog).where(
                IntegrationSyncLog.engagement_id == engagement_id,
                IntegrationSyncLog.provider == "redcliffe",
            )
        )
    ).scalars().all()
    assert any(log.status == "success" for log in logs)


@pytest.mark.asyncio
async def test_cancel_by_provider_routes_redcliffe(test_db_session):
    engagement_id, user_id, participant_id, _, _ = await _seed_redcliffe_fixture(test_db_session)
    participant = await test_db_session.get(EngagementParticipant, participant_id)
    engagement = await test_db_session.get(Engagement, engagement_id)
    repository = EngagementsRepository()

    from modules.bookings import service as booking_service

    with patch(
        "modules.bookings.service.redcliffe_client.center_update_booking",
        AsyncMock(
            return_value={
                "status": "success",
                "booking_status": "cancelled",
                "message": "Booking is cancelled",
            }
        ),
    ):
        result = await booking_service.cancel_participant_booking_by_provider(
            test_db_session,
            participant=participant,
            engagement=engagement,
            remarks="cancel test",
            repository=repository,
        )
    assert result["status"] is True