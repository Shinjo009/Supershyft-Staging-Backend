"""Regression tests for security batch 1 (see AUDIT_FINDINGS.md: SEC-2, SEC-4, SEC-5, SEC-8, SEC-9, SEC-10)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from core.config import settings
from modules.assessments.models import AssessmentInstance, AssessmentPackage
from modules.auth.models import AuthOtpSession
from modules.diagnostics.models import DiagnosticPackage, DiagnosticTestGroup
from modules.engagements.models import Engagement
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, make_employee, user_auth_header


# --- SEC-2: x-api-key header must not bypass inferior-admin RBAC on /notifications ---


@pytest.mark.asyncio
async def test_notifications_api_key_header_does_not_bypass_rbac(async_client, test_db_session):
    test_db_session.add(make_employee(employee_id=73001, role="inferior_admin"))
    await test_db_session.commit()

    response = await async_client.get(
        "/notifications/services",
        headers={**employee_auth_header(73001), "x-api-key": "anything"},
    )
    assert response.status_code == 403
    assert response.json()["error_code"] == "PERMISSION_DENIED"


# --- SEC-9: dashboard only for admins / inferior admins ---


@pytest.mark.asyncio
async def test_dashboard_rejects_non_admin_employee_roles(async_client, test_db_session):
    test_db_session.add_all(
        [
            make_employee(employee_id=73011, role="onboarding_assistant"),
            make_employee(employee_id=73012, role="admin"),
        ]
    )
    await test_db_session.commit()

    denied = await async_client.get("/admin/dashboard/overview", headers=employee_auth_header(73011))
    assert denied.status_code == 403

    allowed = await async_client.get("/admin/dashboard/overview", headers=employee_auth_header(73012))
    assert allowed.status_code != 403


# --- SEC-5: unpaid Bio AI booking endpoint removed ---


@pytest.mark.asyncio
async def test_book_bio_ai_without_payment_route_is_gone(async_client, test_db_session):
    test_db_session.add(User(user_id=73021, age=30, phone="7302100000", status="active"))
    await test_db_session.commit()

    response = await async_client.post(
        "/users/73021/book-bio-ai",
        headers=user_auth_header(73021),
        json={"blood_collection_date": "2026-07-20", "blood_collection_time_slot": "10:00"},
    )
    assert response.status_code in (404, 405)


# --- SEC-8: health-span-index must not read another user's questionnaire answers ---


@pytest.mark.asyncio
async def test_health_span_index_rejects_foreign_source_instances(async_client, test_db_session):
    test_db_session.add_all(
        [
            User(user_id=73031, age=30, phone="7303100000", status="active"),
            User(user_id=73032, age=30, phone="7303200000", status="active"),
            AssessmentPackage(package_id=73031, package_code="FP73031", display_name="FitPrint", assessment_type_code="7"),
        ]
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(engagement_id=73031, engagement_code="ENG73031", assessment_package_id=73031, status="running")
    )
    await test_db_session.flush()
    mine = AssessmentInstance(assessment_instance_id=73031, user_id=73031, package_id=73031, engagement_id=73031)
    theirs = AssessmentInstance(assessment_instance_id=73032, user_id=73032, package_id=73031, engagement_id=73031)
    test_db_session.add_all([mine, theirs])
    await test_db_session.commit()

    response = await async_client.post(
        "/reports/73031/health-span-index",
        headers=user_auth_header(73031),
        json={"source_assessment_instance_ids": [73031, 73032], "include_details": True},
    )
    assert response.status_code == 404
    assert response.json()["error_code"] == "ASSESSMENT_NOT_FOUND"


# --- SEC-4: app users cannot set price / lab code on their custom package ---


@pytest.mark.asyncio
async def test_user_custom_package_price_is_server_computed(async_client, test_db_session):
    test_db_session.add(User(user_id=73041, age=30, phone="7304100000", status="active"))
    g1 = DiagnosticTestGroup(
        group_name="Sec G1", group_key="sec_batch1_g1", package_for="package",
        diagnostic_provider="healthians", price=Decimal("500"), original_price=Decimal("800"),
    )
    g2 = DiagnosticTestGroup(
        group_name="Sec G2", group_key="sec_batch1_g2", package_for="package",
        diagnostic_provider="healthians", price=Decimal("300"), original_price=None,
    )
    test_db_session.add_all([g1, g2])
    await test_db_session.commit()
    await test_db_session.refresh(g1)
    await test_db_session.refresh(g2)

    create = await async_client.post(
        "/diagnostic-packages",
        headers=user_auth_header(73041),
        json={
            "package_name": "My Custom",
            "custom": True,
            "price": 1,
            "original_price": 1,
            "external_package_code": "FULL_BODY_CODE",
            "bookings_count": 9999,
            "diagnostic_provider": "healthians",
        },
    )
    assert create.status_code in (200, 201), create.text
    package_id = create.json()["data"]["diagnostic_package_id"]

    assign = await async_client.post(
        f"/diagnostic-packages/{package_id}/test-groups",
        headers=user_auth_header(73041),
        json={"group_ids": [g1.group_id, g2.group_id]},
    )
    assert assign.status_code in (200, 201), assign.text

    pkg = await test_db_session.get(DiagnosticPackage, package_id)
    await test_db_session.refresh(pkg)
    assert pkg.external_package_code is None
    assert not pkg.bookings_count
    assert Decimal(pkg.price) == Decimal("800")  # 500 + 300
    assert Decimal(pkg.original_price) == Decimal("1100")  # 800 + (300 fallback)

    update = await async_client.put(
        f"/diagnostic-packages/{package_id}",
        headers=user_auth_header(73041),
        json={"price": 1, "external_package_code": "FULL_BODY_CODE"},
    )
    assert update.status_code == 200, update.text
    await test_db_session.refresh(pkg)
    assert Decimal(pkg.price) == Decimal("800")
    assert pkg.external_package_code is None

    remove = await async_client.delete(
        f"/diagnostic-packages/{package_id}/test-groups/{g1.group_id}",
        headers=user_auth_header(73041),
    )
    assert remove.status_code in (200, 204), remove.text
    await test_db_session.refresh(pkg)
    assert Decimal(pkg.price) == Decimal("300")


# --- SEC-10: failed OTP attempts must persist so the lockout triggers ---


@pytest.mark.asyncio
async def test_failed_user_otp_attempts_are_persisted(async_client, test_db_session):
    test_db_session.add(User(user_id=73051, age=30, phone="7305100000", status="active"))
    await test_db_session.commit()

    send = await async_client.post("/auth/send-otp", json={"phone": "7305100000"})
    assert send.status_code == 200
    real_otp = async_client._transport.app.state.capturing_notifications_service.last_otp
    bypass = settings.BYPASS_OTP or ""
    wrong = next(c for c in ("000001", "000002", "000003") if c not in (real_otp, bypass))

    for _ in range(2):
        bad = await async_client.post(
            "/auth/verify-otp",
            json={"phone": "7305100000", "otp": wrong, "privacypolicy_termsandconditions_consent": True},
        )
        assert bad.status_code == 401

    test_db_session.expire_all()
    otp_session = (
        await test_db_session.execute(
            select(AuthOtpSession).where(AuthOtpSession.user_id == 73051)
        )
    ).scalar_one()
    assert otp_session.failed_attempts == 2
    assert otp_session.otp_expires_at > datetime.now(timezone.utc)
