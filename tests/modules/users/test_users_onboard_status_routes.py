"""Tests for authenticated GET /users/onboard/status and onboard OTP routes."""

from __future__ import annotations

from datetime import date, datetime, time, timezone

import pytest
from sqlalchemy import select, text

from core.config import settings
from core.subject_auth import create_access_token
from modules.assessments.models import (
    AssessmentCategoryProgress,
    AssessmentInstance,
    AssessmentPackageCategory,
)
from modules.engagements.models import (
    CampUserOnboardingPayloadField,
    Engagement,
    EngagementParticipant,
    ParticipantBloodBooking,
)
from modules.experts.models import ConsultationBooking
from modules.questionnaire.models import QuestionnaireCategory, QuestionnaireDefinition, QuestionnaireResponse
from modules.users.models import User
from tests.helpers.engagement_types import engagement_type_id


def _camp_code(seed: int) -> str:
    return f"OB{seed:010d}"[:12]


def _url(**params: str) -> str:
    parts = [f"{key}={value}" for key, value in params.items()]
    return "/users/onboard/status?" + "&".join(parts)


def _auth_headers(user_id: int, *, camp_code: str | None = None, engagement_code: str | None = None) -> dict[str, str]:
    _ = camp_code, engagement_code
    token = create_access_token(user_id, "user")
    return {"Authorization": f"Bearer {token}"}


async def _seed_core_packages(session) -> None:
    await session.execute(
        text(
            "INSERT INTO assessment_packages (package_id, package_code, display_name, status) "
            "VALUES (1, 'PK1', 'Package', 1) ON CONFLICT (package_id) DO NOTHING"
        )
    )
    await session.execute(
        text(
            "INSERT INTO diagnostic_package (diagnostic_package_id, reference_id, package_name, diagnostic_provider, status, bookings_count, external_package_code) "
            "VALUES (1, 'REF1', 'Diag Package', 'orange_health', 1, 0, 'PKG1') "
            "ON CONFLICT (diagnostic_package_id) DO NOTHING"
        )
    )


async def _seed_engagement_bundle(
    session,
    *,
    seed: int,
    user: User | None = None,
    onboard: bool = False,
    camp_no: int | None = None,
    employee_id: str | None = None,
    engagement_code: str | None = None,
    participant_paid: bool = True,
) -> tuple[Engagement, str | None]:
    eng_id = 900_000 + seed
    org_id = 900_000 + seed
    camp = camp_no if camp_no is not None else 9_000_000_000 + seed
    code = engagement_code or f"EN{seed:08d}"

    await _seed_core_packages(session)
    type_id = await engagement_type_id(session, "bio_ai")
    await session.execute(
        text(
            "INSERT INTO organizations (organization_id, name, status, departments) "
            "VALUES (:oid, :name, 1, '[]'::json) ON CONFLICT (organization_id) DO NOTHING"
        ),
        {"oid": org_id, "name": f"Org {org_id}"},
    )

    engagement = await session.get(Engagement, eng_id)
    if engagement is None:
        await session.execute(
            text(
                "INSERT INTO engagements ("
                "engagement_id, engagement_name, organization_id, camp_no, engagement_code, engagement_type, "
                "assessment_package_id, diagnostic_package_id, city, slot_duration, start_date, end_date, status"
                ") VALUES ("
                ":eid, :ename, :oid, :camp, :code, :etype, 1, 1, 'Pune', 30, '2026-01-01', '2026-12-31', 3"
                ") ON CONFLICT (engagement_id) DO NOTHING"
            ),
            {
                "eid": eng_id,
                "ename": f"Eng {seed}",
                "oid": org_id,
                "camp": camp,
                "code": code,
                "etype": type_id,
            },
        )

    camp_code = _camp_code(seed)
    camp_row = (
        await session.execute(
            select(CampUserOnboardingPayloadField).where(CampUserOnboardingPayloadField.camp_no == camp)
        )
    ).scalar_one_or_none()
    if camp_row is None:
        session.add(
            CampUserOnboardingPayloadField(
                camp_no=camp,
                camp_code=camp_code,
                onboarding_payload={},
            )
        )

    await session.flush()

    if user is not None and onboard:
        existing = (
            await session.execute(
                select(EngagementParticipant).where(
                    EngagementParticipant.engagement_id == eng_id,
                    EngagementParticipant.user_id == user.user_id,
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            session.add(
                EngagementParticipant(
                    engagement_id=eng_id,
                    user_id=user.user_id,
                    booked_by_user_id=user.user_id,
                    participants_employee_id=employee_id,
                    participant_department="Engineering",
                    participant_blood_group="O+",
                    paid=participant_paid,
                )
            )
    await session.flush()
    eng = await session.get(Engagement, eng_id)
    assert eng is not None
    return eng, camp_code


@pytest.mark.asyncio
async def test_onboard_status_requires_auth(async_client, test_db_session):
    user = User(user_id=98100, phone="9810000000", status="active", age=30)
    test_db_session.add(user)
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98100, user=user)
    await test_db_session.commit()

    response = await async_client.get(_url(camp_code=camp_code or ""))
    assert response.status_code == 401
    assert response.json()["error_code"] == "AUTH_FAILED"


@pytest.mark.asyncio
async def test_onboard_status_requires_camp_or_engagement(async_client, test_db_session):
    user = User(user_id=98101, phone="9810100000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.commit()

    response = await async_client.get(_url(), headers=_auth_headers(98101))
    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_onboard_status_unknown_engagement_code(async_client, test_db_session):
    test_db_session.add(User(user_id=98102, phone="9810200000", email="a@example.com", status="active", age=30))
    await test_db_session.commit()
    response = await async_client.get(
        _url(engagement_code="NOENG98102"),
        headers=_auth_headers(98102, engagement_code="NOENG98102"),
    )
    assert response.status_code == 404
    assert response.json()["error_code"] == "ENGAGEMENT_NOT_FOUND"


@pytest.mark.asyncio
async def test_onboard_status_unknown_camp_code(async_client, test_db_session):
    test_db_session.add(User(user_id=98103, phone="9810300000", status="active", age=30))
    await test_db_session.commit()
    response = await async_client.get(
        _url(camp_code="UNKNOWNCAMP1"),
        headers=_auth_headers(98103, camp_code="UNKNOWNCAMP1"),
    )
    assert response.status_code == 404
    assert response.json()["error_code"] == "CAMP_NOT_FOUND"


@pytest.mark.asyncio
async def test_onboard_status_engagement_not_in_camp(async_client, test_db_session):
    user = User(user_id=98104, phone="9810400000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    eng_a, camp_a = await _seed_engagement_bundle(test_db_session, seed=98104, user=user)
    eng_b, _ = await _seed_engagement_bundle(
        test_db_session,
        seed=98105,
        camp_no=int(eng_a.camp_no or 0) + 1,
        engagement_code="EN0098105",
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_a or "", engagement_code=eng_b.engagement_code),
        headers=_auth_headers(98104, camp_code=camp_a or ""),
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_onboard_status_foreign_phone_forbidden(async_client, test_db_session):
    owner = User(user_id=98106, phone="9810600000", status="active", age=30)
    other = User(user_id=98107, phone="9810700000", status="active", age=30)
    test_db_session.add_all([owner, other])
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98106, user=owner)
    await test_db_session.commit()

    response = await async_client.get(
        _url(phone="9810700000", camp_code=camp_code or ""),
        headers=_auth_headers(98106, camp_code=camp_code or ""),
    )
    assert response.status_code == 403
    assert response.json()["error_code"] == "FORBIDDEN"


@pytest.mark.asyncio
async def test_onboard_status_unmasked_and_auth(async_client, test_db_session):
    user = User(
        user_id=98108,
        phone="9810800000",
        email="Status.User@Example.COM",
        first_name="Status",
        last_name="User",
        status="active",
        age=30,
    )
    test_db_session.add(user)
    await test_db_session.flush()
    _eng, camp_code = await _seed_engagement_bundle(
        test_db_session, seed=98108, user=user, onboard=True, employee_id="E98108"
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98108, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    profile = response.json()["data"]["profiles"][0]
    assert profile["phone"] == "9810800000"
    assert profile["email"] == "Status.User@Example.COM"
    assert profile["employee_id"] == "E98108"
    assert response.json()["data"]["onboarding_status"][0]["is_participant"] is True
    questionnaire = response.json()["data"]["questionnaire_status"][0]
    assert questionnaire["status"] in {"NOT_STARTED", "IN_PROGRESS", "COMPLETED"}
    assert questionnaire["assessment_instance_id"] is not None


@pytest.mark.asyncio
async def test_onboard_status_phone_filter_within_allow_set(async_client, test_db_session):
    primary = User(
        user_id=98109,
        phone="+919810900009",
        email="primary98109@example.com",
        first_name="Primary",
        status="active",
        age=40,
    )
    sub = User(
        user_id=98110,
        parent_id=98109,
        phone="+919810900009",
        email="sub98110@example.com",
        first_name="Sub",
        status="active",
        age=12,
    )
    test_db_session.add_all([primary, sub])
    await test_db_session.flush()
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98109, user=primary, onboard=True)
    await test_db_session.commit()

    headers = _auth_headers(98109, camp_code=camp_code or "")
    all_profiles = await async_client.get(_url(camp_code=camp_code or ""), headers=headers)
    assert all_profiles.status_code == 200
    assert [row["user_id"] for row in all_profiles.json()["data"]["profiles"]] == [98109, 98110]

    filtered = await async_client.get(
        _url(phone="+919810900009", camp_code=camp_code or ""),
        headers=headers,
    )
    assert filtered.status_code == 200
    assert [row["user_id"] for row in filtered.json()["data"]["profiles"]] == [98109, 98110]


@pytest.mark.asyncio
async def test_onboard_status_email_filter_case_insensitive(async_client, test_db_session):
    user = User(user_id=98111, phone="9811100000", email="MixedCase98111@Example.COM", status="active", age=28)
    test_db_session.add(user)
    await test_db_session.flush()
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98111, user=user, onboard=False)
    await test_db_session.commit()

    response = await async_client.get(
        _url(email="  mixedcase98111@example.com  ", camp_code=camp_code or ""),
        headers=_auth_headers(98111, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    assert len(response.json()["data"]["profiles"]) == 1
    assert response.json()["data"]["profiles"][0]["user_id"] == 98111


@pytest.mark.asyncio
async def test_onboard_status_not_onboarded_questionnaire_null(async_client, test_db_session):
    user = User(user_id=98112, phone="9811200000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98112, user=user, onboard=False)
    await test_db_session.commit()

    response = await async_client.get(
        _url(engagement_code=_eng.engagement_code),
        headers=_auth_headers(98112, engagement_code=_eng.engagement_code),
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["onboarding_status"][0]["is_participant"] is False
    assert data["onboarding_status"][0]["engagement_date"] is None
    assert data["onboarding_status"][0]["blood_collection_cabin"] is None
    assert data["onboarding_status"][0]["slot_start_time"] is None
    assert data["onboarding_status"][0]["consultations"] is None
    assert data["questionnaire_status"][0]["status"] is None
    assert data["questionnaire_status"][0]["assessment_instance_id"] is None


@pytest.mark.asyncio
async def test_onboard_status_participant_blood_schedule(async_client, test_db_session):
    user = User(user_id=98124, phone="9812400000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    eng, camp_code = await _seed_engagement_bundle(
        test_db_session, seed=98124, user=user, onboard=True, employee_id="E98124"
    )
    participant = (
        await test_db_session.execute(
            select(EngagementParticipant).where(
                EngagementParticipant.engagement_id == eng.engagement_id,
                EngagementParticipant.user_id == user.user_id,
            )
        )
    ).scalar_one()
    test_db_session.add(
        ParticipantBloodBooking(
            engagement_participant_id=participant.engagement_participant_id,
            collection_date=date(2026, 2, 10),
            collection_cabin="CAB-A",
            collection_time=time(9, 30),
            relation="primary",
            status="active",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98124, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    row = response.json()["data"]["onboarding_status"][0]
    assert row["is_participant"] is True
    assert row["engagement_date"] == "2026-02-10"
    assert row["blood_collection_cabin"] == "CAB-A"
    assert row["slot_start_time"] == "09:30:00"


@pytest.mark.asyncio
async def test_onboard_status_participant_consultations_want_map(async_client, test_db_session):
    user = User(user_id=98125, phone="9812500000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98125, user=user, onboard=True)
    eng.consultations = {"doctor": True, "nutritionist": True, "physio": False}
    participant = (
        await test_db_session.execute(
            select(EngagementParticipant).where(
                EngagementParticipant.engagement_id == eng.engagement_id,
                EngagementParticipant.user_id == user.user_id,
            )
        )
    ).scalar_one()
    test_db_session.add(
        ConsultationBooking(
            consultation_id=9812501,
            engagement_participant_id=participant.engagement_participant_id,
            expert_type="doctor",
            want=True,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98125, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    row = response.json()["data"]["onboarding_status"][0]
    assert row["is_participant"] is True
    assert row["consultations"] == {"doctor": True, "nutritionist": False}
    assert "physio" not in row["consultations"]


@pytest.mark.asyncio
async def test_onboard_status_past_participant_fallback(async_client, test_db_session):
    user = User(user_id=98113, phone="9811300000", status="active", age=33)
    test_db_session.add(user)
    await test_db_session.flush()
    past_eng, _ = await _seed_engagement_bundle(
        test_db_session,
        seed=98113,
        user=user,
        onboard=True,
        employee_id="PAST98113",
    )
    scoped_eng, _camp_code = await _seed_engagement_bundle(
        test_db_session,
        seed=98114,
        camp_no=int(past_eng.camp_no or 0) + 99,
        engagement_code="EN0098114",
        user=None,
        onboard=False,
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(engagement_code=scoped_eng.engagement_code),
        headers=_auth_headers(98113, engagement_code=scoped_eng.engagement_code),
    )
    assert response.status_code == 200
    profile = response.json()["data"]["profiles"][0]
    assert profile["employee_id"] == "PAST98113"
    assert profile["department"] == "Engineering"
    assert response.json()["data"]["onboarding_status"][0]["is_participant"] is False


@pytest.mark.asyncio
async def test_onboard_status_questionnaire_completed(async_client, test_db_session):
    user = User(user_id=98115, phone="9811500000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    eng, camp_code = await _seed_engagement_bundle(
        test_db_session, seed=98115, user=user, onboard=True, employee_id="E98115"
    )
    pkg_id = int(eng.assessment_package_id or 1)
    cat_id = 900_000 + 98115
    if await test_db_session.get(QuestionnaireCategory, cat_id) is None:
        test_db_session.add(
            QuestionnaireCategory(category_id=cat_id, category_key="cat_os", display_name="Cat", status="active")
        )
    await test_db_session.flush()
    test_db_session.add(AssessmentPackageCategory(package_id=pkg_id, category_id=cat_id, display_order=1))
    inst = AssessmentInstance(
        user_id=user.user_id,
        package_id=pkg_id,
        engagement_id=eng.engagement_id,
        status="completed",
        assigned_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
    )
    test_db_session.add(inst)
    await test_db_session.flush()
    test_db_session.add(
        AssessmentCategoryProgress(
            assessment_instance_id=inst.assessment_instance_id,
            category_id=cat_id,
            status="complete",
            is_submitted=True,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98115, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    questionnaire = response.json()["data"]["questionnaire_status"][0]
    assert questionnaire["status"] == "COMPLETED"
    assert questionnaire["assessment_instance_id"] == int(inst.assessment_instance_id)


@pytest.mark.asyncio
async def test_onboard_status_questionnaire_in_progress(async_client, test_db_session):
    user = User(user_id=98116, phone="9811600000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98116, user=user, onboard=True)
    pkg_id = int(eng.assessment_package_id or 1)
    cat_id = 900_000 + 98116
    test_db_session.add(
        QuestionnaireCategory(category_id=cat_id, category_key="cat_os2", display_name="Cat2", status="active")
    )
    await test_db_session.flush()
    test_db_session.add(AssessmentPackageCategory(package_id=pkg_id, category_id=cat_id, display_order=1))
    inst = AssessmentInstance(
        user_id=user.user_id,
        package_id=pkg_id,
        engagement_id=eng.engagement_id,
        status="active",
        assigned_at=datetime.now(timezone.utc),
    )
    test_db_session.add(inst)
    await test_db_session.flush()
    q_id = 900_000 + 98116
    test_db_session.add(
        QuestionnaireDefinition(
            question_id=q_id,
            question_key="q_os_in_prog",
            question_text="Q",
            question_type="text",
            status="active",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=inst.assessment_instance_id,
            question_id=q_id,
            category_ids=[cat_id],
            answer={"v": "draft"},
            is_carried_forward=False,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(engagement_code=eng.engagement_code),
        headers=_auth_headers(98116, engagement_code=eng.engagement_code),
    )
    assert response.status_code == 200
    assert response.json()["data"]["questionnaire_status"][0]["status"] == "IN_PROGRESS"


@pytest.mark.asyncio
async def test_onboard_status_carried_forward_only_not_started(async_client, test_db_session):
    user = User(user_id=98117, phone="9811700000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98117, user=user, onboard=True)
    pkg_id = int(eng.assessment_package_id or 1)
    inst = AssessmentInstance(
        user_id=user.user_id,
        package_id=pkg_id,
        engagement_id=eng.engagement_id,
        status="active",
        assigned_at=datetime.now(timezone.utc),
    )
    test_db_session.add(inst)
    await test_db_session.flush()
    q_id = 900_000 + 98117
    cat_id = 900_000 + 98117
    test_db_session.add(
        QuestionnaireDefinition(
            question_id=q_id,
            question_key="q_os_cf",
            question_text="Q",
            question_type="text",
            status="active",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=inst.assessment_instance_id,
            question_id=q_id,
            category_ids=[cat_id],
            answer={"v": "old"},
            is_carried_forward=True,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98117, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    assert response.json()["data"]["questionnaire_status"][0]["status"] == "NOT_STARTED"


@pytest.mark.asyncio
async def test_onboard_status_camp_scope_multiple_engagements(async_client, test_db_session):
    user = User(user_id=98118, phone="9811800000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    camp_no = 9_811_800_000
    _eng1, camp_code = await _seed_engagement_bundle(
        test_db_session, seed=98118, user=user, onboard=True, camp_no=camp_no, engagement_code="EN0098118A"
    )
    await _seed_engagement_bundle(
        test_db_session,
        seed=98119,
        camp_no=camp_no,
        engagement_code="EN0098118B",
        user=None,
        onboard=False,
    )
    await test_db_session.commit()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98118, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    assert response.json()["data"]["onboarding_status"][0]["is_participant"] is True


@pytest.mark.asyncio
async def test_onboard_status_rate_limited(async_client, test_db_session):
    user = User(user_id=98120, phone="9812000000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98120, user=user)
    await test_db_session.commit()

    url = _url(camp_code=camp_code or "")
    headers = _auth_headers(98120, camp_code=camp_code or "")
    last_status = 200
    for _ in range(11):
        last_status = (await async_client.get(url, headers=headers)).status_code
    assert last_status == 429


@pytest.mark.asyncio
async def test_onboard_send_otp_creates_unknown_user(async_client, test_db_session):
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98121)
    await test_db_session.commit()

    previous_bypass = settings.ALLOW_BYPASS_OTP
    previous_code = settings.BYPASS_OTP
    settings.ALLOW_BYPASS_OTP = True
    settings.BYPASS_OTP = "654321"
    try:
        send = await async_client.post(
            "/users/onboard/send-otp",
            json={"phone": "9812100000", "camp_code": camp_code},
        )
        assert send.status_code == 200, send.text
        body = send.json()["data"]
        assert "session_id" in body
        assert body["masked_phone"]

        created = (
            await test_db_session.execute(select(User).where(User.phone == "9812100000"))
        ).scalar_one()
        assert created.first_name == "Unknown"
        assert created.last_name is not None
        assert len(created.last_name) == 8

        verify = await async_client.post(
            "/users/onboard/verify-otp",
            json={
                "session_id": body["session_id"],
                "otp": "654321",
                "camp_code": camp_code,
            },
        )
        assert verify.status_code == 200, verify.text
        verify_data = verify.json()["data"]
        assert verify_data["user_id"] == int(created.user_id)
        tokens = verify_data["tokens"]
        assert tokens["access_token"]
        assert tokens["refresh_token"]
        assert tokens["token_type"] == "bearer"

        status = await async_client.get(
            _url(camp_code=camp_code or ""),
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        assert status.status_code == 200
        profiles = status.json()["data"]["profiles"]
        assert len(profiles) == 1
        assert profiles[0]["first_name"] == "Unknown"
        assert profiles[0]["phone"] == "9812100000"

        refresh = await async_client.post(
            "/auth/refresh-token",
            json={"refresh_token": tokens["refresh_token"]},
        )
        assert refresh.status_code == 200, refresh.text
        new_access = refresh.json()["data"]["tokens"]["access_token"]
        status_after_refresh = await async_client.get(
            _url(camp_code=camp_code or ""),
            headers={"Authorization": f"Bearer {new_access}"},
        )
        assert status_after_refresh.status_code == 200
    finally:
        settings.ALLOW_BYPASS_OTP = previous_bypass
        settings.BYPASS_OTP = previous_code


@pytest.mark.asyncio
async def test_onboard_send_otp_reuses_existing_user(async_client, test_db_session):
    user = User(
        user_id=98122,
        phone="9812200000",
        first_name="Existing",
        last_name="Person",
        status="active",
        age=30,
    )
    test_db_session.add(user)
    _eng, camp_code = await _seed_engagement_bundle(test_db_session, seed=98122, user=user)
    await test_db_session.commit()

    send = await async_client.post(
        "/users/onboard/send-otp",
        json={"phone": "9812200000", "camp_code": camp_code},
    )
    assert send.status_code == 200, send.text

    refreshed = await test_db_session.get(User, 98122)
    assert refreshed is not None
    assert refreshed.first_name == "Existing"
    assert refreshed.last_name == "Person"


@pytest.mark.asyncio
async def test_onboard_status_unpaid_enrolled_no_assessment_instance_id(async_client, test_db_session):
    user = User(user_id=98123, phone="9812300000", status="active", age=30)
    test_db_session.add(user)
    await test_db_session.flush()
    _eng, camp_code = await _seed_engagement_bundle(
        test_db_session,
        seed=98123,
        user=user,
        onboard=True,
        participant_paid=False,
    )
    await test_db_session.commit()

    before = (
        await test_db_session.execute(
            select(AssessmentInstance).where(
                AssessmentInstance.user_id == user.user_id,
                AssessmentInstance.engagement_id == _eng.engagement_id,
            )
        )
    ).scalars().all()

    response = await async_client.get(
        _url(camp_code=camp_code or ""),
        headers=_auth_headers(98123, camp_code=camp_code or ""),
    )
    assert response.status_code == 200
    questionnaire = response.json()["data"]["questionnaire_status"][0]
    assert questionnaire["status"] == "NOT_STARTED"
    assert questionnaire["assessment_instance_id"] is None

    after = (
        await test_db_session.execute(
            select(AssessmentInstance).where(
                AssessmentInstance.user_id == user.user_id,
                AssessmentInstance.engagement_id == _eng.engagement_id,
            )
        )
    ).scalars().all()
    assert len(after) == len(before)
