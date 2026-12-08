"""Employee department assignment API."""

from __future__ import annotations

import pytest

from tests.helpers.auth import employee_auth_header, seed_employee
from tests.helpers.employee_departments import seed_employee_departments


@pytest.mark.asyncio
async def test_put_departments_requires_full_admin(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=701, role="inferior_admin")
    await seed_employee(test_db_session, employee_id=702, role="admin")

    response = await async_client.put(
        "/employees/702/departments",
        headers=employee_auth_header(701),
        json={"departments": ["ops"]},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_put_departments_replaces_m2m(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=711, role="admin")
    await seed_employee(test_db_session, employee_id=712, role="inferior_admin")
    await seed_employee_departments(test_db_session, employee_id=712, departments=["tech"])

    response = await async_client.put(
        "/employees/712/departments",
        headers=employee_auth_header(711),
        json={"departments": ["ops", "design", "ops"]},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["employee_id"] == 712
    assert sorted(data["departments"]) == ["design", "ops"]

    get_res = await async_client.get(
        "/employees/712/departments",
        headers=employee_auth_header(711),
    )
    assert get_res.status_code == 200
    assert sorted(get_res.json()["data"]["departments"]) == ["design", "ops"]


@pytest.mark.asyncio
async def test_put_departments_rejects_ops_camp_crew_without_ops(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=721, role="admin")
    await seed_employee(test_db_session, employee_id=722, role="inferior_admin")

    response = await async_client.put(
        "/employees/722/departments",
        headers=employee_auth_header(721),
        json={"departments": ["ops_camp_crew"]},
    )
    assert response.status_code == 400
    assert "Ops Camp Crew" in response.json()["message"]


@pytest.mark.asyncio
async def test_put_departments_expert_camp_crew_requires_expert_partner_phone(
    async_client, test_db_session
):
    from tests.helpers.auth import seed_partner

    await seed_employee(test_db_session, employee_id=731, role="admin")
    await seed_employee(
        test_db_session,
        employee_id=732,
        role="inferior_admin",
        phone="8800732000",
    )
    await seed_partner(
        test_db_session,
        partner_id=7321,
        role="expert",
        phone="8800732000",
    )

    ok = await async_client.put(
        "/employees/732/departments",
        headers=employee_auth_header(731),
        json={"departments": ["expert_camp_crew"]},
    )
    assert ok.status_code == 200
    assert "expert_camp_crew" in ok.json()["data"]["departments"]

    await seed_employee(
        test_db_session,
        employee_id=733,
        role="inferior_admin",
        phone="8800733000",
    )
    bad = await async_client.put(
        "/employees/733/departments",
        headers=employee_auth_header(731),
        json={"departments": ["expert_camp_crew"]},
    )
    assert bad.status_code == 400
