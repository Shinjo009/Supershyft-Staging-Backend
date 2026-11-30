"""E2E: Healthians deal_id payloads for public vs custom packages."""

from __future__ import annotations

from datetime import date, time
from unittest.mock import AsyncMock, patch

import pytest

from core.config import settings
from modules.assessments.models import AssessmentPackage
from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageGroup,
    DiagnosticPackageTestGroup,
    DiagnosticTestGroup,
    DiagnosticTestGroupTest,
    HealthParameter,
)
from modules.engagements.models import Engagement
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee
from tests.helpers.console_camp import upsert_camp_participant_with_schedule


async def _ensure_assessment_package(session) -> None:
    existing = await session.get(AssessmentPackage, 1)
    if existing is None:
        session.add(
            AssessmentPackage(
                package_id=1,
                package_code="PKG001",
                display_name="Test Package",
                status="active",
            )
        )


async def _add_custom_healthians_package(
    session,
    *,
    package_id: int,
    created_by_user_id: int,
    external_package_code: str | None,
) -> DiagnosticPackage:
    group = DiagnosticPackageGroup()
    session.add(group)
    await session.flush()
    pkg = DiagnosticPackage(
        diagnostic_package_id=package_id,
        package_group_id=group.package_group_id,
        reference_id=f"REF{package_id}",
        package_name="Custom Healthians",
        diagnostic_provider="healthians",
        external_package_code=external_package_code,
        created_by_user_id=created_by_user_id,
        status="active",
        bookings_count=0,
        price=500,
        original_price=500,
    )
    session.add(pkg)
    await session.flush()
    return pkg


async def _assign_group_with_tests(
    session,
    *,
    package: DiagnosticPackage,
    group_key: str,
    external_test_group_code: str | None,
    tests: list[HealthParameter],
) -> DiagnosticTestGroup:
    group = DiagnosticTestGroup(
        group_name=group_key,
        group_key=group_key,
        external_test_group_code=external_test_group_code,
        diagnostic_provider="healthians",
    )
    session.add(group)
    session.add_all(tests)
    await session.flush()
    session.add(
        DiagnosticPackageTestGroup(
            diagnostic_package_id=package.diagnostic_package_id,
            group_id=group.group_id,
        )
    )
    for index, test in enumerate(tests):
        session.add(
            DiagnosticTestGroupTest(
                group_id=group.group_id,
                test_id=test.test_id,
                display_order=index,
            )
        )
    await session.flush()
    return group


@pytest.mark.asyncio
async def test_camp_book_public_package_does_not_call_product_details(
    async_client, test_db_session, monkeypatch
):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _ensure_assessment_package(test_db_session)

    existing_diag = await test_db_session.get(DiagnosticPackage, 81)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=81,
                reference_id="REF81",
                package_name="Public Healthians Camp",
                diagnostic_provider="healthians",
                external_package_code="2002",
                created_by_user_id=None,
                status="active",
                bookings_count=0,
            )
        )
    else:
        existing_diag.diagnostic_provider = "healthians"
        existing_diag.external_package_code = "2002"
        existing_diag.created_by_user_id = None

    await seed_employee(test_db_session, employee_id=681, role="admin", commit=False)

    existing_eng = await test_db_session.get(Engagement, 7181)
    if existing_eng is None:
        test_db_session.add(
            Engagement(
                engagement_id=7181,
                engagement_name="Camp Deal Public",
                engagement_code="CAMP7181",
                engagement_type=None,
                assessment_package_id=1,
                diagnostic_package_id=81,
                external_camp_id=3081,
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
        existing_eng.diagnostic_package_id = 81
        existing_eng.external_camp_id = 3081
        existing_eng.status = "running"

    test_db_session.add(
        User(
            user_id=93181,
            age=35,
            phone="9318100000",
            email="deal.public@example.com",
            status="active",
            first_name="Deal",
            last_name="Public",
            gender="male",
            relationship="self",
        )
    )
    await test_db_session.flush()
    await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=96181,
        engagement_id=7181,
        user_id=93181,
        collection_date=date.today(),
        collection_time=time(10, 0),
    )
    await test_db_session.commit()

    mock_create = AsyncMock(
        return_value={"status": True, "message": "ok", "booking_id": "BK-PUBLIC", "lead_id": 1}
    )
    mock_product = AsyncMock()

    with (
        patch(
            "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
            AsyncMock(return_value={"status": True, "data": {"zone_id": 42}}),
        ),
        patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create,
        ),
        patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_product_details",
            mock_product,
        ),
    ):
        response = await async_client.post(
            "/engagements/7181/console/participants/93181/book",
            json={"barcode": "BC9181"},
            headers=employee_auth_header(681),
        )

    assert response.status_code == 200
    assert mock_create.await_args.args[1]["package"] == [{"deal_id": ["package_2002"]}]
    mock_product.assert_not_awaited()


@pytest.mark.asyncio
async def test_camp_book_custom_package_mixes_deal_ids(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _ensure_assessment_package(test_db_session)
    await seed_employee(test_db_session, employee_id=682, role="admin", commit=False)

    owner = User(
        user_id=93182,
        age=40,
        phone="9318200000",
        email="owner.custom@example.com",
        status="active",
        first_name="Owner",
        last_name="Custom",
        gender="male",
        relationship="self",
    )
    participant = User(
        user_id=93183,
        age=32,
        phone="9318300000",
        email="deal.custom@example.com",
        status="active",
        first_name="Deal",
        last_name="Custom",
        gender="female",
        relationship="self",
    )
    test_db_session.add_all([owner, participant])
    await test_db_session.flush()

    pkg = await _add_custom_healthians_package(
        test_db_session,
        package_id=82,
        created_by_user_id=93182,
        external_package_code="119",
    )
    await _assign_group_with_tests(
        test_db_session,
        package=pkg,
        group_key="custom_profile_g",
        external_test_group_code="571",
        tests=[
            HealthParameter(test_name="Covered", parameter_type="test", healthians_parameter_key="10"),
            HealthParameter(test_name="InProfile", parameter_type="test", healthians_parameter_key="20"),
            HealthParameter(test_name="Extra", parameter_type="test", healthians_parameter_key="625"),
        ],
    )

    test_db_session.add(
        Engagement(
            engagement_id=7182,
            engagement_name="Camp Deal Custom",
            engagement_code="CAMP7182",
            engagement_type=None,
            assessment_package_id=1,
            diagnostic_package_id=82,
            external_camp_id=3082,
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
    await test_db_session.flush()
    await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=96182,
        engagement_id=7182,
        user_id=93183,
        collection_date=date.today(),
        collection_time=time(10, 0),
    )
    await test_db_session.commit()

    mock_create = AsyncMock(
        return_value={"status": True, "message": "ok", "booking_id": "BK-CUSTOM", "lead_id": 2}
    )

    async def _product(_token, deal_type_id, *, deal_type="package"):
        if deal_type == "package":
            return {"name": "Pkg", "constituents": [{"id": "10", "name": "Covered"}]}
        return {"name": "Profile", "constituents": [{"id": "20", "name": "InProfile"}]}

    with (
        patch(
            "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
            AsyncMock(return_value={"status": True, "data": {"zone_id": 42}}),
        ),
        patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create,
        ),
        patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_product_details",
            AsyncMock(side_effect=_product),
        ),
        patch(
            "modules.diagnostics.healthians.client.clear_product_details_cache",
        ),
    ):
        from modules.diagnostics.healthians.client import clear_product_details_cache

        clear_product_details_cache()
        response = await async_client.post(
            "/engagements/7182/console/participants/93183/book",
            json={"barcode": "BC9182"},
            headers=employee_auth_header(682),
        )
        clear_product_details_cache()

    assert response.status_code == 200, response.text
    payload = mock_create.await_args.args[1]
    assert payload["package"] == [
        {"deal_id": ["package_119", "profile_571", "parameter_625"]}
    ]


@pytest.mark.asyncio
async def test_camp_book_custom_package_without_package_code(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "HEALTHIANS_CHECKSUM_KEY", "test-checksum-key")
    await _ensure_assessment_package(test_db_session)
    await seed_employee(test_db_session, employee_id=683, role="admin", commit=False)

    owner = User(
        user_id=93184,
        age=40,
        phone="9318400000",
        status="active",
        first_name="Owner",
        last_name="NoPkg",
        gender="male",
    )
    participant = User(
        user_id=93185,
        age=28,
        phone="9318500000",
        status="active",
        first_name="Deal",
        last_name="NoPkg",
        gender="male",
        relationship="self",
    )
    test_db_session.add_all([owner, participant])
    await test_db_session.flush()

    pkg = await _add_custom_healthians_package(
        test_db_session,
        package_id=83,
        created_by_user_id=93184,
        external_package_code=None,
    )
    await _assign_group_with_tests(
        test_db_session,
        package=pkg,
        group_key="nopkg_profile",
        external_test_group_code="1",
        tests=[
            HealthParameter(test_name="P1", parameter_type="test", healthians_parameter_key="10"),
            HealthParameter(test_name="P2", parameter_type="test", healthians_parameter_key="20"),
        ],
    )
    await _assign_group_with_tests(
        test_db_session,
        package=pkg,
        group_key="nopkg_params",
        external_test_group_code=None,
        tests=[
            HealthParameter(test_name="Solo", parameter_type="test", healthians_parameter_key="625"),
        ],
    )

    test_db_session.add(
        Engagement(
            engagement_id=7183,
            engagement_name="Camp Deal NoPkg",
            engagement_code="CAMP7183",
            engagement_type=None,
            assessment_package_id=1,
            diagnostic_package_id=83,
            external_camp_id=3083,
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
    await test_db_session.flush()
    await upsert_camp_participant_with_schedule(
        test_db_session,
        engagement_participant_id=96183,
        engagement_id=7183,
        user_id=93185,
        collection_date=date.today(),
        collection_time=time(10, 0),
    )
    await test_db_session.commit()

    mock_create = AsyncMock(
        return_value={"status": True, "message": "ok", "booking_id": "BK-NOPKG", "lead_id": 3}
    )

    with (
        patch(
            "modules.engagements.console.service.healthians_client.check_serviceability_by_location_v2",
            AsyncMock(return_value={"status": True, "data": {"zone_id": 42}}),
        ),
        patch(
            "modules.engagements.console.service.healthians_client.create_booking_v3",
            mock_create,
        ),
        patch(
            "modules.engagements.console.service.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_access_token",
            AsyncMock(return_value="token"),
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_product_details",
            AsyncMock(
                return_value={"name": "Profile", "constituents": [{"id": "10", "name": "P1"}]}
            ),
        ),
    ):
        from modules.diagnostics.healthians.client import clear_product_details_cache

        clear_product_details_cache()
        response = await async_client.post(
            "/engagements/7183/console/participants/93185/book",
            json={"barcode": "BC9183"},
            headers=employee_auth_header(683),
        )
        clear_product_details_cache()

    assert response.status_code == 200, response.text
    deal_ids = mock_create.await_args.args[1]["package"][0]["deal_id"]
    assert deal_ids == ["profile_1", "parameter_20", "parameter_625"]
    assert "package_0" not in deal_ids


@pytest.mark.asyncio
async def test_home_slots_custom_package_sends_mixed_deal_ids(async_client, test_db_session):
    from modules.engagements.models import BloodCollectionType, Engagement, EngagementParticipant
    from modules.engagements.participant_location import copy_engagement_location_to_participant
    from tests.helpers.auth import user_auth_header

    owner = User(
        user_id=93186,
        age=40,
        phone="9318600000",
        status="active",
        first_name="Owner",
        last_name="Slots",
        gender="male",
    )
    member = User(
        user_id=93187,
        age=30,
        phone="9318700000",
        status="active",
        first_name="Slot",
        last_name="Custom",
        gender="male",
        city="Mumbai",
        parent_id=None,
    )
    test_db_session.add_all([owner, member])
    await test_db_session.flush()

    pkg = await _add_custom_healthians_package(
        test_db_session,
        package_id=84,
        created_by_user_id=93186,
        external_package_code="119",
    )
    await _assign_group_with_tests(
        test_db_session,
        package=pkg,
        group_key="slots_custom_g",
        external_test_group_code=None,
        tests=[
            HealthParameter(test_name="Covered", parameter_type="test", healthians_parameter_key="10"),
            HealthParameter(test_name="Extra", parameter_type="test", healthians_parameter_key="625"),
        ],
    )

    engagement = Engagement(
        engagement_id=7184,
        engagement_name="HC Deal Custom",
        engagement_code="HC7184",
        diagnostic_package_id=84,
        city="Mumbai",
        address="Flat 1, Block A, Near Park, Mumbai - 400001",
        sub_locality="Block A",
        pincode="400001",
        latitude=19.0760,
        longitude=72.8777,
        healthians_zone_id="440",
        slot_duration=20,
        status="draft",
        blood_collection_type=BloodCollectionType.home_collection,
    )
    test_db_session.add(engagement)
    participant = EngagementParticipant(
        engagement_id=7184,
        user_id=93187,
        booked_by_user_id=93187,
    )
    test_db_session.add(participant)
    await test_db_session.flush()
    copy_engagement_location_to_participant(participant, engagement)
    test_db_session.add(participant)
    await test_db_session.commit()

    mock_slots = AsyncMock(
        return_value={
            "status": True,
            "data": [
                {
                    "end_time": "07:00:00",
                    "slot_date": "2026-07-15",
                    "slot_time": "06:00:00",
                    "stm_id": "45418464",
                }
            ],
        }
    )

    async def _product(_token, deal_type_id, *, deal_type="package"):
        return {"name": "Pkg", "constituents": [{"id": "10", "name": "Covered"}]}

    with (
        patch("modules.bookings.service.healthians_client.get_access_token", AsyncMock(return_value="tok")),
        patch("modules.bookings.service.healthians_client.get_slots_by_location", mock_slots),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_access_token",
            AsyncMock(return_value="tok"),
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_product_details",
            AsyncMock(side_effect=_product),
        ),
    ):
        from modules.diagnostics.healthians.client import clear_product_details_cache

        clear_product_details_cache()
        response = await async_client.post(
            "/book/available-slots",
            headers=user_auth_header(93187),
            json={
                "members": [
                    {
                        "user_id": 93187,
                        "engagement_id": 7184,
                        "blood_collection_date": "2026-07-15",
                    }
                ]
            },
        )
        clear_product_details_cache()

    assert response.status_code == 200, response.text
    member_resp = response.json()["data"]["members"][0]
    assert member_resp["status"] == "success"
    slots_payload = mock_slots.await_args.args[1]
    assert slots_payload["package"] == [{"deal_id": ["package_119", "parameter_625"]}]
