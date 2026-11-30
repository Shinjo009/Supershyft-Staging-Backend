"""Employee create custom package for a user (owner_user_id)."""

from __future__ import annotations

import pytest

from modules.diagnostics.models import DiagnosticPackage, DiagnosticPackageGroup
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee, user_auth_header


@pytest.mark.asyncio
async def test_employee_custom_create_with_owner_user_id(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=11001, role="admin")
    test_db_session.add(User(user_id=22001, phone="2200100000", age=30, status="active"))
    await test_db_session.commit()

    response = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(11001),
        json={
            "package_name": "Nigel Custom",
            "package_for": "public",
            "custom": True,
            "owner_user_id": 22001,
        },
    )
    assert response.status_code in (200, 201)
    body = response.json()["data"]
    assert body["created_by_user_id"] == 22001

    scope_resp = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(11001),
        params={"include_inactive": True, "package_scope": "custom", "page": 1, "limit": 50},
    )
    assert scope_resp.status_code == 200
    ids = {row["diagnostic_package_id"] for row in scope_resp.json()["data"]}
    assert body["diagnostic_package_id"] in ids

    default_resp = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(11001),
        params={"include_inactive": True, "type": "public_package"},
    )
    assert default_resp.status_code == 200
    default_ids = {row["diagnostic_package_id"] for row in default_resp.json()["data"]}
    assert body["diagnostic_package_id"] not in default_ids


@pytest.mark.asyncio
async def test_employee_custom_without_owner_rejected(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=11002, role="admin")

    response = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(11002),
        json={"package_name": "Broken Custom", "custom": True},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_employee_public_with_owner_user_id_rejected(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=11003, role="admin")
    test_db_session.add(User(user_id=22003, phone="2200300000", age=30, status="active"))
    await test_db_session.commit()

    response = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(11003),
        json={
            "package_name": "Conflict",
            "custom": False,
            "owner_user_id": 22003,
        },
    )
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_employee_public_create_regression(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=11004, role="admin")

    response = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(11004),
        json={"package_name": "Staff Public", "package_for": "public"},
    )
    assert response.status_code in (200, 201)
    assert response.json()["data"]["created_by_user_id"] is None


@pytest.mark.asyncio
async def test_employee_owner_user_not_found(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=11005, role="admin")

    response = await async_client.post(
        "/diagnostic-packages",
        headers=employee_auth_header(11005),
        json={"package_name": "Ghost Owner", "custom": True, "owner_user_id": 99999999},
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_user_custom_create_regression(async_client, test_db_session):
    test_db_session.add(User(user_id=22006, phone="2200600000", age=30, status="active"))
    await test_db_session.commit()

    response = await async_client.post(
        "/diagnostic-packages",
        headers=user_auth_header(22006),
        json={"package_name": "My Custom", "custom": True},
    )
    assert response.status_code in (200, 201)
    assert response.json()["data"]["created_by_user_id"] == 22006


@pytest.mark.asyncio
async def test_user_cannot_send_owner_user_id(async_client, test_db_session):
    test_db_session.add_all(
        [
            User(user_id=22007, phone="2200700000", age=30, status="active"),
            User(user_id=22008, phone="2200800000", age=30, status="active"),
        ]
    )
    await test_db_session.commit()

    response = await async_client.post(
        "/diagnostic-packages",
        headers=user_auth_header(22007),
        json={"package_name": "Hijack", "custom": True, "owner_user_id": 22008},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_employee_assign_groups_on_user_owned_package(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=11006, role="admin")
    test_db_session.add(User(user_id=22009, phone="2200900000", age=30, status="active"))
    group = DiagnosticPackageGroup()
    test_db_session.add(group)
    await test_db_session.flush()
    pkg = DiagnosticPackage(
        package_group_id=group.package_group_id,
        package_name="Owned Custom",
        status="active",
        package_for="public",
        created_by_user_id=22009,
        is_default_for_group=True,
    )
    test_db_session.add(pkg)
    await test_db_session.commit()
    await test_db_session.refresh(pkg)

    from modules.diagnostics.models import DiagnosticTestGroup

    tg = DiagnosticTestGroup(group_name="G1", group_key="emp_custom_g1", package_for="package")
    test_db_session.add(tg)
    await test_db_session.commit()
    await test_db_session.refresh(tg)

    assign_resp = await async_client.post(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}/test-groups",
        headers=employee_auth_header(11006),
        json={"group_ids": [tg.group_id]},
    )
    assert assign_resp.status_code in (200, 201)