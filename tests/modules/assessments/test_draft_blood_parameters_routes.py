"""Tests for POST /assessments/{id}/metsights/draft-blood-parameters."""

from __future__ import annotations

from datetime import date, time, timedelta

import pytest
from sqlalchemy import select

from core.config import settings
from core.security import create_jwt_token
from modules.assessments.models import (
    AssessmentCategoryProgress,
    AssessmentInstance,
    AssessmentPackage,
    AssessmentPackageCategory,
)
from modules.employee.models import Employee
from modules.questionnaire.models import (
    QuestionnaireCategory,
    QuestionnaireCategoryQuestion,
    QuestionnaireDefinition,
    QuestionnaireOption,
    QuestionnaireResponse,
)
from modules.engagements.models import EngagementParticipant, ParticipantBloodBooking
from modules.reports.blood_parameters_read_service import build_parameter_value_map
from modules.users.models import User
from tests.modules.questionnaire.test_questionnaire_user_routes import _ensure_test_engagement, _seed_user


def _auth_header(user_id: int) -> dict[str, str]:
    from tests.helpers.auth import user_auth_header
    return user_auth_header(user_id)


def _employee_auth_header(employee_id: int) -> dict[str, str]:
    from tests.helpers.auth import employee_auth_header
    return employee_auth_header(employee_id)


async def _seed_participant_blood(
    test_db_session,
    *,
    user_id: int,
    engagement_id: int = 1,
    blood_parameters: object,
    booking_id: str | None = None,
) -> None:
    participant = EngagementParticipant(
        engagement_id=engagement_id,
        user_id=user_id,
        booked_by_user_id=user_id,
    )
    test_db_session.add(participant)
    await test_db_session.flush()
    test_db_session.add(
        ParticipantBloodBooking(
            engagement_participant_id=participant.engagement_participant_id,
            collection_date=date.today(),
            collection_time=time(9, 0),
            booking_id=booking_id or f"BOOK-DRAFT-{user_id}",
            blood_parameters=blood_parameters,
        )
    )


async def _seed_employee(test_db_session, *, user_id: int, employee_id: int):
    test_db_session.add(User(user_id=user_id, phone=f"{user_id}000000", age=30, status="active"))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=employee_id, name=f"Employee {employee_id}", phone=str(employee_id).zfill(10)[:15], email=f"employee{employee_id}@test.example", role="admin", status="active"))
    await test_db_session.commit()


async def _seed_blood_category(
    test_db_session,
    *,
    category_id: int,
    category_key: str,
    question_id: int,
    question_key: str,
    option_id: int,
    mapping_id: int,
    unit_code: str = "0",
    unit_display: str = "mg/dL",
    unitless: bool = False,
):
    test_db_session.add(
        QuestionnaireCategory(
            category_id=category_id,
            category_key=category_key,
            display_name=category_key,
            category_of="metsights",
            status="active",
        )
    )
    test_db_session.add(
        QuestionnaireDefinition(
            question_id=question_id,
            question_key=question_key,
            question_text=question_key,
            question_type="scale",
            is_required=False,
            status="active",
        )
    )
    await test_db_session.flush()
    if not unitless:
        test_db_session.add(
            QuestionnaireOption(
                option_id=option_id,
                question_id=question_id,
                option_value=unit_code,
                display_name=unit_display,
            )
        )
    else:
        test_db_session.add(
            QuestionnaireOption(
                option_id=option_id,
                question_id=question_id,
                option_value="0",
                display_name="ratio",
            )
        )
    test_db_session.add(
        QuestionnaireCategoryQuestion(
            id=mapping_id,
            category_id=category_id,
            question_id=question_id,
            display_order=1,
        )
    )


async def _seed_basic_setup(
    test_db_session,
    *,
    user_id: int,
    package_id: int,
    assessment_id: int,
    category_id: int = 77001,
    question_id: int = 77001,
    option_id: int = 77001,
    mapping_id: int = 77001,
    question_key: str = "glucose_fasting",
    package_code: str = "METSIGHTS_BASIC",
    metsights_record_id: str | None = "MS-DRAFT-01",
    status: str = "active",
    link_blood_category: bool = True,
    blood_parameters=None,
    report_id: int = 77001,
):
    await _ensure_test_engagement(test_db_session)
    await _seed_user(test_db_session, user_id=user_id)

    test_db_session.add(
        AssessmentPackage(
            package_id=package_id,
            package_code=package_code,
            display_name=package_code,
            assessment_type_code=(
                "1"
                if package_code in ("METSIGHTS_BASIC", "METSIGHTS_ESSENTIALS")
                else "2"
            ),
            status="active",
        )
    )
    await test_db_session.flush()

    await _seed_blood_category(
        test_db_session,
        category_id=category_id,
        category_key="blood-parameters",
        question_id=question_id,
        question_key=question_key,
        option_id=option_id,
        mapping_id=mapping_id,
        unit_code="0" if question_key == "glucose_fasting" else "1",
        unit_display="mg/dL" if question_key == "glucose_fasting" else "ng/mL",
    )

    if link_blood_category:
        test_db_session.add(AssessmentPackageCategory(package_id=package_id, category_id=category_id, display_order=1))

    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=assessment_id,
            user_id=user_id,
            package_id=package_id,
            engagement_id=1,
            status=status,
            metsights_record_id=metsights_record_id,
        )
    )
    await test_db_session.flush()

    if blood_parameters is not None:
        await _seed_participant_blood(
            test_db_session,
            user_id=user_id,
            engagement_id=1,
            blood_parameters=blood_parameters,
            booking_id=f"BOOK-DRAFT-{assessment_id}",
        )
    await test_db_session.commit()


def test_build_parameter_value_map_grouped():
    blob = [
        {
            "group_name": "Metabolic",
            "test_count": 1,
            "tests": [
                {
                    "test_id": 1,
                    "parameter_key": "glucose_fasting",
                    "value": 91.0,
                    "unit": "mg/dL",
                }
            ],
        }
    ]
    assert build_parameter_value_map(blob) == {"glucose_fasting": (91.0, "mg/dL")}


def test_build_parameter_value_map_canonical():
    blob = {
        "source": "healthians",
        "ingested_at": "2026-01-01",
        "parameters": {"glucose_fasting": {"value": 88.0, "unit": "mg/dL"}},
    }
    assert build_parameter_value_map(blob) == {"glucose_fasting": (88.0, "mg/dL")}


def test_build_parameter_value_map_legacy_flat():
    blob = {"glucose_fasting": 90.0, "glucose_fasting_unit": "0", "is_complete": True}
    assert build_parameter_value_map(blob) == {"glucose_fasting": (90.0, "0")}


@pytest.mark.asyncio
async def test_draft_blood_parameters_requires_auth(async_client):
    response = await async_client.post("/assessments/1/metsights/draft-blood-parameters")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_draft_blood_parameters_not_found_for_other_user(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66001,
        package_id=66001,
        assessment_id=66001,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 91.0, "unit": "mg/dL"}],
            }
        ],
    )
    await _seed_user(test_db_session, user_id=66002)

    response = await async_client.post(
        "/assessments/66001/metsights/draft-blood-parameters",
        headers=_auth_header(66002),
    )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_draft_blood_parameters_rejects_non_metsights_package(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66003,
        package_id=66003,
        assessment_id=66003,
        package_code="MY_FITNESS_PRINT",
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 91.0, "unit": "mg/dL"}],
            }
        ],
    )

    response = await async_client.post(
        "/assessments/66003/metsights/draft-blood-parameters",
        headers=_auth_header(66003),
    )
    assert response.status_code == 422
    assert "not eligible" in response.json()["message"]


@pytest.mark.asyncio
async def test_draft_blood_parameters_requires_package_category_link(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66004,
        package_id=66004,
        assessment_id=66004,
        link_blood_category=False,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 91.0, "unit": "mg/dL"}],
            }
        ],
    )

    response = await async_client.post(
        "/assessments/66004/metsights/draft-blood-parameters",
        headers=_auth_header(66004),
    )
    assert response.status_code == 422
    assert "not linked" in response.json()["message"]


@pytest.mark.asyncio
async def test_draft_blood_parameters_requires_metsights_record_id(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66005,
        package_id=66005,
        assessment_id=66005,
        metsights_record_id=None,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 91.0, "unit": "mg/dL"}],
            }
        ],
    )

    response = await async_client.post(
        "/assessments/66005/metsights/draft-blood-parameters",
        headers=_auth_header(66005),
    )
    assert response.status_code == 422
    assert "Metsights record id" in response.json()["message"]


@pytest.mark.asyncio
async def test_draft_blood_parameters_requires_blood_report(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66006,
        package_id=66006,
        assessment_id=66006,
        blood_parameters=None,
    )

    response = await async_client.post(
        "/assessments/66006/metsights/draft-blood-parameters",
        headers=_auth_header(66006),
    )
    assert response.status_code == 422
    assert "Blood parameters report" in response.json()["message"]


@pytest.mark.asyncio
async def test_draft_blood_parameters_rejects_completed_assessment(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66007,
        package_id=66007,
        assessment_id=66007,
        status="completed",
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 91.0, "unit": "mg/dL"}],
            }
        ],
    )

    response = await async_client.post(
        "/assessments/66007/metsights/draft-blood-parameters",
        headers=_auth_header(66007),
    )
    assert response.status_code == 422
    assert "already completed" in response.json()["message"]


@pytest.mark.asyncio
async def test_draft_blood_parameters_allow_completed_for_internal_cron(test_db_session):
    from modules.assessments.dependencies import get_assessments_service

    await _seed_basic_setup(
        test_db_session,
        user_id=66071,
        package_id=66071,
        assessment_id=66071,
        category_id=77071,
        question_id=77071,
        option_id=77071,
        mapping_id=77071,
        report_id=77071,
        status="completed",
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [
                    {
                        "test_id": 1,
                        "parameter_key": "glucose_fasting",
                        "value": 92.0,
                        "unit": "mg/dL",
                    }
                ],
            }
        ],
    )

    service = get_assessments_service()
    result = await service.draft_blood_parameters_from_report(
        test_db_session,
        user_id=66071,
        assessment_instance_id=66071,
        allow_completed=True,
    )
    assert result["responses_drafted"] == 1

    rows = (
        await test_db_session.execute(
            select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == 66071)
        )
    ).scalars().all()
    assert len(rows) == 1

@pytest.mark.asyncio
async def test_draft_blood_parameters_basic_writes_draft_responses(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66008,
        package_id=66008,
        assessment_id=66008,
        category_id=77008,
        question_id=77008,
        option_id=77008,
        mapping_id=77008,
        report_id=77008,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [
                    {
                        "test_id": 1,
                        "parameter_key": "glucose_fasting",
                        "value": 91.5,
                        "unit": "mg/dL",
                    }
                ],
            }
        ],
    )

    response = await async_client.post(
        "/assessments/66008/metsights/draft-blood-parameters",
        headers=_auth_header(66008),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["assessment_instance_id"] == 66008
    assert body["package_code"] == "METSIGHTS_BASIC"
    assert body["responses_drafted"] == 1
    assert body["categories"][0]["category"] == "blood-parameters"
    assert body["categories"][0]["responses_drafted"] == 1

    result = await test_db_session.execute(
        select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == 66008)
    )
    rows = list(result.scalars().all())
    assert len(rows) == 1
    assert rows[0].question_id == 77008
    assert rows[0].answer == {"value": 91.5, "unit": "0"}
    assert 77008 in (rows[0].category_ids or [])


@pytest.mark.asyncio
async def test_draft_blood_parameters_essentials_package_writes_healthians_values(
    test_db_session,
    monkeypatch,
):
    """Prod package_code METSIGHTS_ESSENTIALS must draft from Healthians like Basic."""
    from types import SimpleNamespace

    from modules.assessments.dependencies import get_assessments_service

    blood_blob = [
        {
            "group_name": "Thyroid",
            "test_count": 1,
            "tests": [
                {
                    "test_id": 1,
                    "parameter_key": "triiodothyronine",
                    "value": 1.15,
                    "unit": "ng/ml",
                }
            ],
        }
    ]

    async def _fake_get_current_report_root(db, *, user_id, engagement_id):
        return SimpleNamespace(blood_parameters=blood_blob)

    monkeypatch.setattr(
        "modules.assessments.service.get_current_report_root",
        _fake_get_current_report_root,
    )

    await _seed_basic_setup(
        test_db_session,
        user_id=66108,
        package_id=66108,
        assessment_id=66108,
        category_id=77108,
        question_id=77110,
        option_id=77111,
        mapping_id=77112,
        report_id=77108,
        question_key="triiodothyronine",
        package_code="METSIGHTS_ESSENTIALS",
        blood_parameters=None,
    )
    await test_db_session.commit()

    service = get_assessments_service()
    result = await service.draft_blood_parameters_from_report(
        test_db_session,
        user_id=66108,
        assessment_instance_id=66108,
        allow_completed=True,
    )
    assert result["package_code"] == "METSIGHTS_ESSENTIALS"
    assert result["responses_drafted"] >= 1

    result = await test_db_session.execute(
        select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == 66108)
    )
    rows = list(result.scalars().all())
    assert len(rows) == 1
    assert rows[0].answer == {"value": 1.15, "unit": "1"}


@pytest.mark.asyncio
async def test_draft_blood_parameters_overwrites_existing_as_draft(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66009,
        package_id=66009,
        assessment_id=66009,
        category_id=77009,
        question_id=77009,
        option_id=77009,
        mapping_id=77009,
        report_id=77009,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 100.0, "unit": "mg/dL"}],
            }
        ],
    )
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=66009,
            question_id=77009,
            category_ids=[77009],
            answer={"value": 50.0, "unit": "0"},
        )
    )
    await test_db_session.commit()

    response = await async_client.post(
        "/assessments/66009/metsights/draft-blood-parameters",
        headers=_auth_header(66009),
    )
    assert response.status_code == 200
    assert response.json()["data"]["responses_drafted"] == 1

    result = await test_db_session.execute(
        select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == 66009)
    )
    row = result.scalar_one()
    assert row.answer == {"value": 100.0, "unit": "0"}


async def _seed_submitted_blood_answer(test_db_session, *, n: int, prior_answer: dict) -> None:
    await _seed_basic_setup(
        test_db_session,
        user_id=n,
        package_id=n,
        assessment_id=n,
        category_id=n,
        question_id=n,
        option_id=n,
        mapping_id=n,
        report_id=n,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 100.0, "unit": "mg/dL"}],
            }
        ],
    )
    test_db_session.add(
        QuestionnaireResponse(assessment_instance_id=n, question_id=n, category_ids=[n], answer=prior_answer)
    )
    test_db_session.add(
        AssessmentCategoryProgress(assessment_instance_id=n, category_id=n, status="complete", is_submitted=True)
    )
    await test_db_session.commit()


async def _is_submitted(test_db_session, n: int) -> bool:
    test_db_session.expire_all()
    row = (
        await test_db_session.execute(
            select(AssessmentCategoryProgress).where(AssessmentCategoryProgress.assessment_instance_id == n)
        )
    ).scalar_one()
    return bool(row.is_submitted)


@pytest.mark.asyncio
async def test_redraft_with_changed_values_clears_submitted_flag(async_client, test_db_session):
    """JRN-5: new blood values after a push must be pushed again, so is_submitted is cleared."""
    n = 66019
    await _seed_submitted_blood_answer(test_db_session, n=n, prior_answer={"value": 50.0, "unit": "0"})

    response = await async_client.post(
        f"/assessments/{n}/metsights/draft-blood-parameters", headers=_auth_header(n)
    )
    assert response.status_code == 200, response.text
    assert await _is_submitted(test_db_session, n) is False


@pytest.mark.asyncio
async def test_redraft_with_same_values_keeps_submitted_flag(async_client, test_db_session):
    n = 66029
    await _seed_submitted_blood_answer(test_db_session, n=n, prior_answer={"value": 100.0, "unit": "0"})

    response = await async_client.post(
        f"/assessments/{n}/metsights/draft-blood-parameters", headers=_auth_header(n)
    )
    assert response.status_code == 200, response.text
    assert await _is_submitted(test_db_session, n) is True


@pytest.mark.asyncio
async def test_draft_blood_parameters_pro_drafts_both_categories(async_client, test_db_session):
    await _ensure_test_engagement(test_db_session)
    uid = 66010
    await _seed_user(test_db_session, user_id=uid)

    pkg_id = 66010
    aid = 66010
    blood_cat_id = 77010
    adv_cat_id = 77011
    blood_qid = 77010
    adv_qid = 77011

    test_db_session.add(
        AssessmentPackage(
            package_id=pkg_id,
            package_code="METSIGHTS_PRO",
            display_name="Metsights Pro",
            assessment_type_code="2",
            status="active",
        )
    )
    await test_db_session.flush()

    await _seed_blood_category(
        test_db_session,
        category_id=blood_cat_id,
        category_key="blood-parameters",
        question_id=blood_qid,
        question_key="glucose_fasting",
        option_id=77010,
        mapping_id=77010,
    )
    await _seed_blood_category(
        test_db_session,
        category_id=adv_cat_id,
        category_key="advanced-blood-parameters",
        question_id=adv_qid,
        question_key="vitamin_d",
        option_id=77011,
        mapping_id=77011,
        unit_display="ng/mL",
    )
    test_db_session.add(AssessmentPackageCategory(package_id=pkg_id, category_id=blood_cat_id, display_order=1))
    test_db_session.add(AssessmentPackageCategory(package_id=pkg_id, category_id=adv_cat_id, display_order=2))
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=aid,
            user_id=uid,
            package_id=pkg_id,
            engagement_id=1,
            status="active",
            metsights_record_id="MS-PRO-DRAFT",
        )
    )
    await _seed_participant_blood(
        test_db_session,
        user_id=uid,
        engagement_id=1,
        blood_parameters=[
            {
                "group_name": "Labs",
                "test_count": 2,
                "tests": [
                    {"parameter_key": "glucose_fasting", "value": 95.0, "unit": "mg/dL"},
                    {"parameter_key": "vitamin_d", "value": 32.0, "unit": "ng/mL"},
                ],
            }
        ],
        booking_id=f"BOOK-PRO-DRAFT-{aid}",
    )
    await test_db_session.commit()

    response = await async_client.post(
        f"/assessments/{aid}/metsights/draft-blood-parameters",
        headers=_auth_header(uid),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["package_code"] == "METSIGHTS_PRO"
    assert body["responses_drafted"] == 2
    assert {c["category"] for c in body["categories"]} == {
        "blood-parameters",
        "advanced-blood-parameters",
    }

    result = await test_db_session.execute(
        select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == aid)
    )
    rows = list(result.scalars().all())
    assert len(rows) == 2
    by_qid = {int(r.question_id): r for r in rows}
    assert by_qid[blood_qid].answer == {"value": 95.0, "unit": "0"}
    assert blood_cat_id in (by_qid[blood_qid].category_ids or [])
    assert by_qid[adv_qid].answer == {"value": 32.0, "unit": "0"}
    assert adv_cat_id in (by_qid[adv_qid].category_ids or [])


@pytest.mark.asyncio
async def test_draft_blood_parameters_falls_back_to_engagement_report(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66011,
        package_id=66011,
        assessment_id=66011,
        category_id=77012,
        question_id=77012,
        option_id=77012,
        mapping_id=77012,
        blood_parameters=None,
    )
    await _seed_participant_blood(
        test_db_session,
        user_id=66011,
        engagement_id=1,
        blood_parameters={
            "source": "healthians",
            "ingested_at": "2026-01-01",
            "parameters": {"glucose_fasting": {"value": 77.0, "unit": "mg/dL"}},
        },
        booking_id="BOOK-DRAFT-66011-FALLBACK",
    )
    await test_db_session.commit()

    response = await async_client.post(
        "/assessments/66011/metsights/draft-blood-parameters",
        headers=_auth_header(66011),
    )
    assert response.status_code == 200
    assert response.json()["data"]["responses_drafted"] == 1

    result = await test_db_session.execute(
        select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == 66011)
    )
    row = result.scalar_one()
    assert row.answer == {"value": 77.0, "unit": "0"}


@pytest.mark.asyncio
async def test_draft_blood_parameters_employee_can_draft_for_participant(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66012,
        package_id=66012,
        assessment_id=66012,
        category_id=77013,
        question_id=77013,
        option_id=77013,
        mapping_id=77013,
        report_id=77013,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 82.0, "unit": "mg/dL"}],
            }
        ],
    )
    await _seed_employee(test_db_session, user_id=66013, employee_id=66013)

    response = await async_client.post(
        "/assessments/66012/metsights/draft-blood-parameters",
        headers=_employee_auth_header(66013),
    )
    assert response.status_code == 200
    assert response.json()["data"]["responses_drafted"] == 1

    result = await test_db_session.execute(
        select(QuestionnaireResponse).where(QuestionnaireResponse.assessment_instance_id == 66012)
    )
    row = result.scalar_one()
    assert row.answer == {"value": 82.0, "unit": "0"}


@pytest.mark.asyncio
async def test_draft_blood_parameters_employee_allows_completed(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66016,
        package_id=66016,
        assessment_id=66016,
        category_id=77016,
        question_id=77016,
        option_id=77016,
        mapping_id=77016,
        report_id=77016,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 88.0, "unit": "mg/dL"}],
            }
        ],
    )
    from modules.assessments.models import AssessmentInstance

    inst = await test_db_session.get(AssessmentInstance, 66016)
    inst.status = "completed"
    await test_db_session.commit()
    await _seed_employee(test_db_session, user_id=66017, employee_id=66017)

    response = await async_client.post(
        "/assessments/66016/metsights/draft-blood-parameters",
        headers=_employee_auth_header(66017),
    )
    assert response.status_code == 200
    assert response.json()["data"]["responses_drafted"] == 1


@pytest.mark.asyncio
async def test_list_engagement_assessment_instances(async_client, test_db_session):
    await _seed_basic_setup(
        test_db_session,
        user_id=66014,
        package_id=66014,
        assessment_id=66014,
        category_id=77014,
        question_id=77014,
        option_id=77014,
        mapping_id=77014,
        report_id=77014,
        blood_parameters=[
            {
                "group_name": "Metabolic",
                "test_count": 1,
                "tests": [{"parameter_key": "glucose_fasting", "value": 80.0, "unit": "mg/dL"}],
            }
        ],
    )
    await _seed_employee(test_db_session, user_id=66015, employee_id=66015)

    response = await async_client.get(
        "/engagements/1/assessment-instances",
        headers=_employee_auth_header(66015),
    )
    assert response.status_code == 200
    rows = response.json()["data"]
    assert any(r["assessment_instance_id"] == 66014 for r in rows)
    match = next(r for r in rows if r["assessment_instance_id"] == 66014)
    assert match["package_code"] == "METSIGHTS_BASIC"
    assert match["user_id"] == 66014

    filtered = await async_client.get(
        "/engagements/1/assessment-instances",
        headers=_employee_auth_header(66015),
        params={"package_id": 66014},
    )
    assert filtered.status_code == 200
    filtered_rows = filtered.json()["data"]
    assert len(filtered_rows) == 1
    assert filtered_rows[0]["assessment_instance_id"] == 66014
