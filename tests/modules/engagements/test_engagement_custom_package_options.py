"""Custom diagnostic packages on B2C single-participant engagements."""

from __future__ import annotations

from datetime import date

import pytest

from modules.diagnostics.models import DiagnosticPackage, DiagnosticPackageGroup
from modules.engagements.models import Engagement, EngagementParticipant
from modules.engagements.repository import EngagementsRepository
from modules.engagements.service import EngagementsService
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee
from tests.modules.engagements.test_engagements_routes import (
    _engagement_type_id,
    _seed_assessment_package,
    _seed_diagnostic_package,
    _seed_employee,
)


async def _add_custom_package(session, *, owner_id: int, name: str = "User Custom") -> DiagnosticPackage:
    group = DiagnosticPackageGroup()
    session.add(group)
    await session.flush()
    pkg = DiagnosticPackage(
        package_group_id=group.package_group_id,
        package_name=name,
        status="active",
        package_for="public",
        created_by_user_id=owner_id,
        is_default_for_group=True,
        diagnostic_provider="healthians",
        external_package_code="88001",
    )
    session.add(pkg)
    await session.commit()
    await session.refresh(pkg)
    return pkg


async def _b2c_engagement(
    session,
    *,
    engagement_id: int,
    code: str,
    diagnostic_package_id: int = 1,
    org_id: int | None = None,
) -> Engagement:
    await _seed_assessment_package(session, package_id=1, package_code="PKG1")
    await _seed_diagnostic_package(session, diagnostic_package_id=1)
    type_id = await _engagement_type_id(session, "bio_ai")
    eng = Engagement(
        engagement_id=engagement_id,
        engagement_name=f"Eng {code}",
        engagement_code=code,
        engagement_type=type_id,
        assessment_package_id=1,
        diagnostic_package_id=diagnostic_package_id,
        city="Mumbai",
        slot_duration=20,
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 2),
        status="running",
        organization_id=org_id,
    )
    session.add(eng)
    await session.commit()
    await session.refresh(eng)
    return eng


@pytest.mark.asyncio
async def test_custom_package_options_b2c_one_participant_owner(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=12001, role="admin")
    test_db_session.add(User(user_id=42001, phone="4200100000", age=30, status="active"))
    custom = await _add_custom_package(test_db_session, owner_id=42001)
    eng = await _b2c_engagement(test_db_session, engagement_id=120001, code="CPOPT1")
    test_db_session.add(
        EngagementParticipant(
            engagement_id=eng.engagement_id,
            user_id=42001,
            booked_by_user_id=42001,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        f"/engagements/{eng.engagement_id}/custom-package-options",
        headers=employee_auth_header(12001),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["eligible"] is True
    ids = {row["diagnostic_package_id"] for row in body["groups"]}
    assert custom.diagnostic_package_id in ids


@pytest.mark.asyncio
async def test_custom_package_options_sub_profile_parent_owner(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=12002, role="admin")
    test_db_session.add_all(
        [
            User(user_id=42002, phone="4200200000", age=30, status="active"),
            User(user_id=42003, phone="4200300000", age=20, status="active", parent_id=42002),
        ]
    )
    await test_db_session.commit()
    custom = await _add_custom_package(test_db_session, owner_id=42002, name="Parent Custom")
    eng = await _b2c_engagement(test_db_session, engagement_id=120002, code="CPOPT2")
    test_db_session.add(
        EngagementParticipant(
            engagement_id=eng.engagement_id,
            user_id=42003,
            booked_by_user_id=42003,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        f"/engagements/{eng.engagement_id}/custom-package-options",
        headers=employee_auth_header(12002),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["eligible"] is True
    ids = {row["diagnostic_package_id"] for row in body["groups"]}
    assert custom.diagnostic_package_id in ids


@pytest.mark.asyncio
async def test_custom_package_options_org_not_eligible(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=12003, role="admin")
    from tests.modules.engagements.test_engagements_routes import _seed_organization

    await _seed_organization(test_db_session, organization_id=501, name="Org")
    test_db_session.add(User(user_id=42004, phone="4200400000", age=30, status="active"))
    await _add_custom_package(test_db_session, owner_id=42004)
    eng = await _b2c_engagement(
        test_db_session, engagement_id=120003, code="CPOPT3", org_id=501
    )
    test_db_session.add(
        EngagementParticipant(engagement_id=eng.engagement_id, user_id=42004, booked_by_user_id=42004)
    )
    await test_db_session.commit()

    response = await async_client.get(
        f"/engagements/{eng.engagement_id}/custom-package-options",
        headers=employee_auth_header(12003),
    )
    assert response.status_code == 200
    assert response.json()["data"]["eligible"] is False


@pytest.mark.asyncio
async def test_update_to_custom_package_allowed(async_client, test_db_session):
    await _seed_employee(test_db_session, employee_id=12004)
    type_id = await _engagement_type_id(test_db_session, "bio_ai")
    test_db_session.add(User(user_id=42005, phone="4200500000", age=30, status="active"))
    custom = await _add_custom_package(test_db_session, owner_id=42005)
    eng = await _b2c_engagement(test_db_session, engagement_id=120004, code="CPPUT1")
    test_db_session.add(
        EngagementParticipant(engagement_id=eng.engagement_id, user_id=42005, booked_by_user_id=42005)
    )
    await test_db_session.commit()

    payload = {
        "engagement_name": eng.engagement_name,
        "engagement_code": eng.engagement_code,
        "organization_id": None,
        "engagement_type": type_id,
        "assessment_package_id": 1,
        "diagnostic_package_id": custom.diagnostic_package_id,
        "city": "Mumbai",
        "slot_duration": 20,
        "start_date": "2026-03-01",
        "end_date": "2026-03-02",
    }
    response = await async_client.put(
        f"/engagements/{eng.engagement_id}",
        headers=employee_auth_header(12004),
        json=payload,
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_update_to_other_users_custom_rejected(async_client, test_db_session):
    await _seed_employee(test_db_session, employee_id=12005)
    type_id = await _engagement_type_id(test_db_session, "bio_ai")
    test_db_session.add_all(
        [
            User(user_id=42006, phone="4200600000", age=30, status="active"),
            User(user_id=42007, phone="4200700000", age=30, status="active"),
        ]
    )
    await test_db_session.commit()
    custom = await _add_custom_package(test_db_session, owner_id=42007)
    eng = await _b2c_engagement(test_db_session, engagement_id=120005, code="CPPUT2")
    test_db_session.add(
        EngagementParticipant(engagement_id=eng.engagement_id, user_id=42006, booked_by_user_id=42006)
    )
    await test_db_session.commit()

    payload = {
        "engagement_name": eng.engagement_name,
        "engagement_code": eng.engagement_code,
        "organization_id": None,
        "engagement_type": type_id,
        "assessment_package_id": 1,
        "diagnostic_package_id": custom.diagnostic_package_id,
        "city": "Mumbai",
        "slot_duration": 20,
        "start_date": "2026-03-01",
        "end_date": "2026-03-02",
    }
    response = await async_client.put(
        f"/engagements/{eng.engagement_id}",
        headers=employee_auth_header(12005),
        json=payload,
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "CUSTOM_PACKAGE_NOT_ALLOWED_FOR_ENGAGEMENT"


@pytest.mark.asyncio
async def test_update_unchanged_custom_package_regression(async_client, test_db_session):
    await _seed_employee(test_db_session, employee_id=12006)
    type_id = await _engagement_type_id(test_db_session, "bio_ai")
    test_db_session.add(User(user_id=42008, phone="4200800000", age=30, status="active"))
    custom = await _add_custom_package(test_db_session, owner_id=42008)
    eng = await _b2c_engagement(
        test_db_session,
        engagement_id=120006,
        code="CPPUT3",
        diagnostic_package_id=custom.diagnostic_package_id,
    )
    test_db_session.add(
        EngagementParticipant(engagement_id=eng.engagement_id, user_id=42008, booked_by_user_id=42008)
    )
    await test_db_session.commit()

    payload = {
        "engagement_name": "Renamed only",
        "engagement_code": eng.engagement_code,
        "organization_id": None,
        "engagement_type": type_id,
        "assessment_package_id": 1,
        "diagnostic_package_id": custom.diagnostic_package_id,
        "city": "Mumbai",
        "slot_duration": 20,
        "start_date": "2026-03-01",
        "end_date": "2026-03-02",
    }
    response = await async_client.put(
        f"/engagements/{eng.engagement_id}",
        headers=employee_auth_header(12006),
        json=payload,
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_enroll_blocks_second_participant_on_custom_package(test_db_session):
    await _seed_assessment_package(test_db_session, package_id=1, package_code="PKG1")
    test_db_session.add_all(
        [
            User(user_id=42009, phone="4200900000", age=30, status="active"),
            User(user_id=42010, phone="4201000000", age=30, status="active"),
        ]
    )
    custom = await _add_custom_package(test_db_session, owner_id=42009)
    eng = await _b2c_engagement(
        test_db_session,
        engagement_id=120007,
        code="CPENR1",
        diagnostic_package_id=custom.diagnostic_package_id,
    )
    test_db_session.add(
        EngagementParticipant(engagement_id=eng.engagement_id, user_id=42009, booked_by_user_id=42009)
    )
    await test_db_session.commit()

    service = EngagementsService(EngagementsRepository())
    engagement = await service.get_by_code(test_db_session, "CPENR1")
    with pytest.raises(Exception) as exc_info:
        await service.enroll_user_in_engagement(
            test_db_session,
            engagement=engagement,
            user_id=42010,
            engagement_date=date(2026, 3, 1),
            slot_start_time=None,
        )
    from core.exceptions import AppError

    assert isinstance(exc_info.value, AppError)
    assert exc_info.value.error_code == "CUSTOM_PACKAGE_ENGAGEMENT_SINGLE_PARTICIPANT"


@pytest.mark.asyncio
async def test_enroll_same_user_still_already_enrolled(test_db_session):
    await _seed_assessment_package(test_db_session, package_id=1, package_code="PKG1")
    test_db_session.add(User(user_id=42011, phone="4201100000", age=30, status="active"))
    custom = await _add_custom_package(test_db_session, owner_id=42011)
    eng = await _b2c_engagement(
        test_db_session,
        engagement_id=120008,
        code="CPENR2",
        diagnostic_package_id=custom.diagnostic_package_id,
    )
    test_db_session.add(
        EngagementParticipant(engagement_id=eng.engagement_id, user_id=42011, booked_by_user_id=42011)
    )
    await test_db_session.commit()

    service = EngagementsService(EngagementsRepository())
    engagement = await service.get_by_code(test_db_session, "CPENR2")
    with pytest.raises(Exception) as exc_info:
        await service.enroll_user_in_engagement(
            test_db_session,
            engagement=engagement,
            user_id=42011,
            engagement_date=date(2026, 3, 1),
            slot_start_time=None,
        )
    from core.exceptions import AppError

    assert isinstance(exc_info.value, AppError)
    assert exc_info.value.error_code == "ALREADY_ENROLLED"


@pytest.mark.asyncio
async def test_custom_options_requires_employee(async_client, test_db_session):
    eng = await _b2c_engagement(test_db_session, engagement_id=120009, code="CPAUTH1")
    response = await async_client.get(f"/engagements/{eng.engagement_id}/custom-package-options")
    assert response.status_code in (401, 403)