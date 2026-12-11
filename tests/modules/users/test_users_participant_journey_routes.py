"""Tests for employee participant journey (assessment + questionnaire read APIs)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from core.config import settings
from core.security import create_jwt_token
from modules.assessments.models import AssessmentInstance, AssessmentPackage, AssessmentPackageCategory
from modules.employee.models import Employee
from modules.engagements.models import Engagement
from modules.organizations.models import Organization
from modules.diagnostics.models import DiagnosticPackage
from modules.questionnaire.models import (
    QuestionnaireCategory,
    QuestionnaireCategoryQuestion,
    QuestionnaireDefinition,
    QuestionnaireResponse,
)
from modules.reports.models import IndividualHealthReport
from modules.users.models import User


def _auth_header(employee_id: int) -> dict[str, str]:
    from tests.helpers.auth import employee_auth_header
    return employee_auth_header(employee_id)


async def _has_package_category(session, *, package_id: int, category_id: int) -> bool:
    q = await session.execute(
        select(AssessmentPackageCategory.id).where(
            AssessmentPackageCategory.package_id == package_id,
            AssessmentPackageCategory.category_id == category_id,
        )
    )
    return q.scalar_one_or_none() is not None


async def _has_category_question(session, *, category_id: int, question_id: int) -> bool:
    q = await session.execute(
        select(QuestionnaireCategoryQuestion.id).where(
            QuestionnaireCategoryQuestion.category_id == category_id,
            QuestionnaireCategoryQuestion.question_id == question_id,
        )
    )
    return q.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_participant_journey_requires_employee(async_client, test_db_session):
    test_db_session.add(User(user_id=9600, phone="96000000000", status="active", age=30))
    await test_db_session.commit()

    response = await async_client.get("/users/9600/participant-journey", headers=_auth_header(9600))
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_participant_journey_summary_user_not_found(async_client, test_db_session):
    test_db_session.add(User(user_id=9601, phone="96010000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=9601, name="Employee 9601", phone="0000009601", email="employee9601@test.example", role="admin", status="active"))
    await test_db_session.commit()

    response = await async_client.get("/users/999999/participant-journey", headers=_auth_header(9601))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_participant_journey_summary_invalid_pagination(async_client, test_db_session):
    test_db_session.add(User(user_id=9602, phone="96020000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=9602, name="Employee 9602", phone="0000009602", email="employee9602@test.example", role="admin", status="active"))
    test_db_session.add(User(user_id=9603, phone="96030000000", status="active", age=30))
    await test_db_session.commit()

    response = await async_client.get("/users/9603/participant-journey?page=0", headers=_auth_header(9602))
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_participant_journey_summary_returns_instance_and_counts(async_client, test_db_session):
    test_db_session.add(User(user_id=9610, phone="96100000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=9610, name="Employee 9610", phone="0000009610", email="employee9610@test.example", role="admin", status="active"))

    if await test_db_session.get(DiagnosticPackage, 9699) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9699,
                reference_id="REF1",
                package_name="Diag Package",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )

    test_db_session.add(User(user_id=9611, phone="96110000000", status="active", age=25))
    # Flush to ensure `users` row exists before inserting `assessment_instances`.
    await test_db_session.flush()
    if await test_db_session.get(Organization, 9611) is None:
        test_db_session.add(
            Organization(organization_id=9611, name="O1", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9611) is None:
        test_db_session.add(
            AssessmentPackage(package_id=9611, package_code="PJ1", display_name="PJ Package", status="active")
        )
    # Flush FK parents before inserting Engagement (depends on organization_id + assessment_package_id).
    await test_db_session.flush()
    if await test_db_session.get(Engagement, 9611) is None:
        test_db_session.add(
            Engagement(
                engagement_id=9611,
                engagement_name="Camp 9611",
                organization_id=9611,
                engagement_code="PJ9611",
                engagement_type="doctor",
                assessment_package_id=9611,
                diagnostic_package_id=9699,
                city="Pune",
                slot_duration=30,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status="active",
            )
        )
    # Flush dependent rows so FKs exist before inserting AssessmentInstance.
    await test_db_session.flush()
    inst = AssessmentInstance(
        user_id=9611,
        package_id=9611,
        engagement_id=9611,
        status="active",
        assigned_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    test_db_session.add(inst)
    await test_db_session.flush()

    if await test_db_session.get(QuestionnaireCategory, 9611) is None:
        test_db_session.add(
            QuestionnaireCategory(category_id=9611, category_key="cat_pj", display_name="Cat PJ", status="active")
        )
    # Flush so questionnaire_categories rows exist before assessment_package_categories.
    await test_db_session.flush()
    if await test_db_session.get(QuestionnaireDefinition, 9611) is None:
        test_db_session.add(
            QuestionnaireDefinition(
                question_id=9611,
                question_key="q_pj",
                question_text="Q text",
                question_type="text",
                status="active",
            )
        )
    # Flush so questionnaire_definitions exists before linking rows.
    await test_db_session.flush()
    if not await _has_category_question(test_db_session, category_id=9611, question_id=9611):
        test_db_session.add(QuestionnaireCategoryQuestion(category_id=9611, question_id=9611, display_order=1))
    if not await _has_package_category(test_db_session, package_id=9611, category_id=9611):
        test_db_session.add(AssessmentPackageCategory(package_id=9611, category_id=9611, display_order=1))
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=inst.assessment_instance_id,
            question_id=9611,
            category_id=9611,
            answer={"v": "draft"},
            submitted_at=None,
        )
    )
    if await test_db_session.get(QuestionnaireDefinition, 9612) is None:
        test_db_session.add(
            QuestionnaireDefinition(
                question_id=9612,
                question_key="q_pj_b",
                question_text="Q b",
                question_type="text",
                status="active",
            )
        )
    # Flush so questionnaire_definitions exists before linking rows.
    await test_db_session.flush()
    if not await _has_category_question(test_db_session, category_id=9611, question_id=9612):
        test_db_session.add(QuestionnaireCategoryQuestion(category_id=9611, question_id=9612, display_order=2))
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=inst.assessment_instance_id,
            question_id=9612,
            category_id=9611,
            answer={"v": "done"},
            submitted_at=datetime.now(timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=9611,
            user_id=9611,
            engagement_id=9611,
            assessment_instance_id=inst.assessment_instance_id,
            report_url="https://example.com/bio-ai/9611",
            diagnostic_report_url="https://supershyft.com/reports/AbCdEfGhIjKlMnOp.pdf",
        )
    )
    await test_db_session.commit()

    response = await async_client.get("/users/9611/participant-journey", headers=_auth_header(9610))
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["total"] == 1
    instances = body["data"]["instances"]
    assert len(instances) == 1
    row = instances[0]
    assert row["assessment_instance_id"] == inst.assessment_instance_id
    assert row["engagement_code"] == "PJ9611"
    assert row["package_code"] == "PJ1"
    q = row["questionnaire"]
    assert q["response_count"] == 2
    assert q["draft_count"] == 1
    assert q["submitted_count"] == 1
    assert q["categories_touched"] == 1
    assert row["has_blood_report_url"] is True
    assert row["has_bio_ai_report_url"] is True

    # JRN-2: a temporary MetSights-hosted PDF is not a ready Bio AI report.
    await test_db_session.execute(
        text("update individual_health_report set report_url = :u where report_id = 9611"),
        {"u": "https://storages.metsights.com/reports/ABC_User_MHR.pdf"},
    )
    await test_db_session.commit()
    response = await async_client.get("/users/9611/participant-journey", headers=_auth_header(9610))
    assert response.json()["data"]["instances"][0]["has_bio_ai_report_url"] is False


@pytest.mark.asyncio
async def test_participant_journey_detail_not_found_for_wrong_user(async_client, test_db_session):
    test_db_session.add(User(user_id=9620, phone="96200000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=9620, name="Employee 9620", phone="0000009620", email="employee9620@test.example", role="admin", status="active"))
    test_db_session.add(User(user_id=9621, phone="96210000000", status="active", age=30))
    test_db_session.add(User(user_id=9622, phone="96220000000", status="active", age=30))
    # Flush so FK parent rows exist before inserting AssessmentInstance.
    await test_db_session.flush()
    if await test_db_session.get(Organization, 9621) is None:
        test_db_session.add(
            Organization(organization_id=9621, name="O2", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9621) is None:
        test_db_session.add(
            AssessmentPackage(package_id=9621, package_code="PJ2", display_name="PJ2", status="active")
        )
    # Flush FK parents before inserting Engagement/AssessmentInstance.
    await test_db_session.flush()

    if await test_db_session.get(DiagnosticPackage, 9700) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9700,
                reference_id="REF1",
                package_name="Diag Package",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )

    if await test_db_session.get(Engagement, 9621) is None:
        test_db_session.add(
            Engagement(
                engagement_id=9621,
                engagement_name="E2",
                organization_id=9621,
                engagement_code="PJ9621",
                engagement_type="doctor",
                assessment_package_id=9621,
                diagnostic_package_id=9700,
                city="Pune",
                slot_duration=30,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status="active",
            )
        )
    # Flush so engagement exists before inserting AssessmentInstance.
    await test_db_session.flush()
    inst = AssessmentInstance(
        user_id=9621,
        package_id=9621,
        engagement_id=9621,
        status="active",
        assigned_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    test_db_session.add(inst)
    await test_db_session.commit()

    url = f"/users/9622/participant-journey/{inst.assessment_instance_id}"
    response = await async_client.get(url, headers=_auth_header(9620))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_participant_journey_detail_returns_categories_and_answer_state(async_client, test_db_session):
    test_db_session.add(User(user_id=9630, phone="96300000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=9630, name="Employee 9630", phone="0000009630", email="employee9630@test.example", role="admin", status="active"))
    test_db_session.add(User(user_id=9631, phone="96310000000", status="active", age=30))
    # Flush so `users` row exists before inserting AssessmentInstance.
    await test_db_session.flush()
    if await test_db_session.get(Organization, 9631) is None:
        test_db_session.add(
            Organization(organization_id=9631, name="O3", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9631) is None:
        test_db_session.add(
            AssessmentPackage(package_id=9631, package_code="PJ3", display_name="PJ3", status="active")
        )
    # Flush FK parents so AssessmentInstance insert doesn't violate package FK.
    await test_db_session.flush()

    if await test_db_session.get(DiagnosticPackage, 9701) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9701,
                reference_id="REF1",
                package_name="Diag Package",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )

    if await test_db_session.get(Engagement, 9631) is None:
        test_db_session.add(
            Engagement(
                engagement_id=9631,
                engagement_name="E3",
                organization_id=9631,
                engagement_code="PJ9631",
                engagement_type="doctor",
                assessment_package_id=9631,
                diagnostic_package_id=9701,
                city="Pune",
                slot_duration=30,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status="active",
            )
        )
    # Flush engagement FK parents before inserting AssessmentInstance.
    await test_db_session.flush()
    inst = AssessmentInstance(
        user_id=9631,
        package_id=9631,
        engagement_id=9631,
        status="active",
        assigned_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    test_db_session.add(inst)
    await test_db_session.flush()

    if await test_db_session.get(QuestionnaireCategory, 9631) is None:
        test_db_session.add(
            QuestionnaireCategory(category_id=9631, category_key="cat3", display_name="Cat 3", status="active")
        )
    # Flush questionnaire_categories before inserting assessment_package_categories.
    await test_db_session.flush()
    if await test_db_session.get(QuestionnaireDefinition, 9631) is None:
        test_db_session.add(
            QuestionnaireDefinition(
                question_id=9631,
                question_key="q3",
                question_text="Question three",
                question_type="text",
                status="active",
            )
        )
    # Flush so questionnaire_definitions exists before linking rows.
    await test_db_session.flush()
    if not await _has_category_question(test_db_session, category_id=9631, question_id=9631):
        test_db_session.add(QuestionnaireCategoryQuestion(category_id=9631, question_id=9631, display_order=1))
    if not await _has_package_category(test_db_session, package_id=9631, category_id=9631):
        test_db_session.add(AssessmentPackageCategory(package_id=9631, category_id=9631, display_order=1))
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=inst.assessment_instance_id,
            question_id=9631,
            category_id=9631,
            answer="hello",
            submitted_at=datetime.now(timezone.utc),
        )
    )
    await test_db_session.commit()

    url = f"/users/9631/participant-journey/{inst.assessment_instance_id}"
    response = await async_client.get(url, headers=_auth_header(9630))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["user_id"] == 9631
    assert data["package"]["package_code"] == "PJ3"
    assert len(data["categories"]) == 1
    qs = data["categories"][0]["questions"]
    assert len(qs) == 1
    assert qs[0]["answer_state"] == "submitted"
    assert qs[0]["answer"] == "hello"


@pytest.mark.asyncio
async def test_participant_journey_summary_includes_imported_answers_without_progress_row(
    async_client, test_db_session
):
    """Metsights import can write responses before a progress row exists.

    The journey table must still report has_responses so admin icons are not stuck
    on "not started".
    """
    test_db_session.add(User(user_id=9640, phone="96400000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(Employee(employee_id=9640, name="Employee 9640", phone="0000009640", email="employee9640@test.example", role="admin", status="active"))
    test_db_session.add(User(user_id=9641, phone="96410000000", status="active", age=25))
    await test_db_session.flush()

    if await test_db_session.get(DiagnosticPackage, 9702) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9702,
                reference_id="REF9640",
                package_name="Diag Package",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )
    if await test_db_session.get(Organization, 9641) is None:
        test_db_session.add(
            Organization(organization_id=9641, name="O9641", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9641) is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=9641,
                package_code="PJ_MS",
                display_name="Metsights Pro",
                assessment_type_code="2",
                status="active",
            )
        )
    await test_db_session.flush()
    if await test_db_session.get(Engagement, 9641) is None:
        test_db_session.add(
            Engagement(
                engagement_id=9641,
                engagement_name="Camp 9641",
                organization_id=9641,
                engagement_code="PJ9641",
                engagement_type="doctor",
                assessment_package_id=9641,
                diagnostic_package_id=9702,
                city="Pune",
                slot_duration=30,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status="active",
            )
        )
    await test_db_session.flush()

    inst = AssessmentInstance(
        user_id=9641,
        package_id=9641,
        engagement_id=9641,
        status="active",
        assigned_at=datetime.now(timezone.utc),
        completed_at=None,
    )
    test_db_session.add(inst)
    await test_db_session.flush()

    if await test_db_session.get(QuestionnaireCategory, 9641) is None:
        test_db_session.add(
            QuestionnaireCategory(
                category_id=9641,
                category_key="pj_ms_blood",
                display_name="Blood Parameters",
                category_of="metsights",
                status="active",
            )
        )
    await test_db_session.flush()
    if await test_db_session.get(QuestionnaireDefinition, 9641) is None:
        test_db_session.add(
            QuestionnaireDefinition(
                question_id=9641,
                question_key="pj_haemoglobin",
                question_text="Haemoglobin",
                question_type="scale",
                status="active",
            )
        )
    if await test_db_session.get(QuestionnaireDefinition, 9642) is None:
        test_db_session.add(
            QuestionnaireDefinition(
                question_id=9642,
                question_key="pj_lh_value",
                question_text="LH value",
                question_type="scale",
                is_required=True,
                status="active",
            )
        )
    await test_db_session.flush()
    if not await _has_category_question(test_db_session, category_id=9641, question_id=9641):
        test_db_session.add(QuestionnaireCategoryQuestion(category_id=9641, question_id=9641, display_order=1))
    if not await _has_category_question(test_db_session, category_id=9641, question_id=9642):
        test_db_session.add(QuestionnaireCategoryQuestion(category_id=9641, question_id=9642, display_order=2))
    if not await _has_package_category(test_db_session, package_id=9641, category_id=9641):
        test_db_session.add(AssessmentPackageCategory(package_id=9641, category_id=9641, display_order=1))
    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=inst.assessment_instance_id,
            question_id=9641,
            category_ids=[9641],
            answer={"value": 15.5, "unit": "g/dL"},
        )
    )
    await test_db_session.commit()

    response = await async_client.get("/users/9641/participant-journey", headers=_auth_header(9640))
    assert response.status_code == 200
    instances = response.json()["data"]["instances"]
    assert len(instances) == 1
    progress = instances[0]["category_progress"]
    blood = next((p for p in progress if p["category_key"] == "pj_ms_blood"), None)
    assert blood is not None
    assert blood["category_of"] == "metsights"
    assert blood["has_responses"] is True
    assert blood["status"] == "incomplete"
    unanswered = blood.get("unanswered") or []
    assert any(q["question_key"] == "pj_lh_value" for q in unanswered)
    assert all(q["question_key"] != "pj_haemoglobin" for q in unanswered)


@pytest.mark.asyncio
async def test_participant_journey_copy_questionnaires_success(async_client, test_db_session):
    test_db_session.add(User(user_id=9660, phone="96600000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=9660,
            name="Employee 9660",
            phone="0000009660",
            email="employee9660@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(User(user_id=9661, phone="96610000000", status="active", age=30))
    await test_db_session.flush()

    if await test_db_session.get(DiagnosticPackage, 9766) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9766,
                reference_id="REF9766",
                package_name="Diag",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )
    if await test_db_session.get(Organization, 9661) is None:
        test_db_session.add(
            Organization(organization_id=9661, name="O9661", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9661) is None:
        test_db_session.add(
            AssessmentPackage(
                package_id=9661,
                package_code="PJ_COPY",
                display_name="Copy Package",
                assessment_type_code="1",
                status="active",
            )
        )
    await test_db_session.flush()

    for eid, code in ((9661, "PJCOPY1"), (9662, "PJCOPY2")):
        if await test_db_session.get(Engagement, eid) is None:
            test_db_session.add(
                Engagement(
                    engagement_id=eid,
                    engagement_name=f"Camp {eid}",
                    organization_id=9661,
                    engagement_code=code,
                    engagement_type="doctor",
                    assessment_package_id=9661,
                    diagnostic_package_id=9766,
                    city="Pune",
                    slot_duration=30,
                    start_date=date(2026, 1, 1),
                    end_date=date(2026, 12, 31),
                    status="active",
                )
            )
    await test_db_session.flush()

    if await test_db_session.get(QuestionnaireCategory, 9661) is None:
        test_db_session.add(
            QuestionnaireCategory(
                category_id=9661,
                category_key="physical-measurement",
                display_name="Anthropometry",
                category_of="metsights",
                status="active",
            )
        )
    await test_db_session.flush()
    if await test_db_session.get(QuestionnaireDefinition, 9661) is None:
        test_db_session.add(
            QuestionnaireDefinition(
                question_id=9661,
                question_key="height_cm",
                question_text="Height",
                question_type="text",
                status="active",
            )
        )
    await test_db_session.flush()
    if not await _has_category_question(test_db_session, category_id=9661, question_id=9661):
        test_db_session.add(QuestionnaireCategoryQuestion(category_id=9661, question_id=9661, display_order=1))
    if not await _has_package_category(test_db_session, package_id=9661, category_id=9661):
        test_db_session.add(AssessmentPackageCategory(package_id=9661, category_id=9661, display_order=1))

    source_inst = AssessmentInstance(
        user_id=9661,
        package_id=9661,
        engagement_id=9661,
        status="active",
        assigned_at=datetime.now(timezone.utc),
    )
    dest_inst = AssessmentInstance(
        user_id=9661,
        package_id=9661,
        engagement_id=9662,
        status="active",
        assigned_at=datetime.now(timezone.utc),
    )
    test_db_session.add(source_inst)
    test_db_session.add(dest_inst)
    await test_db_session.flush()

    test_db_session.add(
        QuestionnaireResponse(
            assessment_instance_id=source_inst.assessment_instance_id,
            question_id=9661,
            category_ids=[9661],
            answer="175",
        )
    )
    await test_db_session.commit()

    url = (
        f"/users/9661/participant-journey/{dest_inst.assessment_instance_id}/copy-questionnaires"
    )
    response = await async_client.post(
        url,
        headers=_auth_header(9660),
        json={"source_assessment_instance_id": source_inst.assessment_instance_id},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["copied_count"] >= 1
    assert "physical-measurement" in data["category_keys_used"]

    dest_responses = await test_db_session.execute(
        select(QuestionnaireResponse).where(
            QuestionnaireResponse.assessment_instance_id == dest_inst.assessment_instance_id
        )
    )
    assert len(dest_responses.scalars().all()) >= 1


@pytest.mark.asyncio
async def test_participant_journey_copy_questionnaires_rejects_same_instance(async_client, test_db_session):
    test_db_session.add(User(user_id=9670, phone="96700000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=9670,
            name="Employee 9670",
            phone="0000009670",
            email="employee9670@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(User(user_id=9671, phone="96710000000", status="active", age=30))
    await test_db_session.flush()
    if await test_db_session.get(DiagnosticPackage, 9771) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9771,
                reference_id="REF9771",
                package_name="Diag",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )
    if await test_db_session.get(Organization, 9671) is None:
        test_db_session.add(
            Organization(organization_id=9671, name="O9671", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9671) is None:
        test_db_session.add(
            AssessmentPackage(package_id=9671, package_code="PJ9671", display_name="P", status="active")
        )
    await test_db_session.flush()
    if await test_db_session.get(Engagement, 9671) is None:
        test_db_session.add(
            Engagement(
                engagement_id=9671,
                engagement_name="E9671",
                organization_id=9671,
                engagement_code="PJ9671",
                engagement_type="doctor",
                assessment_package_id=9671,
                diagnostic_package_id=9771,
                city="Pune",
                slot_duration=30,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status="active",
            )
        )
    await test_db_session.flush()
    inst = AssessmentInstance(
        user_id=9671,
        package_id=9671,
        engagement_id=9671,
        status="active",
        assigned_at=datetime.now(timezone.utc),
    )
    test_db_session.add(inst)
    await test_db_session.commit()

    iid = inst.assessment_instance_id
    response = await async_client.post(
        f"/users/9671/participant-journey/{iid}/copy-questionnaires",
        headers=_auth_header(9670),
        json={"source_assessment_instance_id": iid},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_participant_journey_copy_questionnaires_rejects_completed_dest(async_client, test_db_session):
    test_db_session.add(User(user_id=9680, phone="96800000000", status="active", age=30))
    await test_db_session.flush()
    test_db_session.add(
        Employee(
            employee_id=9680,
            name="Employee 9680",
            phone="0000009680",
            email="employee9680@test.example",
            role="admin",
            status="active",
        )
    )
    test_db_session.add(User(user_id=9681, phone="96810000000", status="active", age=30))
    await test_db_session.flush()
    if await test_db_session.get(DiagnosticPackage, 9781) is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=9781,
                reference_id="REF9781",
                package_name="Diag",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )
    if await test_db_session.get(Organization, 9681) is None:
        test_db_session.add(
            Organization(organization_id=9681, name="O9681", organization_type="corporate", status="active")
        )
    if await test_db_session.get(AssessmentPackage, 9681) is None:
        test_db_session.add(
            AssessmentPackage(package_id=9681, package_code="PJ9681", display_name="P", status="active")
        )
    await test_db_session.flush()
    for eid, code in ((9681, "PJ9681A"), (9682, "PJ9681B")):
        if await test_db_session.get(Engagement, eid) is None:
            test_db_session.add(
                Engagement(
                    engagement_id=eid,
                    engagement_name=f"E{eid}",
                    organization_id=9681,
                    engagement_code=code,
                    engagement_type="doctor",
                    assessment_package_id=9681,
                    diagnostic_package_id=9781,
                    city="Pune",
                    slot_duration=30,
                    start_date=date(2026, 1, 1),
                    end_date=date(2026, 12, 31),
                    status="active",
                )
            )
    await test_db_session.flush()
    dest = AssessmentInstance(
        user_id=9681,
        package_id=9681,
        engagement_id=9681,
        status="completed",
        assigned_at=datetime.now(timezone.utc),
        completed_at=datetime.now(timezone.utc),
    )
    source = AssessmentInstance(
        user_id=9681,
        package_id=9681,
        engagement_id=9682,
        status="active",
        assigned_at=datetime.now(timezone.utc),
    )
    test_db_session.add(dest)
    test_db_session.add(source)
    await test_db_session.commit()

    response = await async_client.post(
        f"/users/9681/participant-journey/{dest.assessment_instance_id}/copy-questionnaires",
        headers=_auth_header(9680),
        json={"source_assessment_instance_id": source.assessment_instance_id},
    )
    assert response.status_code == 422

