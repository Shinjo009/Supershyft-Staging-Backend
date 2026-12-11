"""Integration tests for internal employee users routes."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select, text

from core.config import settings
from core.security import create_jwt_token
from modules.assessments.models import AssessmentCategoryProgress, AssessmentInstance
from modules.auth.models import AuthOtpSession, AuthToken
from modules.employee.models import Employee
from modules.engagements.models import Engagement, EngagementParticipant, OnboardingAssistantAssignment
from modules.notifications.models import Notification
from modules.organizations.models import Organization
from modules.payments.models import Booking, Order, Payment
from modules.questionnaire.models import QuestionnaireCategory, QuestionnaireDefinition, QuestionnaireResponse
from modules.reports.models import IndividualHealthReport, ReportsUserSyncState
from modules.support.models import SupportTicket
from modules.users import service as users_service_module
from modules.users.models import User, UserPreference
from tests.helpers.auth import user_auth_header


def _auth_header(employee_id: int) -> dict[str, str]:
    from tests.helpers.auth import employee_auth_header
    return employee_auth_header(employee_id)


async def _seed_notification_service(test_db_session, service_key: str = "booking-alert-whatsapp") -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO notification_services "
            "(service_key, display_name, channel, webhook_path, is_active, "
            "require_blood_report_url, require_bio_ai_report_url, require_participant_detail) "
            "VALUES (:sk, :dn, 'whatsapp', 'booking-alert', true, false, false, false) "
            "ON CONFLICT (service_key) DO UPDATE SET is_active = true"
        ),
        {"sk": service_key, "dn": service_key},
    )
    await test_db_session.commit()


@pytest.mark.asyncio
async def test_create_user_is_public_without_auth(async_client, test_db_session):
    # Avoid 1234567890 (often already present); teardown deletes by phone for high user_id rows.
    phone = "8877665501"
    response = await async_client.post("/users", json={"phone": phone, "age": 25, "status": "inactive"})
    assert response.status_code == 200
    # Anonymous signup gets a uniform acknowledgement (no account id / existence signal).
    assert response.json()["data"] == {"accepted": True}
    created = (
        await test_db_session.execute(select(User).where(User.phone == phone))
    ).scalar_one()
    # Anonymous callers cannot choose the account status.
    assert created.status == "active"


@pytest.mark.asyncio
async def test_create_user_does_not_require_employee(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9001, phone="9001000000", status="active"))
    await test_db_session.commit()

    payload = {"phone": "1234567891", "first_name": "Public", "age": 28}
    # A token for a non-existent employee is treated as anonymous signup.
    response = await async_client.post("/users", headers=_auth_header(9001), json=payload)
    assert response.status_code == 200
    assert response.json()["data"] == {"accepted": True}
    created = (
        await test_db_session.execute(select(User).where(User.phone == "1234567891"))
    ).scalar_one()
    assert created.first_name == "Public"


@pytest.mark.asyncio
async def test_employee_create_user_creates_user(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9002, phone="9002000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10001, name="Employee 10001", phone="0000010001", email="employee10001@test.example", role="admin", status="active"))
    await test_db_session.commit()

    payload = {"phone": "5550000998", "first_name": "A", "status": "active", "age": 22}
    response = await async_client.post("/users", headers=_auth_header(10001), json=payload)

    assert response.status_code == 200
    user_id = response.json()["data"]["user_id"]
    assert isinstance(user_id, int)

    created = await test_db_session.get(User, user_id)
    assert created is not None
    assert created.phone == "5550000998"


@pytest.mark.asyncio
async def test_employee_create_user_without_age_rejected(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9002, phone="9002000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10001, name="Employee 10001", phone="0000010001", email="employee10001@test.example", role="admin", status="active"))
    await test_db_session.commit()

    payload = {"phone": "5550000999", "first_name": "A", "status": "active"}
    response = await async_client.post("/users", headers=_auth_header(10001), json=payload)

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_employee_create_user_age_18_derives_jan_first_dob(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9003, phone="9002000001", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10002, name="Employee 10002", phone="0000010002", email="employee10002@test.example", role="admin", status="active"))
    await test_db_session.commit()

    payload = {"phone": "5550001888", "first_name": "Adult", "status": "active", "age": 18}
    response = await async_client.post("/users", headers=_auth_header(10002), json=payload)

    assert response.status_code == 200
    user_id = response.json()["data"]["user_id"]
    created = await test_db_session.get(User, user_id)
    assert created is not None
    assert created.date_of_birth is not None
    assert created.date_of_birth.month == 1 and created.date_of_birth.day == 1
    assert created.dob_provenance == "estimated_from_age"


@pytest.mark.asyncio
async def test_create_user_anonymous_does_not_reveal_existing_phone(async_client, test_db_session):
    phone = "5550000777"
    test_db_session.add(
        User(age=28, user_id=95077, phone=phone, status="active", first_name="Existing")
    )
    await test_db_session.commit()

    response = await async_client.post(
        "/users",
        json={"phone": phone, "first_name": "New", "age": 30},
    )
    assert response.status_code == 200
    assert response.json()["data"] == {"accepted": True}
    existing = await test_db_session.get(User, 95077)
    await test_db_session.refresh(existing)
    assert existing.first_name == "Existing"


@pytest.mark.asyncio
async def test_create_user_staff_gets_existing_user_id_when_phone_exists(async_client, test_db_session):
    phone = "5550000778"
    test_db_session.add(User(age=28, user_id=95078, phone=phone, status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10003, name="Employee 10003", phone="0000010003", email="employee10003@test.example", role="admin", status="active"))
    await test_db_session.commit()

    response = await async_client.post(
        "/users", headers=_auth_header(10003), json={"phone": phone, "age": 30}
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["user_id"] == 95078
    assert body["created"] is False


@pytest.mark.asyncio
async def test_employee_create_user_treats_zero_age_as_missing(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9002, phone="9002000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10001, name="Employee 10001", phone="0000010001", email="employee10001@test.example", role="admin", status="active"))
    await test_db_session.commit()

    payload = {"phone": "5550000888", "first_name": "B", "status": "active", "age": 0}
    response = await async_client.post("/users", headers=_auth_header(10001), json=payload)

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_employee_list_users_paginates_and_filters(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9003, phone="9003000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10002, name="Employee 10002", phone="0000010002", email="employee10002@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=9101, phone="9101000000", status="active", city="Pune"))
    test_db_session.add(User(age=30, user_id=9102, phone="9102000000", status="inactive", city="Pune"))
    await test_db_session.commit()

    response = await async_client.get("/users?page=1&limit=10&status=active", headers=_auth_header(10002))
    assert response.status_code == 200

    body = response.json()
    assert body["meta"]["page"] == 1
    assert body["meta"]["limit"] == 10
    assert body["meta"]["total"] >= 1

    for row in body["data"]:
        assert row["status"] == "active"
        if row.get("phone"):
            assert "*" in row["phone"] or len(row["phone"]) <= 4


@pytest.mark.asyncio
async def test_employee_list_users_nests_sub_accounts(async_client, test_db_session):
    emp_id = 10050
    parent_id = 91500
    child_a = 91501
    child_b = 91502
    test_db_session.add(User(age=30, user_id=9003, phone="9003000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=emp_id,
            name="Employee",
            phone="0000010050",
            email="employee10050@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(
        User(
            age=35,
            user_id=parent_id,
            phone="9150000000",
            email="parent.list@test.example",
            status="active",
            first_name="Primary",
            last_name="Adult",
        )
    )
    test_db_session.add(
        User(
            age=10,
            user_id=child_a,
            phone="9150100000",
            email="childa.list@test.example",
            status="active",
            first_name="Kid",
            last_name="One",
            parent_id=parent_id,
            relationship="child",
        )
    )
    test_db_session.add(
        User(
            age=8,
            user_id=child_b,
            phone="9150200000",
            email="childb.list@test.example",
            status="inactive",
            first_name="Kid",
            last_name="Two",
            parent_id=parent_id,
            relationship="child",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        f"/users?search=Primary&limit=50",
        headers=_auth_header(emp_id),
    )
    assert response.status_code == 200
    rows = response.json()["data"]
    primary_rows = [r for r in rows if r["user_id"] == parent_id]
    assert len(primary_rows) == 1
    primary = primary_rows[0]
    assert primary["parent_id"] is None
    assert primary["sub_account_count"] == 2
    assert len(primary["sub_accounts"]) == 2
    sub_ids = {s["user_id"] for s in primary["sub_accounts"]}
    assert sub_ids == {child_a, child_b}
    assert all(s["parent_id"] == parent_id for s in primary["sub_accounts"])
    assert "total_profiles" in response.json()["meta"]


@pytest.mark.asyncio
async def test_employee_list_users_search_sub_bubbles_primary(async_client, test_db_session):
    emp_id = 10051
    parent_id = 91510
    child_id = 91511
    test_db_session.add(User(age=30, user_id=9003, phone="9003000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=emp_id,
            name="Employee",
            phone="0000010051",
            email="employee10051@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(
        User(
            age=35,
            user_id=parent_id,
            phone="9151000000",
            status="active",
            first_name="Unrelated",
            last_name="Parent",
        )
    )
    test_db_session.add(
        User(
            age=12,
            user_id=child_id,
            phone="9151100000",
            email="uniquechild.search@test.example",
            status="active",
            first_name="Searchable",
            last_name="Child",
            parent_id=parent_id,
            relationship="child",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/users?search=uniquechild.search",
        headers=_auth_header(emp_id),
    )
    assert response.status_code == 200
    rows = response.json()["data"]
    assert any(r["user_id"] == parent_id for r in rows)
    primary = next(r for r in rows if r["user_id"] == parent_id)
    assert child_id in primary["matched_sub_ids"]
    assert not any(r.get("parent_id") == parent_id and r not in primary.get("sub_accounts", []) for r in rows)


@pytest.mark.asyncio
async def test_employee_list_users_status_includes_primary_when_sub_matches(async_client, test_db_session):
    emp_id = 10052
    parent_id = 91520
    child_id = 91521
    test_db_session.add(User(age=30, user_id=9003, phone="9003000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=emp_id,
            name="Employee",
            phone="0000010052",
            email="employee10052@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(
        User(
            age=35,
            user_id=parent_id,
            phone="9152000000",
            status="inactive",
            first_name="Inactive",
            last_name="Primary",
        )
    )
    test_db_session.add(
        User(
            age=12,
            user_id=child_id,
            phone="9152100000",
            status="active",
            first_name="Active",
            last_name="Kid",
            parent_id=parent_id,
            relationship="child",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/users?status=active&search=Active",
        headers=_auth_header(emp_id),
    )
    assert response.status_code == 200
    rows = response.json()["data"]
    assert any(r["user_id"] == parent_id for r in rows)
    primary = next(r for r in rows if r["user_id"] == parent_id)
    assert child_id in {s["user_id"] for s in primary["sub_accounts"]}


@pytest.mark.asyncio
async def test_employee_get_user_returns_details(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9004, phone="9004000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10003, name="Employee 10003", phone="0000010003", email="employee10003@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=9201, phone="9201000000", status="active", first_name="X"))
    await test_db_session.commit()

    response = await async_client.get("/users/9201", headers=_auth_header(10003))
    assert response.status_code == 200
    assert response.json()["data"]["user_id"] == 9201
    assert response.json()["data"]["first_name"] == "X"
    assert response.json()["data"]["phone"] == "******0000"


@pytest.mark.asyncio
async def test_employee_update_user_updates_fields(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9005, phone="9005000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10004, name="Employee 10004", phone="0000010004", email="employee10004@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=9301, phone="9301000000", status="active", first_name="Old"))
    await test_db_session.commit()

    payload = {"phone": "9301000000", "first_name": "New", "status": "active", "age": 30}
    response = await async_client.put("/users/9301", headers=_auth_header(10004), json=payload)
    assert response.status_code == 200

    updated = await test_db_session.get(User, 9301)
    assert updated is not None
    assert updated.first_name == "New"


@pytest.mark.asyncio
async def test_employee_update_user_ignores_masked_phone_and_email(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9005, phone="9005000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=10044,
            name="Employee 10044",
            phone="0000010044",
            email="employee10044@test.example",
            role="admin",
            status="active",
        )
    )

    test_db_session.add(
        User(
            age=30,
            user_id=9311,
            phone="9311000000",
            email="real.user@example.com",
            status="active",
            first_name="Keep",
        )
    )
    await test_db_session.commit()

    payload = {
        "phone": "******0000",
        "email": "r*******ser@example.com",
        "first_name": "Kept",
        "status": "active",
        "age": 30,
    }
    response = await async_client.put("/users/9311", headers=_auth_header(10044), json=payload)
    assert response.status_code == 200

    updated = await test_db_session.get(User, 9311)
    assert updated is not None
    assert updated.first_name == "Kept"
    assert updated.phone == "9311000000"
    assert updated.email == "real.user@example.com"


@pytest.mark.asyncio
async def test_employee_update_metsights_profile_id(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9005, phone="9005000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10004, name="Employee 10004", phone="0000010004", email="employee10004@test.example", role="admin", status="active"))

    test_db_session.add(
        User(age=30, user_id=9302, phone="9302000000", status="active", metsights_profile_id=None)
    )
    await test_db_session.commit()

    response = await async_client.put(
        "/users/9302/metsights-profile-id",
        headers=_auth_header(10004),
        json={"metsights_profile_id": "ms-profile-9302"},
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["user_id"] == 9302
    assert body["metsights_profile_id"] == "ms-profile-9302"

    clear = await async_client.put(
        "/users/9302/metsights-profile-id",
        headers=_auth_header(10004),
        json={"metsights_profile_id": ""},
    )
    assert clear.status_code == 200
    assert clear.json()["data"]["metsights_profile_id"] is None

    row = await test_db_session.get(User, 9302)
    assert row is not None
    assert row.metsights_profile_id is None


@pytest.mark.asyncio
async def test_employee_retry_metsights_profile_creates_when_missing(async_client, test_db_session, monkeypatch):
    from modules.metsights.service import MetsightsService

    test_db_session.add(User(age=30, user_id=9005, phone="9005000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=10004,
            name="Employee 10004",
            phone="0000010004",
            email="employee10004@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(
        User(
            age=38,
            user_id=9315,
            phone="9315000000",
            status="active",
            first_name="Kanmani R",
            last_name=None,
            gender="female",
            metsights_profile_id=None,
        )
    )
    await test_db_session.commit()

    captured: dict = {}

    async def _get_or_create_profile_id(self, **kwargs):
        captured.update(kwargs)
        return "ms-retry-9315"

    monkeypatch.setattr(MetsightsService, "get_or_create_profile_id", _get_or_create_profile_id)

    response = await async_client.post(
        "/users/9315/retry-metsights-profile",
        headers=_auth_header(10004),
    )
    assert response.status_code == 200
    assert response.json()["data"]["metsights_profile_id"] == "ms-retry-9315"
    assert captured.get("last_name") == "-"

    row = await test_db_session.get(User, 9315)
    assert row is not None
    assert row.metsights_profile_id == "ms-retry-9315"


@pytest.mark.asyncio
async def test_employee_retry_metsights_profile_returns_existing(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9005, phone="9005000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=10004,
            name="Employee 10004",
            phone="0000010004",
            email="employee10004@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(
        User(
            age=30,
            user_id=9316,
            phone="9316000000",
            status="active",
            metsights_profile_id="already-there",
        )
    )
    await test_db_session.commit()

    response = await async_client.post(
        "/users/9316/retry-metsights-profile",
        headers=_auth_header(10004),
    )
    assert response.status_code == 200
    assert response.json()["data"]["metsights_profile_id"] == "already-there"


@pytest.mark.asyncio
async def test_employee_update_metsights_profile_id_rejects_duplicate(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9005, phone="9005000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10004, name="Employee 10004", phone="0000010004", email="employee10004@test.example", role="admin", status="active"))

    test_db_session.add(
        User(age=30, user_id=9303, phone="9303000000", status="active", metsights_profile_id="taken-ms-id")
    )
    test_db_session.add(
        User(age=30, user_id=9304, phone="9304000000", status="active", metsights_profile_id=None)
    )
    await test_db_session.commit()

    response = await async_client.put(
        "/users/9304/metsights-profile-id",
        headers=_auth_header(10004),
        json={"metsights_profile_id": "taken-ms-id"},
    )
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_employee_deactivate_user_sets_inactive(async_client, test_db_session):
    test_db_session.add(User(age=30, user_id=9006, phone="9006000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10005, name="Employee 10005", phone="0000010005", email="employee10005@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=9401, phone="9401000000", status="active"))
    await test_db_session.commit()

    response = await async_client.patch("/users/9401/deactivate", headers=_auth_header(10005))
    assert response.status_code == 200

    updated = await test_db_session.get(User, 9401)
    assert updated is not None
    assert (updated.status or "").lower() == "inactive"


@pytest.mark.asyncio
async def test_employee_update_user_rejects_inactive_for_employee_one_user(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(users_service_module, "_ALWAYS_ACTIVE_EMPLOYEE_ID", 10007)
    test_db_session.add(User(age=30, user_id=9007, phone="9007000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10006, name="Employee 10006", phone="0000010006", email="employee10006@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=9411, phone="9411000000", status="active", first_name="Rishi"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10007, name="Employee 10007", phone="0000010007", email="employee10007@test.example", role="admin", status="active"))
    await test_db_session.commit()

    payload = {"phone": "9411000000", "first_name": "Rishi", "status": "inactive"}
    response = await async_client.put("/users/9411", headers=_auth_header(10006), json=payload)
    assert response.status_code == 400

    protected_user = await test_db_session.get(User, 9411)
    assert protected_user is not None
    assert (protected_user.status or "").lower() == "active"


@pytest.mark.asyncio
async def test_employee_deactivate_user_rejects_employee_one_user(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(users_service_module, "_ALWAYS_ACTIVE_EMPLOYEE_ID", 10009)
    test_db_session.add(User(age=30, user_id=9008, phone="9008000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10008, name="Employee 10008", phone="0000010008", email="employee10008@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=9412, phone="9412000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=10009, name="Employee 10009", phone="0000010009", email="employee10009@test.example", role="admin", status="active"))
    await test_db_session.commit()

    response = await async_client.patch("/users/9412/deactivate", headers=_auth_header(10008))
    assert response.status_code == 400

    protected_user = await test_db_session.get(User, 9412)
    assert protected_user is not None
    assert (protected_user.status or "").lower() == "active"


@pytest.mark.asyncio
async def test_employee_delete_user_cascades_related_data(async_client, test_db_session):
    # High ids avoid collisions with stale rows from older test runs on shared DBs.
    actor_user_id = 99010
    target_user_id = 99051

    test_db_session.add(User(age=30, user_id=actor_user_id, phone="9901000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19010, name="Employee 19010", phone="0000019010", email="employee19010@test.example", role="admin", status="active"))

    target = User(age=31, user_id=target_user_id, phone="9905100000", status="active")
    test_db_session.add(target)

    test_db_session.add(
        Engagement(
            engagement_id=9801,
            engagement_code="ENG9801",
            assessment_package_id=1,
            diagnostic_package_id=1,
            status="active",
        )
    )
    await test_db_session.commit()

    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=9901,
            engagement_id=9801,
            user_id=target_user_id,
            engagement_date=date(2026, 1, 1),
            slot_start_time=time(10, 0),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=9951,
            user_id=target_user_id,
            package_id=1,
            engagement_id=9801,
            status="assigned",
        )
    )
    test_db_session.add(QuestionnaireCategory(category_id=9961, category_key="lifestyle", display_name="Lifestyle"))
    test_db_session.add(
        QuestionnaireDefinition(
            question_id=9962,
            question_key="sleep_quality",
            question_text="How do you sleep?",
            question_type="single_select",
            status="active",
        )
    )
    await test_db_session.commit()
    test_db_session.add(
        QuestionnaireResponse(
            response_id=9963,
            assessment_instance_id=9951,
            question_id=9962,
            category_id=9961,
            answer={"value": "good"},
        )
    )
    test_db_session.add(
        AssessmentCategoryProgress(
            id=9964,
            assessment_instance_id=9951,
            category_id=9961,
            status="completed",
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=9965,
            user_id=target_user_id,
            assessment_instance_id=9951,
            engagement_id=9801,
            reports={},
            blood_parameters={},
        )
    )
    test_db_session.add(
        ReportsUserSyncState(
            sync_id=9966,
            user_id=target_user_id,
            sync_status="idle",
        )
    )
    test_db_session.add(
        AuthOtpSession(
            session_id=9967,
            user_id=target_user_id,
            otp_hash="hash",
            otp_expires_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
            created_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AuthToken(
            token_id=9968,
            user_id=target_user_id,
            refresh_token_hash="hash",
            issued_at=datetime(2099, 1, 1, tzinfo=timezone.utc),
            expires_at=datetime(2099, 1, 2, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(UserPreference(preference_id=9969, user_id=target_user_id))
    test_db_session.add(
        Booking(
            booking_id=9970,
            user_id=target_user_id,
            entity_type="diagnostic_package",
            entity_id=1,
            entity_name="Basic",
            amount_paise=10000,
            status="pending",
        )
    )
    # Order + payment owned by another user (checkout payer) but tied to this user's booking — must still delete.
    test_db_session.add(
        Order(
            order_id=9971,
            booking_id=9970,
            user_id=actor_user_id,
            razorpay_order_id="order_9971",
            amount_paise=10000,
            status="created",
        )
    )
    test_db_session.add(
        Payment(
            payment_id=9972,
            order_id=9971,
            booking_id=9970,
            user_id=actor_user_id,
            razorpay_order_id="order_9971",
            amount_paise=10000,
            status="created",
        )
    )
    test_db_session.add(
        SupportTicket(
            ticket_id=9973,
            user_id=target_user_id,
            contact_input="9501000000",
            query_text="Need help",
            status="open",
        )
    )
    await test_db_session.commit()

    response = await async_client.delete(
        f"/users/{target_user_id}?delete_orphan_engagements=false",
        headers=_auth_header(19010),
    )
    assert response.status_code == 200
    assert response.json()["data"]["deleted_user_id"] == target_user_id

    assert await test_db_session.get(User, target_user_id) is None
    assert await test_db_session.get(Engagement, 9801) is not None
    assert await test_db_session.get(AssessmentInstance, 9951) is None
    assert await test_db_session.get(EngagementParticipant, 9901) is None
    assert await test_db_session.get(QuestionnaireResponse, 9963) is None
    assert await test_db_session.get(AssessmentCategoryProgress, 9964) is None
    assert await test_db_session.get(IndividualHealthReport, 9965) is None
    assert await test_db_session.get(ReportsUserSyncState, 9966) is None
    assert await test_db_session.get(AuthOtpSession, 9967) is None
    assert await test_db_session.get(AuthToken, 9968) is None
    assert await test_db_session.get(UserPreference, 9969) is None
    assert await test_db_session.get(Booking, 9970) is None
    assert await test_db_session.get(Order, 9971) is None
    assert await test_db_session.get(Payment, 9972) is None
    assert await test_db_session.get(SupportTicket, 9973) is None


@pytest.mark.asyncio
async def test_employee_delete_user_clears_notification_assessment_refs(async_client, test_db_session):
    """User delete must detach notifications referencing assessment instances (FK)."""
    actor_user_id = 99013
    target_user_id = 99054
    engagement_id = 9804
    assessment_instance_id = 9954
    notification_id = 9974

    await _seed_notification_service(test_db_session)

    test_db_session.add(User(age=30, user_id=actor_user_id, phone="9901300000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19013, name="Employee 19013", phone="0000019013", email="employee19013@test.example", role="admin", status="active"))
    test_db_session.add(User(age=31, user_id=target_user_id, phone="9905400000", status="active"))
    test_db_session.add(
        Engagement(
            engagement_id=engagement_id,
            engagement_code="ENG9804",
            assessment_package_id=1,
            diagnostic_package_id=1,
            status="active",
        )
    )
    await test_db_session.commit()

    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=9904,
            engagement_id=engagement_id,
            user_id=target_user_id,
            engagement_date=date(2026, 1, 1),
            slot_start_time=time(10, 0),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=assessment_instance_id,
            user_id=target_user_id,
            package_id=1,
            engagement_id=engagement_id,
            status="assigned",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Notification(
            notification_id=notification_id,
            service_key="booking-alert-whatsapp",
            status="sent",
            channel="whatsapp",
            engagement_id=engagement_id,
            assessment_instance_id=assessment_instance_id,
            triggered_by_user_id=actor_user_id,
        )
    )
    await test_db_session.commit()

    response = await async_client.delete(
        f"/users/{target_user_id}?delete_orphan_engagements=true",
        headers=_auth_header(19013),
    )
    assert response.status_code == 200, response.text
    assert await test_db_session.get(User, target_user_id) is None
    assert await test_db_session.get(AssessmentInstance, assessment_instance_id) is None
    assert await test_db_session.get(Engagement, engagement_id) is None

    notif = await test_db_session.get(Notification, notification_id)
    assert notif is not None
    assert notif.assessment_instance_id is None
    assert notif.engagement_id is None


@pytest.mark.asyncio
async def test_employee_delete_user_impact_lists_engagements_fully_owned(async_client, test_db_session):
    actor_user_id = 99011
    target_user_id = 99052

    test_db_session.add(User(age=30, user_id=actor_user_id, phone="9901100000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19011, name="Employee 19011", phone="0000019011", email="employee19011@test.example", role="admin", status="active"))
    test_db_session.add(User(age=31, user_id=target_user_id, phone="9905200000", status="active"))
    test_db_session.add(
        Engagement(
            engagement_id=9802,
            engagement_code="ENG9802",
            engagement_name="Solo Corp",
            assessment_package_id=1,
            diagnostic_package_id=1,
            status="active",
        )
    )
    await test_db_session.commit()
    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=9902,
            engagement_id=9802,
            user_id=target_user_id,
            engagement_date=date(2026, 1, 1),
            slot_start_time=time(10, 0),
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        f"/users/{target_user_id}/delete-impact",
        headers=_auth_header(19011),
    )
    assert response.status_code == 200
    orphans = response.json()["data"]["engagements_to_orphan"]
    assert len(orphans) == 1
    assert orphans[0]["engagement_id"] == 9802
    assert orphans[0]["engagement_code"] == "ENG9802"


@pytest.mark.asyncio
async def test_employee_delete_user_deletes_orphan_engagement_when_requested(async_client, test_db_session):
    actor_user_id = 99012
    target_user_id = 99053

    test_db_session.add(User(age=30, user_id=actor_user_id, phone="9901200000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19012, name="Employee 19012", phone="0000019012", email="employee19012@test.example", role="admin", status="active"))
    test_db_session.add(User(age=31, user_id=target_user_id, phone="9905300000", status="active"))
    test_db_session.add(
        Engagement(
            engagement_id=9803,
            engagement_code="ENG9803",
            assessment_package_id=1,
            diagnostic_package_id=1,
            status="active",
        )
    )
    await test_db_session.commit()
    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=9903,
            engagement_id=9803,
            user_id=target_user_id,
            engagement_date=date(2026, 1, 1),
            slot_start_time=time(10, 0),
        )
    )
    await test_db_session.commit()

    response = await async_client.delete(
        f"/users/{target_user_id}?delete_orphan_engagements=true",
        headers=_auth_header(19012),
    )
    assert response.status_code == 200
    assert await test_db_session.get(User, target_user_id) is None
    assert await test_db_session.get(Engagement, 9803) is None


@pytest.mark.asyncio
async def test_employee_delete_user_removes_employee_row_org_refs_and_onboarding(async_client, test_db_session):
    """Deleting a user who is also an employee clears employee FKs and the employee row."""
    actor_user_id = 99020
    target_user_id = 99071
    engagement_id = 9810
    org_id = 88110
    target_employee_id = 19701

    test_db_session.add(User(age=30, user_id=actor_user_id, phone="9902000000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19120, name="Employee 19120", phone="0000019120", email="employee19120@test.example", role="admin", status="active"))

    test_db_session.add(User(age=30, user_id=target_user_id, phone="9907100000", status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=target_employee_id, name=f"Employee {target_employee_id}", phone=str(target_employee_id).zfill(10)[:15], email=f"employee{target_employee_id}@test.example", role="admin", status="active"))

    test_db_session.add(
        Engagement(
            engagement_id=engagement_id,
            engagement_code="ENG9810",
            assessment_package_id=1,
            diagnostic_package_id=1,
            status="active",
        )
    )
    test_db_session.add(
        Organization(
            organization_id=org_id,
            name="DelEmpOrg",
            organization_type="corporate",
            status="active",
            bd_employee_id=target_employee_id,
            created_employee_id=target_employee_id,
            updated_employee_id=target_employee_id,
        )
    )
    test_db_session.add(
        OnboardingAssistantAssignment(
            onboarding_assistant_id=99801,
            employee_id=target_employee_id,
            engagement_id=engagement_id,
        )
    )
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{target_user_id}", headers=_auth_header(19120))
    assert response.status_code == 200

    assert await test_db_session.get(User, target_user_id) is None
    assert await test_db_session.get(Employee, target_employee_id) is None

    remaining = await test_db_session.get(Organization, org_id)
    assert remaining is not None
    assert remaining.bd_employee_id is None
    assert remaining.created_employee_id is None
    assert remaining.updated_employee_id is None

    rows = (
        await test_db_session.execute(
            select(OnboardingAssistantAssignment).where(OnboardingAssistantAssignment.employee_id == target_employee_id)
        )
    ).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_employee_delete_user_rejects_when_primary_has_sub_accounts(async_client, test_db_session):
    parent_id = 99230
    child_id = 99231
    test_db_session.add(User(age=30, user_id=parent_id, phone="9923000000", status="active"))
    test_db_session.add(
        User(age=30, user_id=child_id, phone="9923100000", status="active", parent_id=parent_id, relationship="child")
    )
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19231, name="Employee 19231", phone="0000019231", email="employee19231@test.example", role="admin", status="active"))
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{parent_id}", headers=_auth_header(19231))
    assert response.status_code == 400
    assert "sub-account" in (response.json().get("message") or "").lower()
    assert await test_db_session.get(User, parent_id) is not None
    assert await test_db_session.get(User, child_id) is not None


@pytest.mark.asyncio
async def test_employee_delete_sub_profile_keeps_parent(async_client, test_db_session):
    parent_id = 99240
    child_id = 99241
    test_db_session.add(User(age=30, user_id=parent_id, phone="9924000000", status="active"))
    test_db_session.add(
        User(age=12, user_id=child_id, phone="9924100000", status="active", parent_id=parent_id, relationship="child")
    )
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=19240, name="Employee 19240", phone="0000019240", email="employee19240@test.example", role="admin", status="active"))
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{child_id}", headers=_auth_header(19240))
    assert response.status_code == 200
    assert await test_db_session.get(User, child_id) is None
    assert await test_db_session.get(User, parent_id) is not None


@pytest.mark.asyncio
async def test_user_delete_self_succeeds(async_client, test_db_session):
    user_id = 99250
    test_db_session.add(User(age=30, user_id=user_id, phone="9925000000", status="active"))
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{user_id}", headers=user_auth_header(user_id))
    assert response.status_code == 200
    assert await test_db_session.get(User, user_id) is None


@pytest.mark.asyncio
async def test_user_delete_own_sub_succeeds(async_client, test_db_session):
    parent_id = 99260
    child_id = 99261
    test_db_session.add(User(age=30, user_id=parent_id, phone="9926000000", status="active"))
    test_db_session.add(
        User(age=12, user_id=child_id, phone="9926100000", status="active", parent_id=parent_id, relationship="child")
    )
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{child_id}", headers=user_auth_header(parent_id))
    assert response.status_code == 200
    assert await test_db_session.get(User, child_id) is None
    assert await test_db_session.get(User, parent_id) is not None


@pytest.mark.asyncio
async def test_user_delete_unrelated_user_forbidden(async_client, test_db_session):
    actor_id = 99270
    other_id = 99271
    test_db_session.add(User(age=30, user_id=actor_id, phone="9927000000", status="active"))
    test_db_session.add(User(age=30, user_id=other_id, phone="9927100000", status="active"))
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{other_id}", headers=user_auth_header(actor_id))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_user_delete_self_blocked_when_sub_accounts_exist(async_client, test_db_session):
    parent_id = 99280
    child_id = 99281
    test_db_session.add(User(age=30, user_id=parent_id, phone="9928000000", status="active"))
    test_db_session.add(
        User(age=12, user_id=child_id, phone="9928100000", status="active", parent_id=parent_id, relationship="child")
    )
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{parent_id}", headers=user_auth_header(parent_id))
    assert response.status_code == 400
    assert "sub-account" in (response.json().get("message") or "").lower()


@pytest.mark.asyncio
async def test_user_delete_parent_forbidden(async_client, test_db_session):
    parent_id = 99290
    child_id = 99291
    test_db_session.add(User(age=30, user_id=parent_id, phone="9929000000", status="active"))
    test_db_session.add(
        User(age=12, user_id=child_id, phone="9929100000", status="active", parent_id=parent_id, relationship="child")
    )
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{parent_id}", headers=user_auth_header(child_id))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_delete_user_requires_auth(async_client, test_db_session):
    user_id = 99300
    test_db_session.add(User(age=30, user_id=user_id, phone="9930000000", status="active"))
    await test_db_session.commit()

    response = await async_client.delete(f"/users/{user_id}")
    assert response.status_code == 401
