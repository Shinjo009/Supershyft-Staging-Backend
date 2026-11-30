"""Custom package visibility and booking access."""

from __future__ import annotations

import pytest

from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageGroup,
)
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee, user_auth_header


async def _custom_pkg(session, *, owner_id: int, name: str = "Custom") -> DiagnosticPackage:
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
    )
    session.add(pkg)
    await session.commit()
    await session.refresh(pkg)
    return pkg


async def _public_pkg(session, *, name: str = "Public") -> DiagnosticPackage:
    group = DiagnosticPackageGroup()
    session.add(group)
    await session.flush()
    pkg = DiagnosticPackage(
        package_group_id=group.package_group_id,
        package_name=name,
        status="active",
        package_for="public",
        created_by_user_id=None,
        is_default_for_group=True,
    )
    session.add(pkg)
    await session.commit()
    await session.refresh(pkg)
    return pkg


@pytest.mark.asyncio
async def test_custom_detail_hidden_without_login(async_client, test_db_session):
    test_db_session.add(User(user_id=30001, phone="3000100000", age=30, status="active"))
    pkg = await _custom_pkg(test_db_session, owner_id=30001)
    response = await async_client.get(f"/diagnostic-packages/{pkg.diagnostic_package_id}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_custom_detail_owner_and_sub_and_employee(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=31001, role="admin")
    test_db_session.add_all(
        [
            User(user_id=30002, phone="3000200000", age=30, status="active"),
            User(user_id=30003, phone="3000300000", age=31, status="active", parent_id=30002),
            User(user_id=30004, phone="3000400000", age=32, status="active"),
        ]
    )
    pkg = await _custom_pkg(test_db_session, owner_id=30002)

    for headers in (
        employee_auth_header(31001),
        user_auth_header(30002),
        user_auth_header(30003),
    ):
        response = await async_client.get(
            f"/diagnostic-packages/{pkg.diagnostic_package_id}",
            headers=headers,
        )
        assert response.status_code == 200

    other = await async_client.get(
        f"/diagnostic-packages/{pkg.diagnostic_package_id}",
        headers=user_auth_header(30004),
    )
    assert other.status_code == 404


@pytest.mark.asyncio
async def test_public_detail_without_login(async_client, test_db_session):
    pkg = await _public_pkg(test_db_session)
    response = await async_client.get(f"/diagnostic-packages/{pkg.diagnostic_package_id}")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_parent_sees_sub_custom_in_list(async_client, test_db_session):
    test_db_session.add_all(
        [
            User(user_id=30010, phone="3001000000", age=30, status="active"),
            User(user_id=30011, phone="3001100000", age=20, status="active", parent_id=30010),
        ]
    )
    parent_pkg = await _custom_pkg(test_db_session, owner_id=30010, name="Parent Custom")
    sub_pkg = await _custom_pkg(test_db_session, owner_id=30011, name="Sub Custom")

    response = await async_client.get(
        "/diagnostic-packages",
        headers=user_auth_header(30010),
        params={"type": "custom_package"},
    )
    assert response.status_code == 200
    ids = {row["diagnostic_package_id"] for row in response.json()["data"]}
    assert parent_pkg.diagnostic_package_id in ids
    assert sub_pkg.diagnostic_package_id in ids

    sub_list = await async_client.get(
        "/diagnostic-packages",
        headers=user_auth_header(30011),
        params={"type": "custom_package"},
    )
    sub_ids = {row["diagnostic_package_id"] for row in sub_list.json()["data"]}
    assert sub_pkg.diagnostic_package_id in sub_ids
    assert parent_pkg.diagnostic_package_id not in sub_ids


_CHECK_PAYLOAD = {
    "members": [
        {
            "user_id": 30030,
            "address_line": "Flat 12, Green Park",
            "landmark": "Near Mall",
            "city": "Mumbai",
            "pincode": "400001",
            "diagnostic_package_id": 0,
        }
    ]
}


@pytest.mark.asyncio
async def test_check_service_availability_rejects_other_users_custom_package(
    async_client, test_db_session
):
    test_db_session.add_all(
        [
            User(
                user_id=30030,
                phone="3003000000",
                age=30,
                status="active",
                gender="male",
                city="Mumbai",
            ),
            User(
                user_id=30031,
                phone="3003100000",
                age=30,
                status="active",
                gender="male",
                city="Mumbai",
            ),
        ]
    )
    pkg = await _custom_pkg(test_db_session, owner_id=30030)
    payload = {
        "members": [
            {
                **_CHECK_PAYLOAD["members"][0],
                "user_id": 30031,
                "diagnostic_package_id": pkg.diagnostic_package_id,
            }
        ]
    }
    response = await async_client.post(
        "/book/check-service-availability",
        headers=user_auth_header(30031),
        json=payload,
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_check_service_availability_allows_owner_booking_for_sub(
    async_client, test_db_session
):
    test_db_session.add_all(
        [
            User(
                user_id=30032,
                phone="3003200000",
                age=30,
                status="active",
                gender="male",
                city="Mumbai",
            ),
            User(
                user_id=30033,
                phone="3003300000",
                age=20,
                status="active",
                gender="male",
                city="Mumbai",
                parent_id=30032,
            ),
        ]
    )
    pkg = await _custom_pkg(test_db_session, owner_id=30032)
    payload = {
        "members": [
            {
                **_CHECK_PAYLOAD["members"][0],
                "user_id": 30033,
                "diagnostic_package_id": pkg.diagnostic_package_id,
            }
        ]
    }
    response = await async_client.post(
        "/book/check-service-availability",
        headers=user_auth_header(30032),
        json=payload,
    )
    assert response.status_code != 403