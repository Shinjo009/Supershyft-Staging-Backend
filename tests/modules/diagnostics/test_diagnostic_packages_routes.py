"""Route tests for diagnostic package create/update auth."""

from __future__ import annotations

import pytest

from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageGroup,
    DiagnosticPackageTestGroup,
    DiagnosticTestGroup,
    DiagnosticTestGroupTest,
    HealthParameter,
)
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee, user_auth_header


async def _add_package_with_group(session, **fields) -> DiagnosticPackage:
    group = DiagnosticPackageGroup()
    session.add(group)
    await session.flush()
    pkg = DiagnosticPackage(package_group_id=group.package_group_id, **fields)
    session.add(pkg)
    await session.commit()
    await session.refresh(pkg)
    return pkg


@pytest.mark.asyncio
async def test_employee_can_update_diagnostic_package(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=901, role="admin")
    pkg = DiagnosticPackage(package_name="Core+", status="active", package_for="public")
    test_db_session.add(pkg)
    await test_db_session.commit()
    await test_db_session.refresh(pkg)

    response = await async_client.put(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}",
        headers=employee_auth_header(901),
        json={"package_name": "Core Updated", "minimum_price": 500.0},
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["package_name"] == "Core Updated"
    assert body["min_price"] == 500.0


@pytest.mark.asyncio
async def test_user_cannot_update_public_diagnostic_package(async_client, test_db_session):
    test_db_session.add(User(user_id=8101, phone="8101000000", age=30, status="active"))
    pkg = DiagnosticPackage(
        package_name="Public Pkg",
        status="active",
        package_for="public",
        created_by_user_id=None,
    )
    test_db_session.add(pkg)
    await test_db_session.commit()
    await test_db_session.refresh(pkg)

    response = await async_client.put(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}",
        headers=user_auth_header(8101),
        json={"package_name": "Hacked"},
    )
    assert response.status_code == 403
    assert response.json()["error_code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_link_packages_same_group_and_list_peers(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=902, role="admin")
    healthians = await _add_package_with_group(
        test_db_session,
        package_name="Supershyft Core",
        diagnostic_provider="healthians",
        status="active",
        package_for="public",
    )

    create_resp = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(902),
        json={
            "package_name": "Supershyft Core",
            "diagnostic_provider": "orange_health",
            "package_for": "public",
            "same_as_package_id": healthians.diagnostic_package_id,
        },
    )
    assert create_resp.status_code in (200, 201)
    orange_id = create_resp.json()["data"]["diagnostic_package_id"]

    orange_detail = await async_client.get(f"/diagnostic-packages/{orange_id}")
    assert orange_detail.status_code == 200
    peers = orange_detail.json()["data"]["same_packages"]
    assert len(peers) == 1
    assert peers[0]["diagnostic_package_id"] == healthians.diagnostic_package_id

    healthians_detail = await async_client.get(
        f"/diagnostic-packages/{healthians.diagnostic_package_id}"
    )
    assert healthians_detail.status_code == 200
    healthians_peers = healthians_detail.json()["data"]["same_packages"]
    assert len(healthians_peers) == 1
    assert healthians_peers[0]["diagnostic_package_id"] == orange_id

    list_resp = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(902),
        params={"include_inactive": True, "type": "public_package"},
    )
    assert list_resp.status_code == 200
    rows = {row["diagnostic_package_id"]: row for row in list_resp.json()["data"]}
    assert orange_id in rows
    assert healthians.diagnostic_package_id in rows
    assert "same_packages" not in rows[orange_id]


@pytest.mark.asyncio
async def test_same_provider_in_group_rejected(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=903, role="admin")
    first = await _add_package_with_group(
        test_db_session,
        package_name="Core A",
        diagnostic_provider="healthians",
        status="active",
        package_for="public",
    )

    link_resp = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(903),
        json={
            "package_name": "Core B",
            "diagnostic_provider": "orange_health",
            "package_for": "public",
            "same_as_package_id": first.diagnostic_package_id,
        },
    )
    assert link_resp.status_code in (200, 201)
    linked_id = link_resp.json()["data"]["diagnostic_package_id"]

    conflict_resp = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(903),
        json={
            "package_name": "Core C",
            "diagnostic_provider": "healthians",
            "package_for": "public",
            "same_as_package_id": linked_id,
        },
    )
    assert conflict_resp.status_code == 400
    assert conflict_resp.json()["error_code"] == "DIAGNOSTIC_PACKAGE_PROVIDER_CONFLICT"


@pytest.mark.asyncio
async def test_package_name_plus_and_about_text_multiline(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=904, role="admin")
    pkg = await _add_package_with_group(
        test_db_session,
        package_name="Basic",
        status="active",
        package_for="public",
    )

    response = await async_client.put(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}",
        headers=employee_auth_header(904),
        json={
            "package_name": "Core+",
            "about_text": "Line one\nLine two\x07",
        },
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["package_name"] == "Core+"
    assert "Line one\nLine two" in body["about_text"]
    assert "\x07" not in body["about_text"]


async def _assign_tests(session, package: DiagnosticPackage, tests: list[HealthParameter], group_key: str) -> None:
    group = DiagnosticTestGroup(group_name=group_key, group_key=group_key)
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
    await session.commit()


@pytest.mark.asyncio
async def test_list_packages_reports_unmapped_provider_test_ids(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=905, role="admin")
    healthians = await _add_package_with_group(
        test_db_session,
        package_name="Mapped Partial",
        diagnostic_provider="healthians",
        status="active",
        package_for="public",
        is_default_for_group=True,
    )
    await _assign_tests(
        test_db_session,
        healthians,
        [
            HealthParameter(
                test_name="Haemoglobin",
                parameter_type="test",
                healthians_parameter_key="135",
            ),
            HealthParameter(
                test_name="Albumin",
                parameter_type="test",
                healthians_parameter_key="  ",
                orangehealth_parameter_key="oh-albumin",
            ),
        ],
        "partial-healthians",
    )

    orange = await _add_package_with_group(
        test_db_session,
        package_name="Orange Partial",
        diagnostic_provider="orange_health",
        status="active",
        package_for="public",
        is_default_for_group=True,
    )
    await _assign_tests(
        test_db_session,
        orange,
        [
            HealthParameter(
                test_name="Glucose",
                parameter_type="test",
                healthians_parameter_key="999",
            ),
            HealthParameter(
                test_name="Creatinine",
                parameter_type="test",
                orangehealth_parameter_key="oh-creatinine",
            ),
        ],
        "partial-orange",
    )

    empty = await _add_package_with_group(
        test_db_session,
        package_name="No Tests",
        diagnostic_provider="healthians",
        status="active",
        package_for="public",
        is_default_for_group=True,
    )

    list_resp = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(905),
        params={"include_inactive": True, "type": "public_package"},
    )
    assert list_resp.status_code == 200
    rows = {row["diagnostic_package_id"]: row for row in list_resp.json()["data"]}

    healthians_row = rows[healthians.diagnostic_package_id]
    assert healthians_row["no_of_tests"] == 2
    assert "unmapped_test_count" not in healthians_row

    orange_row = rows[orange.diagnostic_package_id]
    assert orange_row["no_of_tests"] == 2
    assert "unmapped_test_count" not in orange_row

    empty_row = rows[empty.diagnostic_package_id]
    assert empty_row["no_of_tests"] == 0
    assert "unmapped_test_count" not in empty_row

    groups_resp = await async_client.get(
        "/diagnostic-packages/groups",
        headers=employee_auth_header(905),
        params={"include_inactive": True, "type": "public_package"},
    )
    assert groups_resp.status_code == 200
    group_rows = {row["diagnostic_package_id"]: row for row in groups_resp.json()["data"]}
    assert group_rows[healthians.diagnostic_package_id]["has_unmapped_tests"] is True
    assert group_rows[orange.diagnostic_package_id]["has_unmapped_tests"] is True
    assert group_rows[empty.diagnostic_package_id]["has_unmapped_tests"] is False


@pytest.mark.asyncio
async def test_package_screening_flags_or_across_assigned_groups(async_client, test_db_session):
    pkg = DiagnosticPackage(package_name="Screening Pkg", status="active", package_for="public")
    allergy_group = DiagnosticTestGroup(
        group_name="Allergy",
        group_key="screening_allergy",
        has_allergy_screening=True,
        has_cancer_screening=False,
    )
    cancer_group = DiagnosticTestGroup(
        group_name="Cancer",
        group_key="screening_cancer",
        has_allergy_screening=False,
        has_cancer_screening=True,
    )
    test_db_session.add_all([pkg, allergy_group, cancer_group])
    await test_db_session.flush()
    test_db_session.add_all(
        [
            DiagnosticPackageTestGroup(
                diagnostic_package_id=pkg.diagnostic_package_id,
                group_id=allergy_group.group_id,
                display_order=1,
            ),
            DiagnosticPackageTestGroup(
                diagnostic_package_id=pkg.diagnostic_package_id,
                group_id=cancer_group.group_id,
                display_order=2,
            ),
        ]
    )
    await test_db_session.commit()
    await test_db_session.refresh(pkg)

    list_resp = await async_client.get("/diagnostic-packages")
    assert list_resp.status_code == 200
    row = next(r for r in list_resp.json()["data"] if r["diagnostic_package_id"] == pkg.diagnostic_package_id)
    assert row["has_allergy_screening"] is True
    assert row["has_cancer_screening"] is True

    detail_resp = await async_client.get(f"/diagnostic-packages/{pkg.diagnostic_package_id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()["data"]
    assert detail["has_allergy_screening"] is True
    assert detail["has_cancer_screening"] is True


@pytest.mark.asyncio
async def test_paginated_list_diagnostic_packages(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=906, role="admin")
    for index in range(12):
        test_db_session.add(
            DiagnosticPackage(
                package_name=f"Paged Package {index}",
                status="active",
                package_for="public",
            )
        )
    await test_db_session.commit()

    unpaged = await async_client.get(
        "/diagnostic-packages",
        params={"include_inactive": True, "type": "public_package"},
        headers=employee_auth_header(906),
    )
    assert unpaged.status_code == 200
    assert "meta" not in unpaged.json() or unpaged.json().get("meta") in ({}, None) or unpaged.json()["meta"] == {}

    paged = await async_client.get(
        "/diagnostic-packages",
        params={"include_inactive": True, "type": "public_package", "page": 1, "limit": 10},
        headers=employee_auth_header(906),
    )
    assert paged.status_code == 200
    body = paged.json()
    assert len(body["data"]) == 10
    assert body["meta"]["page"] == 1
    assert body["meta"]["limit"] == 10
    assert body["meta"]["total"] >= 12
    assert "filter_options" in body["meta"]


@pytest.mark.asyncio
async def test_list_packages_matches_legacy_healthians_casing(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=907, role="admin")
    modern = await _add_package_with_group(
        test_db_session,
        package_name="Modern Healthians Pkg",
        diagnostic_provider="healthians",
        status="active",
        package_for="public",
    )
    legacy = await _add_package_with_group(
        test_db_session,
        package_name="Legacy Healthians Pkg",
        diagnostic_provider="Healthians",
        status="active",
        package_for="public",
    )
    orange = await _add_package_with_group(
        test_db_session,
        package_name="Orange Pkg",
        diagnostic_provider="orange_health",
        status="active",
        package_for="public",
    )

    response = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(907),
        params={
            "diagnostic_provider": "Healthians",
            "include_inactive": True,
            "type": "public_package",
        },
    )
    assert response.status_code == 200
    ids = {row["diagnostic_package_id"] for row in response.json()["data"]}
    assert modern.diagnostic_package_id in ids
    assert legacy.diagnostic_package_id in ids
    assert orange.diagnostic_package_id not in ids
