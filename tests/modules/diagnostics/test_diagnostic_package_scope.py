"""Tests for admin package_scope on diagnostic package list endpoints."""

from __future__ import annotations

import pytest

from modules.diagnostics.models import DiagnosticPackage, DiagnosticPackageGroup
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee, user_auth_header


async def _add_public_pkg(session, *, name: str = "Public Pkg") -> DiagnosticPackage:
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


async def _add_custom_pkg(session, *, owner_id: int, name: str = "Custom Pkg") -> DiagnosticPackage:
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
    )
    session.add(pkg)
    await session.commit()
    await session.refresh(pkg)
    return pkg


@pytest.mark.asyncio
async def test_default_scope_excludes_custom_packages(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=10001, role="admin")
    test_db_session.add(User(user_id=20001, phone="2000100000", age=30, status="active"))
    public = await _add_public_pkg(test_db_session, name="Scope Public")
    custom = await _add_custom_pkg(test_db_session, owner_id=20001, name="Scope Custom A")

    response = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(10001),
        params={"include_inactive": True, "type": "public_package"},
    )
    assert response.status_code == 200
    ids = {row["diagnostic_package_id"] for row in response.json()["data"]}
    assert public.diagnostic_package_id in ids
    assert custom.diagnostic_package_id not in ids


@pytest.mark.asyncio
async def test_package_scope_all_returns_public_and_custom(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=10002, role="admin")
    test_db_session.add_all(
        [
            User(user_id=20002, phone="2000200000", age=30, status="active"),
            User(user_id=20003, phone="2000300000", age=30, status="active"),
        ]
    )
    public = await _add_public_pkg(test_db_session, name="Scope All Public")
    custom_a = await _add_custom_pkg(test_db_session, owner_id=20002, name="Scope All Custom A")
    custom_b = await _add_custom_pkg(test_db_session, owner_id=20003, name="Scope All Custom B")

    response = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(10002),
        params={"include_inactive": True, "package_scope": "all", "page": 1, "limit": 100},
    )
    assert response.status_code == 200
    body = response.json()
    ids = {row["diagnostic_package_id"] for row in body["data"]}
    assert public.diagnostic_package_id in ids
    assert custom_a.diagnostic_package_id in ids
    assert custom_b.diagnostic_package_id in ids
    assert body["meta"]["total"] >= 3
    custom_row = next(r for r in body["data"] if r["diagnostic_package_id"] == custom_a.diagnostic_package_id)
    assert custom_row["created_by_user_id"] == 20002


@pytest.mark.asyncio
async def test_package_scope_custom_returns_any_owner(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=10003, role="admin")
    test_db_session.add_all(
        [
            User(user_id=20004, phone="2000400000", age=30, status="active"),
            User(user_id=20005, phone="2000500000", age=30, status="active"),
        ]
    )
    public = await _add_public_pkg(test_db_session, name="Scope CustomFilter Public")
    custom_a = await _add_custom_pkg(test_db_session, owner_id=20004, name="Scope CustomFilter A")
    await _add_custom_pkg(test_db_session, owner_id=20005, name="Scope CustomFilter B")

    response = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(10003),
        params={"include_inactive": True, "package_scope": "custom", "page": 1, "limit": 100},
    )
    assert response.status_code == 200
    rows = response.json()["data"]
    ids = {row["diagnostic_package_id"] for row in rows}
    assert public.diagnostic_package_id not in ids
    assert custom_a.diagnostic_package_id in ids
    assert all(row.get("created_by_user_id") is not None for row in rows)


@pytest.mark.asyncio
async def test_package_scope_all_and_custom_require_employee(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=10004, role="admin")
    test_db_session.add(User(user_id=20006, phone="2000600000", age=30, status="active"))

    no_auth = await async_client.get(
        "/diagnostic-packages",
        params={"package_scope": "all", "include_inactive": True},
    )
    assert no_auth.status_code in (401, 403)

    user_auth = await async_client.get(
        "/diagnostic-packages",
        headers=user_auth_header(20006),
        params={"package_scope": "custom", "include_inactive": True},
    )
    assert user_auth.status_code in (401, 403)

    employee_auth = await async_client.get(
        "/diagnostic-packages",
        headers=employee_auth_header(10004),
        params={"package_scope": "all", "include_inactive": True, "page": 1, "limit": 10},
    )
    assert employee_auth.status_code == 200


@pytest.mark.asyncio
async def test_type_custom_package_without_scope_still_owner_only(async_client, test_db_session):
    test_db_session.add_all(
        [
            User(user_id=20007, phone="2000700000", age=30, status="active"),
            User(user_id=20008, phone="2000800000", age=30, status="active"),
        ]
    )
    mine = await _add_custom_pkg(test_db_session, owner_id=20007, name="Mine Custom")
    other = await _add_custom_pkg(test_db_session, owner_id=20008, name="Other Custom")

    response = await async_client.get(
        "/diagnostic-packages",
        headers=user_auth_header(20007),
        params={"type": "custom_package"},
    )
    assert response.status_code == 200
    ids = {row["diagnostic_package_id"] for row in response.json()["data"]}
    assert mine.diagnostic_package_id in ids
    assert other.diagnostic_package_id not in ids


@pytest.mark.asyncio
async def test_groups_package_scope_all_includes_custom_defaults(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=10005, role="admin")
    test_db_session.add(User(user_id=20009, phone="2000900000", age=30, status="active"))
    public = await _add_public_pkg(test_db_session, name="Groups Public")
    custom = await _add_custom_pkg(test_db_session, owner_id=20009, name="Groups Custom")

    response = await async_client.get(
        "/diagnostic-packages/groups",
        headers=employee_auth_header(10005),
        params={"include_inactive": True, "package_scope": "all", "page": 1, "limit": 100},
    )
    assert response.status_code == 200
    ids = {row["diagnostic_package_id"] for row in response.json()["data"]}
    assert public.diagnostic_package_id in ids
    assert custom.diagnostic_package_id in ids