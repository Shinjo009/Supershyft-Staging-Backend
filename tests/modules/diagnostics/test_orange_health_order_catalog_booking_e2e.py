"""E2E-style: Orange Health create-order payload for public vs custom packages."""

from __future__ import annotations

from datetime import date, time, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from modules.bookings import orange_health_flow
from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageGroup,
    DiagnosticPackageTestGroup,
    DiagnosticTestGroup,
)
from modules.engagements.models import (
    BloodCollectionType,
    Engagement,
    EngagementParticipant,
    ParticipantBloodBooking,
)
from modules.users.models import User


async def _seed_orange_booking_fixture(test_db_session, *, package: DiagnosticPackage, user_id: int):
    engagement_id = 89201
    await test_db_session.execute(
        text(
            "INSERT INTO assessment_packages (package_id, package_code, display_name, status) "
            "VALUES (1, 'PKG1', 'Test Package', 1) ON CONFLICT (package_id) DO NOTHING"
        )
    )
    existing_pkg = await test_db_session.get(DiagnosticPackage, package.diagnostic_package_id)
    if existing_pkg is None:
        test_db_session.add(package)
    test_db_session.add(
        Engagement(
            engagement_id=engagement_id,
            engagement_name="Orange Custom",
            engagement_code="OH89201",
            assessment_package_id=1,
            diagnostic_package_id=package.diagnostic_package_id,
            status="running",
            start_date=date.today(),
            end_date=date.today() + timedelta(days=7),
            city="Bangalore",
            blood_collection_type=BloodCollectionType.home_collection,
            address="Koramangala",
            latitude=12.93,
            longitude=77.62,
        )
    )
    user = await test_db_session.get(User, user_id)
    if user is None:
        test_db_session.add(
            User(
                user_id=user_id,
                age=30,
                phone="8920100001",
                email=f"orange{user_id}@example.com",
                status="active",
                first_name="Test",
                last_name="User",
                gender="female",
                relationship="self",
            )
        )
    await test_db_session.flush()
    coll_date = date.today() + timedelta(days=2)
    slot_id = f"{coll_date.isoformat()}T06:00:00"
    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=89201,
            engagement_id=engagement_id,
            user_id=user_id,
            booked_by_user_id=user_id,
            paid=False,
            address="Koramangala, Bengaluru",
            latitude=12.93,
            longitude=77.62,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        ParticipantBloodBooking(
            engagement_participant_id=89201,
            collection_date=coll_date,
            collection_time=time(6, 0),
            collection_time_slot_id=slot_id,
            status="active",
        )
    )
    await test_db_session.commit()
    return engagement_id, user_id, slot_id


@pytest.mark.asyncio
async def test_orange_public_package_create_order_uses_packages(test_db_session):
    pkg = DiagnosticPackage(
        diagnostic_package_id=89210,
        reference_id="REF89210",
        package_name="Orange Public",
        diagnostic_provider="orange_health",
        external_package_code="5",
        status="active",
        bookings_count=0,
    )
    engagement_id, user_id, _ = await _seed_orange_booking_fixture(test_db_session, package=pkg, user_id=89210)

    mock_create = AsyncMock(
        return_value={
            "request_id": "BLR1",
            "token": "tok",
            "status": "Scheduled",
            "orders": [{"id": 1, "alnumOrderId": "OBLR1", "partnerReferenceId": str(user_id)}],
        }
    )
    user = await test_db_session.get(User, user_id)
    engagement = await test_db_session.get(Engagement, engagement_id)
    participant = await test_db_session.get(EngagementParticipant, 89201)
    pkg_row = await test_db_session.get(DiagnosticPackage, pkg.diagnostic_package_id)

    with patch(
        "modules.bookings.orange_health_flow.orange_health_client.create_order",
        mock_create,
    ), patch(
        "modules.bookings.orange_health_flow.log_orange_health_call",
        AsyncMock(),
    ), patch(
        "modules.bookings.orange_health_flow.release_request_transaction",
        AsyncMock(),
    ):
        result = await orange_health_flow.create_booking_for_member(
            test_db_session,
            engagement_id=engagement_id,
            user_id=user_id,
            participant=participant,
            engagement=engagement,
            user=user,
            pkg=pkg_row,
        )

    assert result["status"] == "success"
    payload = mock_create.await_args.args[0]
    detail = payload["patient_details"][0]
    assert detail["packages"] == [{"package_id": "5"}]
    assert "tests" not in detail


@pytest.mark.asyncio
async def test_orange_custom_no_package_code_create_order_uses_tests(test_db_session):
    owner_id = 89212
    participant_id = 89211
    owner = await test_db_session.get(User, owner_id)
    if owner is None:
        test_db_session.add(
            User(
                user_id=owner_id,
                age=40,
                phone="8921200000",
                status="active",
                first_name="Owner",
                last_name="Custom",
                gender="male",
            )
        )
    group_pkg = DiagnosticPackageGroup()
    test_db_session.add(group_pkg)
    await test_db_session.flush()
    pkg = DiagnosticPackage(
        diagnostic_package_id=89211,
        package_group_id=group_pkg.package_group_id,
        reference_id="REF89211",
        package_name="Orange Custom",
        diagnostic_provider="orange_health",
        external_package_code=None,
        created_by_user_id=owner_id,
        status="active",
        bookings_count=0,
    )
    test_db_session.add(pkg)
    await test_db_session.flush()
    tg = DiagnosticTestGroup(
        group_name="CBC",
        group_key="cbc",
        external_test_group_code="40",
        diagnostic_provider="orange_health",
    )
    test_db_session.add(tg)
    await test_db_session.flush()
    test_db_session.add(DiagnosticPackageTestGroup(diagnostic_package_id=pkg.diagnostic_package_id, group_id=tg.group_id))

    engagement_id, user_id, _ = await _seed_orange_booking_fixture(
        test_db_session, package=pkg, user_id=participant_id
    )

    mock_create = AsyncMock(
        return_value={
            "request_id": "BLR2",
            "token": "tok2",
            "status": "Scheduled",
            "orders": [{"id": 2, "alnumOrderId": "OBLR2", "partnerReferenceId": str(user_id)}],
        }
    )
    user = await test_db_session.get(User, user_id)
    engagement = await test_db_session.get(Engagement, engagement_id)
    participant = await test_db_session.get(EngagementParticipant, 89201)
    pkg_row = await test_db_session.get(DiagnosticPackage, pkg.diagnostic_package_id)

    with patch(
        "modules.bookings.orange_health_flow.orange_health_client.create_order",
        mock_create,
    ), patch(
        "modules.bookings.orange_health_flow.log_orange_health_call",
        AsyncMock(),
    ), patch(
        "modules.bookings.orange_health_flow.release_request_transaction",
        AsyncMock(),
    ):
        result = await orange_health_flow.create_booking_for_member(
            test_db_session,
            engagement_id=engagement_id,
            user_id=user_id,
            participant=participant,
            engagement=engagement,
            user=user,
            pkg=pkg_row,
        )

    assert result["status"] == "success"
    payload = mock_create.await_args.args[0]
    detail = payload["patient_details"][0]
    assert detail["tests"] == [{"test_id": "40"}]
    assert "packages" not in detail