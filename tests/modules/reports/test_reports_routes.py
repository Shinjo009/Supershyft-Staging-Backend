"""Integration tests for reports routes."""

from __future__ import annotations

from modules.bioai_report.pdf_registration import BioAiPermanentReportResult
from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.config import settings
from core.exceptions import AppError
from core.security import create_jwt_token
from modules.assessments.models import AssessmentInstance, AssessmentPackage
from modules.assessments.repository import AssessmentsRepository
from modules.audit.repository import AuditRepository
from modules.audit.service import AuditService
from modules.engagements.blood_booking_enums import BloodBookingRelation, BloodBookingStatus
from modules.engagements.models import Engagement, EngagementParticipant, ParticipantBloodBooking
from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageTestGroup,
    DiagnosticTestGroup,
    DiagnosticTestGroupTest,
    HealthParameter,
)
from modules.diagnostics.schemas import (
    HealthParameterResponse,
    PackageTestsResponse,
    ParameterType,
    TestGroupResponse as DiagnosticTestGroupResponse,
)
from modules.questionnaire.healthy_habits_service import HealthyHabitsService
from modules.questionnaire.models import (
    QuestionnaireCategory,
    QuestionnaireDefinition,
    QuestionnaireOption,
    QuestionnaireResponse,
)
from modules.questionnaire.repository import QuestionnaireRepository
from modules.reports.dependencies import get_reports_service
from modules.reports.models import IndividualHealthReport, ReportsUserSyncState
from modules.reports.repository import ReportsRepository
from modules.reports.service import ReportsService
from modules.users.models import User


def _auth_header(user_id: int) -> dict[str, str]:
    from tests.helpers.auth import user_auth_header
    return user_auth_header(user_id)


class _FakeMetsightsService:
    def __init__(
        self,
        payload,
        should_fail: bool = False,
        report_payload=None,
        pdf_payload=None,
        fetch_collections_payload=None,
    ):
        self.payload = payload
        self.should_fail = should_fail
        self.calls = 0
        self.report_payload = report_payload
        self.report_calls = 0
        self.pdf_payload = pdf_payload
        self.pdf_calls = 0
        self.fetch_collections_payload = fetch_collections_payload
        self.fetch_collections_calls = 0

    async def get_blood_parameters(self, *, record_id: str):
        self.calls += 1
        if self.should_fail:
            raise AssertionError("Metsights should not be called in this test")
        return self.payload

    async def get_report(self, *, record_id: str, assessment_type_code: str | None = None):
        self.report_calls += 1
        if self.report_payload is None:
            raise AssertionError("get_report was not expected in this test")
        return self.report_payload

    async def get_report_pdf(self, *, record_id: str, assessment_type_code: str | None = None):
        self.pdf_calls += 1
        if self.pdf_payload is None:
            raise AssertionError("get_report_pdf was not expected in this test")
        if self.should_fail:
            raise AssertionError("Metsights should not be called in this test")
        return self.pdf_payload

    async def get_fetch_collections(self, *, record_id: str):
        self.fetch_collections_calls += 1
        if self.fetch_collections_payload is None:
            raise AssertionError("get_fetch_collections was not expected in this test")
        if self.should_fail:
            raise AssertionError("Metsights should not be called in this test")
        return self.fetch_collections_payload


class _FailingMetsightsSyncService:
    async def import_category_from_metsights(self, *args, **kwargs):
        raise RuntimeError("simulated metsights sync failure")


class _OkMetsightsSyncService:
    def __init__(self):
        self.calls: list[dict] = []

    async def import_category_from_metsights(self, *args, **kwargs):
        self.calls.append(kwargs)
        return {"status": "ok"}


class _AppErrorMetsightsSyncService:
    async def import_category_from_metsights(self, *args, **kwargs):
        raise AppError(
            status_code=422,
            error_code="INVALID_STATE",
            message="simulated metsights category missing",
        )


class _FailingMetsightsService:
    async def get_blood_parameters(self, *, record_id: str):
        raise RuntimeError("simulated metsights failure")

    async def get_report_pdf(self, *, record_id: str, assessment_type_code: str | None = None):
        raise RuntimeError("simulated metsights failure")

    async def get_fetch_collections(self, *, record_id: str):
        raise RuntimeError("simulated metsights failure")


class _FakeDiagnosticsService:
    def __init__(self):
        self._payload = PackageTestsResponse(
            diagnostic_package_id=1,
            groups=[
                DiagnosticTestGroupResponse(
                    group_id=10,
                    group_name="Blood parameters",
                    group_key="blood_parameters",
                    test_count=2,
                    display_order=1,
                    tests=[
                        HealthParameterResponse(
                            test_id=1,
                            parameter_type=ParameterType.TEST,
                            test_name="Haemoglobin (Hb)",
                            parameter_key="haemoglobin",
                            unit="g/dL",
                            meaning=None,
                            low_risk_lower_range_male=13.0,
                            low_risk_higher_range_male=17.0,
                            low_risk_lower_range_female=12.0,
                            low_risk_higher_range_female=16.0,
                            causes_when_high=None,
                            causes_when_low=None,
                            effects_when_high=None,
                            effects_when_low=None,
                            what_to_do_when_low=None,
                            what_to_do_when_high=None,
                            is_available=True,
                            display_order=1,
                        ),
                        HealthParameterResponse(
                            test_id=2,
                            parameter_type=ParameterType.TEST,
                            test_name="Glucose (fasting)",
                            parameter_key="glucose_fasting",
                            unit="mg/dL",
                            meaning=None,
                            low_risk_lower_range_male=70.0,
                            low_risk_higher_range_male=110.0,
                            low_risk_lower_range_female=70.0,
                            low_risk_higher_range_female=110.0,
                            causes_when_high=None,
                            causes_when_low=None,
                            effects_when_high=None,
                            effects_when_low=None,
                            what_to_do_when_low=None,
                            what_to_do_when_high=None,
                            is_available=True,
                            display_order=2,
                        ),
                    ],
                )
            ],
        )

    async def get_package_tests(self, db, *, package_id: int) -> PackageTestsResponse:
        # Keep response static for tests; package_id is irrelevant here.
        return self._payload

    async def get_health_parameter_by_parameter_key(self, db, *, parameter_key: str):
        return None

    async def list_parameters(self, db, *, parameter_type=None):
        tests: list[HealthParameterResponse] = []
        for group in self._payload.groups:
            tests.extend(group.tests)
        return tests


class _HealthiansDiagnosticsService(_FakeDiagnosticsService):
    def __init__(self):
        super().__init__()
        base_test = self._payload.groups[0].tests[0]
        self._payload.groups[0].tests[0] = HealthParameterResponse(
            **{**base_test.model_dump(), "healthians_parameter_key": "1018"}
        )


async def _fake_healthians_access_token() -> str:
    return "fake-token"


async def _fake_healthians_digital_value(access_token: str, booking_id: str) -> dict:
    assert access_token == "fake-token"
    assert booking_id == "1387716654555"
    return {
        "data": [
            {
                "customer_name": "Jane Doe",
                "digital_data": [
                    {
                        "parameter_id": "1018",
                        "value": "13.2",
                        "unit": "g/dL",
                        "min_range": "12",
                        "max_range": "15",
                        "test_name": "Hemoglobin Hb",
                    }
                ],
            }
        ]
    }


async def _seed_glucose_questionnaire_response(
    test_db_session,
    *,
    assessment_instance_id: int,
    value: float = 91.0,
    category_id: int = 88002,
    question_id: int = 88002,
    option_id: int = 88002,
    response_id: int = 88002,
):
    test_db_session.add(
        QuestionnaireCategory(
            category_id=category_id,
            category_key="blood-parameters",
            display_name="Blood Parameters",
            category_of="metsights",
            status="active",
        )
    )
    test_db_session.add(
        QuestionnaireDefinition(
            question_id=question_id,
            question_key="glucose_fasting",
            question_text="Glucose fasting",
            question_type="scale",
            status="active",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        QuestionnaireOption(
            option_id=option_id,
            question_id=question_id,
            option_value="0",
            display_name="mg/dL",
        )
    )
    test_db_session.add(
        QuestionnaireResponse(
            response_id=response_id,
            assessment_instance_id=assessment_instance_id,
            question_id=question_id,
            category_ids=[category_id],
            answer={"value": value, "unit": "0"},
        )
    )
    await test_db_session.flush()


async def _seed_assessment(
    test_db_session,
    *,
    assessment_id: int,
    user_id: int,
    engagement_id: int,
    record_id: str | None,
    diagnostic_package_id: int = 1,
    diagnostic_provider: str = "healthians",
    participant_booking_id: str | None = None,
    user_gender: str = "male",
    package_code: str | None = None,
    assessment_type_code: str | None = None,
):
    await test_db_session.execute(
        text(
            "INSERT INTO diagnostic_package (diagnostic_package_id, reference_id, package_name, diagnostic_provider, status) "
            "VALUES (:pid, :ref, :pname, :provider, 1) "
            "ON CONFLICT (diagnostic_package_id) DO UPDATE SET "
            "status = EXCLUDED.status, diagnostic_provider = EXCLUDED.diagnostic_provider"
        ),
        {
            "pid": diagnostic_package_id,
            "ref": f"REF{diagnostic_package_id}",
            "pname": f"Diag Package {diagnostic_package_id}",
            "provider": diagnostic_provider,
        },
    )
    test_db_session.add(
        User(
            user_id=user_id,
            phone=f"{user_id}000000",
            first_name="Jane",
            last_name="Doe",
            age=30,
            gender=user_gender,
            status="active",
        )
    )
    pkg_code = package_code if package_code is not None else f"P{assessment_id}"
    pkg_id = assessment_id % 1000
    atype_sql = (
        ", assessment_type_code = EXCLUDED.assessment_type_code"
        if assessment_type_code is not None
        else ""
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO assessment_packages (package_id, package_code, display_name, status"
            f"{', assessment_type_code' if assessment_type_code is not None else ''}) "
            f"VALUES (:pkg_id, :pcode, :dname, 1"
            f"{', :atype' if assessment_type_code is not None else ''}) "
            f"ON CONFLICT (package_id) DO UPDATE SET package_code = EXCLUDED.package_code, "
            f"display_name = EXCLUDED.display_name, status = EXCLUDED.status{atype_sql}"
        ),
        {
            "pkg_id": pkg_id,
            "pcode": pkg_code,
            "dname": f"Package {assessment_id}",
            **({"atype": assessment_type_code} if assessment_type_code is not None else {}),
        },
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=engagement_id,
            engagement_code=f"ENG{engagement_id}",
            assessment_package_id=pkg_id,
            diagnostic_package_id=diagnostic_package_id,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=assessment_id,
            user_id=user_id,
            package_id=assessment_id % 1000,
            engagement_id=engagement_id,
            status="completed",
            metsights_record_id=record_id,
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime.now(timezone.utc),
        )
    )
    if participant_booking_id is not None:
        ep_id = assessment_id + 100000
        test_db_session.add(
            EngagementParticipant(
                engagement_participant_id=ep_id,
                engagement_id=engagement_id,
                user_id=user_id,
            )
        )
        await test_db_session.flush()
        test_db_session.add(
            ParticipantBloodBooking(
                engagement_participant_id=ep_id,
                booking_id=participant_booking_id,
                relation=BloodBookingRelation.primary.value,
                status=BloodBookingStatus.active.value,
            )
        )
    await test_db_session.commit()


async def _seed_participant_blood_params(
    test_db_session,
    *,
    engagement_participant_id: int,
    engagement_id: int,
    user_id: int,
    blood_parameters: dict,
):
    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=engagement_participant_id,
            engagement_id=engagement_id,
            user_id=user_id,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        ParticipantBloodBooking(
            engagement_participant_id=engagement_participant_id,
            relation=BloodBookingRelation.primary.value,
            status=BloodBookingStatus.active.value,
            blood_parameters=blood_parameters,
            collected_at=datetime.now(timezone.utc),
        )
    )
    await test_db_session.flush()


async def _seed_diagnostic_package_with_groups(
    test_db_session,
    *,
    package_id: int,
    package_name: str,
    groups: list[tuple[str, str, list[tuple[str, str, str]]]],
) -> None:
    """groups: (group_name, group_key, [(test_name, parameter_key, unit), ...])."""
    test_db_session.add(
        DiagnosticPackage(
            diagnostic_package_id=package_id,
            package_name=package_name,
            status="active",
        )
    )
    await test_db_session.flush()
    for group_index, (group_name, group_key, tests) in enumerate(groups):
        group = DiagnosticTestGroup(
            group_name=group_name,
            group_key=group_key,
            display_order=group_index,
        )
        test_db_session.add(group)
        await test_db_session.flush()
        test_db_session.add(
            DiagnosticPackageTestGroup(
                diagnostic_package_id=package_id,
                group_id=group.group_id,
                display_order=group_index,
            )
        )
        for test_index, (test_name, parameter_key, unit) in enumerate(tests):
            parameter = HealthParameter(
                test_name=test_name,
                parameter_type="test",
                parameter_key=parameter_key,
                unit=unit,
            )
            test_db_session.add(parameter)
            await test_db_session.flush()
            test_db_session.add(
                DiagnosticTestGroupTest(
                    group_id=group.group_id,
                    test_id=parameter.test_id,
                    display_order=test_index,
                )
            )
    await test_db_session.flush()


def _flatten_grouped_trend_parameters(grouped_engagement: dict) -> list[dict]:
    parameters: list[dict] = []
    for test_group in grouped_engagement.get("test_groups") or []:
        parameters.extend(test_group.get("parameters") or [])
    return sorted(parameters, key=lambda row: row.get("parameter_key") or "")


@pytest.mark.asyncio
async def test_get_blood_parameters_returns_cached_without_metsights(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98001,
        user_id=3801,
        engagement_id=4801,
        record_id="ABC1234DEF56",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70001,
            user_id=3801,
            engagement_id=4801,
            assessment_instance_id=98001,
            blood_parameters={"haemoglobin": 13.2, "haemoglobin_unit": "g/dL"},
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={"haemoglobin": 99}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/98001/blood-parameters", headers=_auth_header(3801))
    assert response.status_code == 200
    data = response.json()["data"]
    haemoglobin_test = next(t for g in data for t in g["tests"] if t["parameter_key"] == "haemoglobin")
    assert haemoglobin_test["value"] == 13.2
    assert haemoglobin_test["unit"] == "g/dL"
    assert haemoglobin_test["lower_range"] == 13.0
    assert haemoglobin_test["higher_range"] == 17.0
    assert fake_metsights.calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_blood_parameters_uses_participant_booking_without_fetch_collections(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98004,
        user_id=3804,
        engagement_id=4804,
        record_id="PARTICIPANTBOOK1",
        diagnostic_package_id=98004,
        diagnostic_provider="healthians",
        participant_booking_id="1387716654555",
    )

    fake_metsights = _FakeMetsightsService(
        payload={
            "reference_id": "should-not-be-used",
            "provider": {"code": "Healthians"},
        },
        should_fail=True,
    )
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_HealthiansDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        questionnaire_repository=QuestionnaireRepository(),
        healthians_get_access_token=_fake_healthians_access_token,
        healthians_get_booking_digital_value=_fake_healthians_digital_value,
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/98004/blood-parameters", headers=_auth_header(3804))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    haemoglobin_test = next(t for g in data for t in g["tests"] if t["parameter_key"] == "haemoglobin")
    assert haemoglobin_test["value"] == 13.2
    assert haemoglobin_test["unit"] == "g/dL"
    assert fake_metsights.fetch_collections_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_blood_parameters_fetches_and_caches_on_miss(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98002,
        user_id=3802,
        engagement_id=4802,
        record_id="XYZ1234DEF56",
    )
    await _seed_glucose_questionnaire_response(
        test_db_session,
        assessment_instance_id=98002,
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={"glucose_fasting": 99}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        questionnaire_repository=QuestionnaireRepository(),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/98002/blood-parameters?load_from=metsights",
        headers=_auth_header(3802),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    glucose_test = next(t for g in body for t in g["tests"] if t["parameter_key"] == "glucose_fasting")
    assert glucose_test["value"] == 91
    assert glucose_test["unit"] == "mg/dL"
    assert glucose_test["lower_range"] == 70.0
    assert glucose_test["higher_range"] == 110.0
    assert fake_metsights.calls == 0

    # load_from=metsights does not save to DB
    saved = await test_db_session.execute(
        select(IndividualHealthReport).where(IndividualHealthReport.assessment_instance_id == 98002)
    )
    report = saved.scalar_one_or_none()
    assert report is None
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_blood_parameters_provider_falls_back_to_questionnaire_without_record_id(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98003,
        user_id=3803,
        engagement_id=4803,
        record_id=None,
    )
    await _seed_glucose_questionnaire_response(
        test_db_session,
        assessment_instance_id=98003,
        category_id=88003,
        question_id=88003,
        option_id=88003,
        response_id=88003,
    )
    await test_db_session.commit()

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={}, should_fail=True),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        questionnaire_repository=QuestionnaireRepository(),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/98003/blood-parameters", headers=_auth_header(3803))
    assert response.status_code == 200
    body = response.json()["data"]
    glucose_test = next(t for g in body for t in g["tests"] if t["parameter_key"] == "glucose_fasting")
    assert glucose_test["value"] == 91
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_bio_ai_pdf_returns_cached_without_metsights(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98101,
        user_id=38101,
        engagement_id=48101,
        record_id="PDFCACHED1",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=71001,
            user_id=38101,
            engagement_id=48101,
            assessment_instance_id=98101,
            blood_parameters={"haemoglobin": 13.0, "haemoglobin_unit": "g/dL"},
            report_url="https://cdn.example.com/cached.pdf",
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/98101/bio-ai/pdf", headers=_auth_header(38101))
    assert response.status_code == 200
    assert response.json()["data"] == {
        "assessment_id": 98101,
        "report_url": "https://cdn.example.com/cached.pdf",
    }
    assert fake_metsights.pdf_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_bio_ai_pdf_fetches_and_caches_on_miss(
    async_client,
    fastapi_app,
    test_db_session,
    monkeypatch,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98102,
        user_id=38102,
        engagement_id=48102,
        record_id="PDFMISS02",
        assessment_type_code="2",
    )
    fake_metsights = _FakeMetsightsService(
        payload={},
        pdf_payload={"file": "https://cdn.metsights.com/reports/PDFMISS02.pdf"},
    )

    async def _fake_register(*args, **kwargs):
        return BioAiPermanentReportResult(report_url="https://bio-ai-reports.supershyft.com/r/PDFMISS02slug")

    monkeypatch.setattr(
        "modules.reports.service.register_permanent_bio_ai_report_url",
        _fake_register,
    )

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    r1 = await async_client.get("/reports/98102/bio-ai/pdf", headers=_auth_header(38102))
    assert r1.status_code == 200
    assert r1.json()["data"]["report_url"] == "https://bio-ai-reports.supershyft.com/r/PDFMISS02slug"
    assert fake_metsights.pdf_calls == 0

    r2 = await async_client.get("/reports/98102/bio-ai/pdf", headers=_auth_header(38102))
    assert r2.status_code == 200

    saved = await test_db_session.execute(
        select(IndividualHealthReport).where(IndividualHealthReport.assessment_instance_id == 98102)
    )
    report = saved.scalar_one_or_none()
    assert report is not None
    assert report.report_url == "https://bio-ai-reports.supershyft.com/r/PDFMISS02slug"
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_bio_ai_pdf_requires_metsights_record_id(
    async_client,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98103,
        user_id=38103,
        engagement_id=48103,
        record_id=None,
        assessment_type_code="2",
    )
    response = await async_client.get("/reports/98103/bio-ai/pdf", headers=_auth_header(38103))
    assert response.status_code == 422
    assert response.json() == {
        "error_code": "INVALID_STATE",
        "message": "Metsights record id is missing for this assessment",
    }


@pytest.mark.asyncio
async def test_get_bio_ai_pdf_wrong_user_returns_404(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98104,
        user_id=38104,
        engagement_id=48104,
        record_id="PDFWRONG04",
        assessment_type_code="2",
    )
    test_db_session.add(User(user_id=38114, phone="3811400000", age=30, gender="male", status="active"))
    await test_db_session.commit()
    fake_metsights = _FakeMetsightsService(
        payload={},
        pdf_payload={"file": "https://cdn.example.com/x.pdf"},
    )
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/98104/bio-ai/pdf", headers=_auth_header(38114))
    assert response.status_code == 404
    assert response.json()["error_code"] == "ASSESSMENT_NOT_FOUND"
    assert fake_metsights.pdf_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_bio_ai_pdf_fitprint_fetches_pdf(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98105,
        user_id=38105,
        engagement_id=48105,
        record_id="FITPDF05",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )
    fake_metsights = _FakeMetsightsService(
        payload={},
        pdf_payload={"file": "https://cdn.metsights.com/reports/fitness/FITPDF05.pdf"},
    )
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/98105/bio-ai/pdf", headers=_auth_header(38105))
    assert response.status_code == 200
    assert response.json()["data"]["report_url"] == "https://cdn.metsights.com/reports/fitness/FITPDF05.pdf"
    assert fake_metsights.pdf_calls == 1
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_blood_parameter_trends_returns_ordered_points(async_client, test_db_session):
    test_db_session.add(User(user_id=3811, phone="3811000000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=811,
            package_code="P811",
            display_name="Package 811",
            status="active",
        )
    )
    await test_db_session.flush()
    test_db_session.add(Engagement(engagement_id=4811, engagement_code="ENG4811", assessment_package_id=811, diagnostic_package_id=1))
    test_db_session.add(Engagement(engagement_id=4812, engagement_code="ENG4812", assessment_package_id=811, diagnostic_package_id=1))
    test_db_session.add(Engagement(engagement_id=4813, engagement_code="ENG4813", assessment_package_id=811, diagnostic_package_id=1))
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98011,
            user_id=3811,
            package_id=811,
            engagement_id=4811,
            status="completed",
            metsights_record_id="TREND1",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2024, 6, 6, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98012,
            user_id=3811,
            package_id=811,
            engagement_id=4812,
            status="completed",
            metsights_record_id="TREND2",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2024, 12, 26, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98013,
            user_id=3811,
            package_id=811,
            engagement_id=4813,
            status="completed",
            metsights_record_id="TREND3",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2025, 4, 18, tzinfo=timezone.utc),
        )
    )

    test_db_session.add(
        IndividualHealthReport(
            report_id=70111,
            user_id=3811,
            engagement_id=4811,
            assessment_instance_id=98011,
            blood_parameters={"albumin": 3.8, "albumin_unit": "g/dL"},
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70112,
            user_id=3811,
            engagement_id=4812,
            assessment_instance_id=98012,
            blood_parameters={"albumin": 4.1, "albumin_unit": "g/dL"},
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70113,
            user_id=3811,
            engagement_id=4813,
            assessment_instance_id=98013,
            blood_parameters={"albumin": 4.05, "albumin_unit": "g/dL"},
        )
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3811,
            last_synced_assessment_instance_id=98013,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?blood_parameter=albumin",
        headers=_auth_header(3811),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "albumin"
    assert payload["unit"] == "g/dL"
    assert payload["data_points"] == [
        {"date": "2024-06-06", "value": 3.8, "engagement_id": 4811},
        {"date": "2024-12-26", "value": 4.1, "engagement_id": 4812},
        {"date": "2025-04-18", "value": 4.05, "engagement_id": 4813},
    ]


@pytest.mark.asyncio
async def test_get_blood_parameter_trends_dedupes_pro_and_fitprint_per_engagement(
    async_client,
    test_db_session,
):
    pro_id = 138051
    fitprint_id = 138052
    user_id = 138051
    engagement_id = 148051

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="TREND_PRO",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await _add_assessment_instance(
        test_db_session,
        assessment_id=fitprint_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="TREND_FIT",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )

    completed = datetime(2026, 9, 1, tzinfo=timezone.utc)
    for aid in (pro_id, fitprint_id):
        inst = await test_db_session.get(AssessmentInstance, aid)
        inst.completed_at = completed

    test_db_session.add(
        IndividualHealthReport(
            report_id=138551,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
            blood_parameters={"esr_automated": 23.0, "esr_automated_unit": "mm/1st hour"},
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=138552,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=fitprint_id,
            blood_parameters={"esr_automated": 23.0, "esr_automated_unit": "mm/1st hour"},
        )
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=pro_id,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?blood_parameter=esr_automated",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["data_points"] == [
        {"date": "2026-09-01", "value": 23.0, "engagement_id": engagement_id},
    ]


@pytest.mark.asyncio
async def test_persist_provider_blood_writes_primary_not_fitprint(test_db_session, monkeypatch):
    pro_id = 139051
    fitprint_id = 139052
    user_id = 139051
    engagement_id = 149051
    grouped_blood = {"haemoglobin": 14.0, "haemoglobin_unit": "g/dL"}

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="PERSIST_PRO",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await _add_assessment_instance(
        test_db_session,
        assessment_id=fitprint_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="PERSIST_FIT",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=139551,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=fitprint_id,
            blood_parameters={"haemoglobin": 99.0, "haemoglobin_unit": "g/dL"},
        )
    )
    await test_db_session.commit()

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={}),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )

    def fake_build_grouped(raw_customer, package_groups):
        return grouped_blood, raw_customer

    monkeypatch.setattr(
        "modules.reports.service.build_grouped_from_healthians",
        fake_build_grouped,
    )

    await reports_service._persist_provider_blood_data(
        test_db_session,
        individual_report=None,
        user_id=user_id,
        engagement_id=engagement_id,
        assessment_instance_id=pro_id,
        diagnostic_package_id=1,
        raw_customer={"digital_data": []},
    )
    await test_db_session.commit()

    pro_ihr = (
        await test_db_session.execute(
            select(IndividualHealthReport).where(
                IndividualHealthReport.assessment_instance_id == pro_id
            )
        )
    ).scalar_one()
    fit_ihr = (
        await test_db_session.execute(
            select(IndividualHealthReport).where(
                IndividualHealthReport.assessment_instance_id == fitprint_id
            )
        )
    ).scalar_one()

    assert pro_ihr.blood_parameters == grouped_blood
    assert fit_ihr.blood_parameters is None


@pytest.mark.asyncio
async def test_get_blood_parameter_trends_returns_empty_when_no_points(async_client, test_db_session):
    await _seed_assessment(
        test_db_session,
        assessment_id=98021,
        user_id=3821,
        engagement_id=4821,
        record_id="TREND4",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70221,
            user_id=3821,
            engagement_id=4821,
            assessment_instance_id=98021,
            blood_parameters={"haemoglobin": 13.2, "haemoglobin_unit": "g/dL"},
        )
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3821,
            last_synced_assessment_instance_id=98021,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?blood_parameter=albumin",
        headers=_auth_header(3821),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "albumin"
    assert payload["unit"] is None
    assert payload["data_points"] == []


@pytest.mark.asyncio
async def test_get_blood_parameter_trends_stale_returns_cached_and_meta(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98031,
        user_id=3831,
        engagement_id=4831,
        record_id="TREND_STALE",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70331,
            user_id=3831,
            engagement_id=4831,
            assessment_instance_id=98031,
            blood_parameters={"albumin": 3.9, "albumin_unit": "g/dL"},
        )
    )
    await test_db_session.commit()

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={"albumin": 3.9, "albumin_unit": "g/dL"}),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    reports_service.trigger_user_blood_parameters_refresh = lambda *, user_id: None
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/trends?blood_parameter=albumin",
        headers=_auth_header(3831),
    )
    assert response.status_code == 200
    body = response.json()
    payload = body["data"]
    assert payload["parameter"] == "albumin"
    assert payload["unit"] == "g/dL"
    assert payload["data_points"] == [{"date": payload["data_points"][0]["date"], "value": 3.9, "engagement_id": 4831}]
    assert body["meta"]["is_stale"] is True
    assert body["meta"]["sync_status"] == "in_progress"
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_blood_parameter_trends_ignores_fitprint_for_staleness(
    async_client,
    test_db_session,
):
    """FitPrint records have no blood-parameters API; they must not drive trends staleness."""
    test_db_session.add(User(user_id=3855, phone="3855000000", age=30, gender="male", status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=851,
            package_code="MET_PRO",
            display_name="MetSights Pro",
            status="active",
            assessment_type_code="2",
        )
    )
    test_db_session.add(
        AssessmentPackage(
            package_id=852,
            package_code="MY_FITNESS_PRINT",
            display_name="FitPrint",
            status="active",
            assessment_type_code="7",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=5851,
            engagement_code="ENG5851",
            assessment_package_id=851,
            diagnostic_package_id=1,
        )
    )
    test_db_session.add(
        Engagement(
            engagement_id=5852,
            engagement_code="ENG5852",
            assessment_package_id=852,
            diagnostic_package_id=1,
        )
    )
    await test_db_session.flush()
    now = datetime.now(timezone.utc)
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98511,
            user_id=3855,
            package_id=851,
            engagement_id=5851,
            status="completed",
            metsights_record_id="MSREC1",
            assigned_at=now,
            completed_at=now,
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98512,
            user_id=3855,
            package_id=852,
            engagement_id=5852,
            status="completed",
            metsights_record_id="FPREC1",
            assigned_at=now,
            completed_at=now,
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70855,
            user_id=3855,
            engagement_id=5851,
            assessment_instance_id=98511,
            blood_parameters={"albumin": 4.05, "albumin_unit": "g/dL"},
        )
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3855,
            last_synced_assessment_instance_id=98511,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?blood_parameter=albumin",
        headers=_auth_header(3855),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["meta"]["latest_assessment_instance_id"] == 98511
    assert body["meta"]["is_stale"] is False
    assert body["meta"]["sync_status"] == "idle"


@pytest.mark.asyncio
async def test_get_all_blood_parameter_trends_returns_grouped_by_engagement(
    async_client,
    test_db_session,
):
    test_db_session.add(User(user_id=3861, phone="3861000000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=861,
            package_code="P861",
            display_name="Package 861",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=4861,
            engagement_code="ENG4861",
            assessment_package_id=861,
            diagnostic_package_id=1,
        )
    )
    test_db_session.add(
        Engagement(
            engagement_id=4862,
            engagement_code="ENG4862",
            assessment_package_id=861,
            diagnostic_package_id=1,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98061,
            user_id=3861,
            package_id=861,
            engagement_id=4861,
            status="completed",
            metsights_record_id="ALLTREND1",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98062,
            user_id=3861,
            package_id=861,
            engagement_id=4862,
            status="completed",
            metsights_record_id="ALLTREND2",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70611,
            user_id=3861,
            engagement_id=4861,
            assessment_instance_id=98061,
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70612,
            user_id=3861,
            engagement_id=4862,
            assessment_instance_id=98062,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=93861,
        engagement_id=4861,
        user_id=3861,
        blood_parameters={
            "ldl/hdl_cholestrol": 2.56,
            "ldl/hdl_cholestrol_unit": "Ratio",
            "triglycerides": 58.5,
            "triglycerides_unit": "mg/dL",
        },
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=93862,
        engagement_id=4862,
        user_id=3861,
        blood_parameters={
            "ldl/hdl_cholestrol": 2.41,
            "ldl/hdl_cholestrol_unit": "Ratio",
            "triglycerides": 62.3,
            "triglycerides_unit": "mg/dL",
        },
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3861,
            last_synced_assessment_instance_id=98062,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters",
        headers=_auth_header(3861),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["data"] == [
        {
            "date": "2026-07-09",
            "engagement_id": 4861,
            "data_points": [
                {
                    "parameter_name": "LDL/HDL Cholestrol",
                    "parameter_key": "ldl/hdl_cholestrol",
                    "unit": "Ratio",
                    "value": 2.56,
                },
                {
                    "parameter_name": "Triglycerides",
                    "parameter_key": "triglycerides",
                    "unit": "mg/dL",
                    "value": 58.5,
                },
            ],
        },
        {
            "date": "2026-07-10",
            "engagement_id": 4862,
            "data_points": [
                {
                    "parameter_name": "LDL/HDL Cholestrol",
                    "parameter_key": "ldl/hdl_cholestrol",
                    "unit": "Ratio",
                    "value": 2.41,
                },
                {
                    "parameter_name": "Triglycerides",
                    "parameter_key": "triglycerides",
                    "unit": "mg/dL",
                    "value": 62.3,
                },
            ],
        },
    ]
    assert body["meta"]["is_stale"] is False
    assert body["meta"]["sync_status"] == "idle"
    assert body["meta"]["last_synced_assessment_instance_id"] == 98062
    assert body["meta"]["latest_assessment_instance_id"] == 98062


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_requires_auth(async_client):
    response = await async_client.get("/reports/trends/blood-parameters/grouped")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_parity_with_flat_endpoint(
    async_client,
    test_db_session,
):
    user_id = 38611
    package_id = 9611
    await _seed_diagnostic_package_with_groups(
        test_db_session,
        package_id=package_id,
        package_name="Trend Group Package",
        groups=[
            (
                "Lipid Profile",
                f"lipid_profile_{package_id}",
                [
                    ("LDL/HDL Cholestrol", "ldl/hdl_cholestrol", "Ratio"),
                ],
            ),
            (
                "Metabolic",
                f"metabolic_{package_id}",
                [
                    ("Triglycerides", "triglycerides", "mg/dL"),
                ],
            ),
        ],
    )
    test_db_session.add(User(user_id=user_id, phone="3861100000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=8611,
            package_code="P8611",
            display_name="Package 8611",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=48611,
            engagement_code="ENG48611",
            assessment_package_id=8611,
            diagnostic_package_id=package_id,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980611,
            user_id=user_id,
            package_id=8611,
            engagement_id=48611,
            status="completed",
            metsights_record_id="GRPTREND1",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706111,
            user_id=user_id,
            engagement_id=48611,
            assessment_instance_id=980611,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938611,
        engagement_id=48611,
        user_id=user_id,
        blood_parameters={
            "ldl/hdl_cholestrol": 2.56,
            "ldl/hdl_cholestrol_unit": "Ratio",
            "triglycerides": 58.5,
            "triglycerides_unit": "mg/dL",
            "orphan_marker": 9.9,
            "orphan_marker_unit": "mg/dL",
        },
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=980611,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    flat_response = await async_client.get(
        "/reports/trends/blood-parameters",
        headers=_auth_header(user_id),
    )
    grouped_response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(user_id),
    )
    assert flat_response.status_code == 200
    assert grouped_response.status_code == 200
    flat_data = flat_response.json()["data"]
    grouped_data = grouped_response.json()["data"]
    assert len(flat_data) == len(grouped_data) == 1
    grouped_params = _flatten_grouped_trend_parameters(grouped_data[0])
    flat_keys = {row["parameter_key"] for row in flat_data[0]["data_points"]}
    assert {row["parameter_key"] for row in grouped_params}.issubset(flat_keys)
    assert "orphan_marker" not in {row["parameter_key"] for row in grouped_params}
    assert grouped_data[0]["diagnostic_package_id"] == package_id
    assert grouped_data[0]["diagnostic_package_name"] == "Trend Group Package"
    group_keys = [row["test_group_key"] for row in grouped_data[0]["test_groups"]]
    assert group_keys == [f"lipid_profile_{package_id}", f"metabolic_{package_id}"]
    assert "other" not in group_keys


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_two_packages_per_date(
    async_client,
    test_db_session,
):
    user_id = 38612
    package_a = 9612
    package_b = 9613
    await _seed_diagnostic_package_with_groups(
        test_db_session,
        package_id=package_a,
        package_name="Package A",
        groups=[("Group A", f"group_a_{package_a}", [("Albumin", "albumin", "g/dl")])],
    )
    await _seed_diagnostic_package_with_groups(
        test_db_session,
        package_id=package_b,
        package_name="Package B",
        groups=[("Group B", f"group_b_{package_b}", [("Triglycerides", "triglycerides", "mg/dL")])],
    )
    test_db_session.add(User(user_id=user_id, phone="3861200000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=8612,
            package_code="P8612",
            display_name="Package 8612",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=48612,
            engagement_code="ENG48612",
            assessment_package_id=8612,
            diagnostic_package_id=package_a,
        )
    )
    test_db_session.add(
        Engagement(
            engagement_id=48613,
            engagement_code="ENG48613",
            assessment_package_id=8612,
            diagnostic_package_id=package_b,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980612,
            user_id=user_id,
            package_id=8612,
            engagement_id=48612,
            status="completed",
            metsights_record_id="GRPTREND2A",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980613,
            user_id=user_id,
            package_id=8612,
            engagement_id=48613,
            status="completed",
            metsights_record_id="GRPTREND2B",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 10, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706121,
            user_id=user_id,
            engagement_id=48612,
            assessment_instance_id=980612,
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706131,
            user_id=user_id,
            engagement_id=48613,
            assessment_instance_id=980613,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938612,
        engagement_id=48612,
        user_id=user_id,
        blood_parameters={"albumin": 4.05, "albumin_unit": "g/dl"},
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938613,
        engagement_id=48613,
        user_id=user_id,
        blood_parameters={"triglycerides": 62.3, "triglycerides_unit": "mg/dL"},
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=980613,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 200
    body = response.json()["data"]
    assert len(body) == 2
    assert body[0]["diagnostic_package_id"] == package_a
    assert body[0]["test_groups"][0]["test_group_key"] == f"group_a_{package_a}"
    assert body[1]["diagnostic_package_id"] == package_b
    assert body[1]["test_groups"][0]["test_group_key"] == f"group_b_{package_b}"


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_no_package_empty_groups(
    async_client,
    test_db_session,
):
    user_id = 38613
    test_db_session.add(User(user_id=user_id, phone="3861300000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=8613,
            package_code="P8613",
            display_name="Package 8613",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=48614,
            engagement_code="ENG48614",
            assessment_package_id=8613,
            diagnostic_package_id=None,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980614,
            user_id=user_id,
            package_id=8613,
            engagement_id=48614,
            status="completed",
            metsights_record_id="GRPTREND3",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706141,
            user_id=user_id,
            engagement_id=48614,
            assessment_instance_id=980614,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938614,
        engagement_id=48614,
        user_id=user_id,
        blood_parameters={"triglycerides": 50.0, "triglycerides_unit": "mg/dL"},
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=980614,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 200
    row = response.json()["data"][0]
    assert row["diagnostic_package_id"] is None
    assert row["test_groups"] == []


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_maps_metsights_alias_into_package_group(
    async_client,
    test_db_session,
):
    user_id = 38617
    package_id = 9617
    await _seed_diagnostic_package_with_groups(
        test_db_session,
        package_id=package_id,
        package_name="Liver Alias Package",
        groups=[
            (
                "Liver Profile",
                f"liver_profile_{package_id}",
                [
                    ("SGPT/ALT", "sgpt_alt", "U/L"),
                ],
            ),
        ],
    )
    test_db_session.add(User(user_id=user_id, phone="3861700000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=8617,
            package_code="P8617",
            display_name="Package 8617",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=48617,
            engagement_code="ENG48617",
            assessment_package_id=8617,
            diagnostic_package_id=package_id,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980617,
            user_id=user_id,
            package_id=8617,
            engagement_id=48617,
            status="completed",
            metsights_record_id="GRPTREND6",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706171,
            user_id=user_id,
            engagement_id=48617,
            assessment_instance_id=980617,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938617,
        engagement_id=48617,
        user_id=user_id,
        blood_parameters={"alt_value": 19.1, "alt_value_unit": "U/L"},
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=980617,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 200
    row = response.json()["data"][0]
    assert len(row["test_groups"]) == 1
    assert row["test_groups"][0]["test_group_key"] == f"liver_profile_{package_id}"
    assert row["test_groups"][0]["parameters"][0]["parameter_key"] == "alt_value"


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_duplicated_param_lowest_group_id(
    async_client,
    test_db_session,
):
    user_id = 38614
    package_id = 9614
    test_db_session.add(
        DiagnosticPackage(
            diagnostic_package_id=package_id,
            package_name="Dedupe Package",
            status="active",
        )
    )
    await test_db_session.flush()
    low_group = DiagnosticTestGroup(
        group_name="Low Group",
        group_key=f"low_group_{package_id}",
        display_order=0,
    )
    high_group = DiagnosticTestGroup(
        group_name="High Group",
        group_key=f"high_group_{package_id}",
        display_order=1,
    )
    test_db_session.add_all([low_group, high_group])
    await test_db_session.flush()
    assert int(low_group.group_id) < int(high_group.group_id)
    test_db_session.add_all(
        [
            DiagnosticPackageTestGroup(
                diagnostic_package_id=package_id,
                group_id=low_group.group_id,
                display_order=0,
            ),
            DiagnosticPackageTestGroup(
                diagnostic_package_id=package_id,
                group_id=high_group.group_id,
                display_order=1,
            ),
        ]
    )
    albumin = HealthParameter(
        test_name="Albumin",
        parameter_type="test",
        parameter_key="albumin",
        unit="g/dl",
    )
    test_db_session.add(albumin)
    await test_db_session.flush()
    test_db_session.add_all(
        [
            DiagnosticTestGroupTest(group_id=low_group.group_id, test_id=albumin.test_id, display_order=0),
            DiagnosticTestGroupTest(group_id=high_group.group_id, test_id=albumin.test_id, display_order=0),
        ]
    )
    test_db_session.add(User(user_id=user_id, phone="3861400000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=8614,
            package_code="P8614",
            display_name="Package 8614",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=48615,
            engagement_code="ENG48615",
            assessment_package_id=8614,
            diagnostic_package_id=package_id,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980615,
            user_id=user_id,
            package_id=8614,
            engagement_id=48615,
            status="completed",
            metsights_record_id="GRPTREND4",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706151,
            user_id=user_id,
            engagement_id=48615,
            assessment_instance_id=980615,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938615,
        engagement_id=48615,
        user_id=user_id,
        blood_parameters={"albumin": 4.1, "albumin_unit": "g/dl"},
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=980615,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 200
    groups = response.json()["data"][0]["test_groups"]
    assert len(groups) == 1
    assert groups[0]["test_group_key"] == f"low_group_{package_id}"
    assert len(groups[0]["parameters"]) == 1


@pytest.mark.asyncio
async def test_get_grouped_blood_parameter_trends_only_returns_logged_in_user(
    async_client,
    test_db_session,
):
    owner_id = 38615
    other_id = 38616
    package_id = 9615
    await _seed_diagnostic_package_with_groups(
        test_db_session,
        package_id=package_id,
        package_name="Scoped Package",
        groups=[("Group", f"group_scope_{package_id}", [("Albumin", "albumin", "g/dl")])],
    )
    for uid, phone in ((owner_id, "3861500000"), (other_id, "3861600000")):
        test_db_session.add(User(user_id=uid, phone=phone, age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=8615,
            package_code="P8615",
            display_name="Package 8615",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=48616,
            engagement_code="ENG48616",
            assessment_package_id=8615,
            diagnostic_package_id=package_id,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=980616,
            user_id=owner_id,
            package_id=8615,
            engagement_id=48616,
            status="completed",
            metsights_record_id="GRPTREND5",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2026, 7, 9, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=706161,
            user_id=owner_id,
            engagement_id=48616,
            assessment_instance_id=980616,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=938616,
        engagement_id=48616,
        user_id=owner_id,
        blood_parameters={"albumin": 4.0, "albumin_unit": "g/dl"},
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=owner_id,
            last_synced_assessment_instance_id=980616,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    owner_response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(owner_id),
    )
    other_response = await async_client.get(
        "/reports/trends/blood-parameters/grouped",
        headers=_auth_header(other_id),
    )
    assert owner_response.status_code == 200
    assert len(owner_response.json()["data"]) == 1
    assert other_response.status_code == 200
    assert other_response.json()["data"] == []


@pytest.mark.asyncio
async def test_get_all_blood_parameter_trends_dedupes_pro_and_fitprint_per_engagement(
    async_client,
    test_db_session,
):
    pro_id = 138061
    fitprint_id = 138062
    user_id = 138061
    engagement_id = 148061

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="ALLTREND_PRO",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await _add_assessment_instance(
        test_db_session,
        assessment_id=fitprint_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="ALLTREND_FIT",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )

    completed = datetime(2026, 9, 1, tzinfo=timezone.utc)
    for aid in (pro_id, fitprint_id):
        inst = await test_db_session.get(AssessmentInstance, aid)
        inst.completed_at = completed

    test_db_session.add(
        IndividualHealthReport(
            report_id=138561,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=138562,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=fitprint_id,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=238061,
        engagement_id=engagement_id,
        user_id=user_id,
        blood_parameters={
            "esr_automated": 23.0,
            "esr_automated_unit": "mm/1st hour",
            "albumin": 4.0,
            "albumin_unit": "g/dL",
        },
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=user_id,
            last_synced_assessment_instance_id=pro_id,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert len(payload) == 1
    assert payload[0]["date"] == "2026-09-01"
    assert payload[0]["engagement_id"] == engagement_id
    assert payload[0]["data_points"] == [
        {
            "parameter_name": "Albumin",
            "parameter_key": "albumin",
            "unit": "g/dL",
            "value": 4.0,
        },
        {
            "parameter_name": "ESR Automated",
            "parameter_key": "esr_automated",
            "unit": "mm/1st hour",
            "value": 23.0,
        },
    ]


@pytest.mark.asyncio
async def test_get_all_blood_parameter_trends_returns_empty_when_no_points(
    async_client,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98071,
        user_id=3871,
        engagement_id=4871,
        record_id="ALLTREND_EMPTY",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70711,
            user_id=3871,
            engagement_id=4871,
            assessment_instance_id=98071,
        )
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3871,
            last_synced_assessment_instance_id=98071,
            sync_status="idle",
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends/blood-parameters",
        headers=_auth_header(3871),
    )
    assert response.status_code == 200
    assert response.json()["data"] == []


@pytest.mark.asyncio
async def test_get_all_blood_parameter_trends_stale_returns_cached_and_meta(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=98081,
        user_id=3881,
        engagement_id=4881,
        record_id="ALLTREND_STALE",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=70811,
            user_id=3881,
            engagement_id=4881,
            assessment_instance_id=98081,
        )
    )
    await _seed_participant_blood_params(
        test_db_session,
        engagement_participant_id=93881,
        engagement_id=4881,
        user_id=3881,
        blood_parameters={"albumin": 3.9, "albumin_unit": "g/dL"},
    )
    await test_db_session.commit()

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={"albumin": 3.9, "albumin_unit": "g/dL"}),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    reports_service.trigger_user_blood_parameters_refresh = lambda *, user_id: None
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/trends/blood-parameters",
        headers=_auth_header(3881),
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["data"]) == 1
    assert body["data"][0]["engagement_id"] == 4881
    assert body["data"][0]["data_points"] == [
        {
            "parameter_name": "albumin",
            "parameter_key": "albumin",
            "unit": "g/dL",
            "value": 3.9,
        },
    ]
    assert body["meta"]["is_stale"] is True
    assert body["meta"]["sync_status"] == "in_progress"
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_disease_trends_returns_ordered_points(async_client, test_db_session):
    test_db_session.add(User(user_id=3911, phone="3911000000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=911,
            package_code="MET_PRO",
            display_name="MetSights Pro",
            status="active",
            assessment_type_code="2",
        )
    )
    await test_db_session.flush()
    test_db_session.add(Engagement(engagement_id=5911, engagement_code="ENG5911", assessment_package_id=911, diagnostic_package_id=1))
    test_db_session.add(Engagement(engagement_id=5912, engagement_code="ENG5912", assessment_package_id=911, diagnostic_package_id=1))
    test_db_session.add(Engagement(engagement_id=5913, engagement_code="ENG5913", assessment_package_id=911, diagnostic_package_id=1))
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=99011,
            user_id=3911,
            package_id=911,
            engagement_id=5911,
            status="completed",
            metsights_record_id="DTREND1",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2024, 6, 6, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=99012,
            user_id=3911,
            package_id=911,
            engagement_id=5912,
            status="completed",
            metsights_record_id="DTREND2",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2024, 12, 26, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=99013,
            user_id=3911,
            package_id=911,
            engagement_id=5913,
            status="completed",
            metsights_record_id="DTREND3",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime(2025, 4, 18, tzinfo=timezone.utc),
        )
    )

    disease_entry = {
        "code": "pcos/pcod",
        "name": "PCOS/PCOD",
        "risk_status": "Moderate",
        "risk_score_scaled": 40,
    }
    for report_id, instance_id, engagement_id, score in [
        (71111, 99011, 5911, 38),
        (71112, 99012, 5912, 42),
        (71113, 99013, 5913, 45),
    ]:
        entry = {**disease_entry, "risk_score_scaled": score}
        test_db_session.add(
            IndividualHealthReport(
                report_id=report_id,
                user_id=3911,
                engagement_id=engagement_id,
                assessment_instance_id=instance_id,
                reports={"diseases": [entry]},
                blood_parameters=None,
            )
        )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?diseases=pcos",
        headers=_auth_header(3911),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "pcos"
    assert payload["unit"] is None
    assert payload["data_points"] == [
        {
            "date": "2024-06-06",
            "engagement_id": 5911,
            "code": "pcos/pcod",
            "name": "PCOS/PCOD",
            "risk_status": "Moderate",
            "risk_score_scaled": 38,
        },
        {
            "date": "2024-12-26",
            "engagement_id": 5912,
            "code": "pcos/pcod",
            "name": "PCOS/PCOD",
            "risk_status": "Moderate",
            "risk_score_scaled": 42,
        },
        {
            "date": "2025-04-18",
            "engagement_id": 5913,
            "code": "pcos/pcod",
            "name": "PCOS/PCOD",
            "risk_status": "Moderate",
            "risk_score_scaled": 45,
        },
    ]


@pytest.mark.asyncio
async def test_get_disease_trends_returns_empty_when_no_points(async_client, test_db_session):
    await _seed_assessment(
        test_db_session,
        assessment_id=99021,
        user_id=3921,
        engagement_id=5921,
        record_id="DTREND4",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=71221,
            user_id=3921,
            engagement_id=5921,
            assessment_instance_id=99021,
            reports={
                "diseases": [
                    {"code": "obesity", "name": "Obesity", "risk_score_scaled": 55},
                ],
            },
            blood_parameters=None,
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?diseases=pcos",
        headers=_auth_header(3921),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "pcos"
    assert payload["data_points"] == []


@pytest.mark.asyncio
async def test_get_disease_trends_fetches_from_metsights_when_missing_report(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99031,
        user_id=3931,
        engagement_id=5931,
        record_id="DTREND_FETCH",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    met_report = {
        "diseases": [
            {"code": "pcos", "name": "PCOS", "risk_score_scaled": 51},
        ],
    }
    fake_metsights = _FakeMetsightsService(payload={}, report_payload=met_report)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/trends?diseases=pcos",
        headers=_auth_header(3931),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "pcos"
    assert len(payload["data_points"]) == 1
    assert payload["data_points"][0]["risk_score_scaled"] == 51
    assert payload["data_points"][0]["code"] == "pcos"
    assert payload["data_points"][0]["engagement_id"] == 5931
    assert fake_metsights.report_calls == 1
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_disease_trends_ignores_fitprint(async_client, test_db_session):
    test_db_session.add(User(user_id=3955, phone="3955000000", age=30, status="active"))
    test_db_session.add(
        AssessmentPackage(
            package_id=955,
            package_code="MET_PRO",
            display_name="MetSights Pro",
            status="active",
            assessment_type_code="2",
        )
    )
    test_db_session.add(
        AssessmentPackage(
            package_id=956,
            package_code="MY_FITNESS_PRINT",
            display_name="FitPrint",
            status="active",
            assessment_type_code="7",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(engagement_id=5955, engagement_code="ENG5955", assessment_package_id=955, diagnostic_package_id=1)
    )
    test_db_session.add(
        Engagement(engagement_id=5956, engagement_code="ENG5956", assessment_package_id=956, diagnostic_package_id=1)
    )
    await test_db_session.flush()
    now = datetime.now(timezone.utc)
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=99551,
            user_id=3955,
            package_id=955,
            engagement_id=5955,
            status="completed",
            metsights_record_id="MSD1",
            assigned_at=now,
            completed_at=datetime(2025, 1, 10, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=99552,
            user_id=3955,
            package_id=956,
            engagement_id=5956,
            status="completed",
            metsights_record_id="FPD1",
            assigned_at=now,
            completed_at=datetime(2025, 2, 10, tzinfo=timezone.utc),
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=71555,
            user_id=3955,
            engagement_id=5955,
            assessment_instance_id=99551,
            reports={"diseases": [{"code": "pcos", "name": "PCOS", "risk_score_scaled": 30}]},
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=71556,
            user_id=3955,
            engagement_id=5956,
            assessment_instance_id=99552,
            reports={"diseases": [{"code": "pcos", "name": "PCOS", "risk_score_scaled": 99}]},
        )
    )
    await test_db_session.commit()

    response = await async_client.get(
        "/reports/trends?diseases=pcos",
        headers=_auth_header(3955),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "pcos"
    assert payload["data_points"] == [
        {
            "date": "2025-01-10",
            "engagement_id": 5955,
            "code": "pcos",
            "name": "PCOS",
            "risk_score_scaled": 30,
        },
    ]


@pytest.mark.asyncio
async def test_get_disease_trends_skips_when_metsights_report_not_found(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Metsights 404 for one record must not fail the whole trends response."""
    await _seed_assessment(
        test_db_session,
        assessment_id=99041,
        user_id=3941,
        engagement_id=5941,
        record_id="DTREND_404",
        package_code="MET_PRO",
        assessment_type_code="2",
    )

    class _NotFoundMetsightsService(_FakeMetsightsService):
        async def get_report(self, *, record_id: str, assessment_type_code: str | None = None):
            from core.exceptions import AppError

            raise AppError(
                status_code=404,
                error_code="REPORT_NOT_FOUND",
                message="Report not found for this record",
            )

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_NotFoundMetsightsService(payload={}),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/trends?diseases=nafld",
        headers=_auth_header(3941),
    )
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["parameter"] == "nafld"
    assert payload["data_points"] == []
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_report_trends_requires_exactly_one_query_param(async_client, test_db_session):
    test_db_session.add(User(user_id=3960, phone="3960000000", age=30, status="active"))
    await test_db_session.commit()

    response = await async_client.get("/reports/trends", headers=_auth_header(3960))
    assert response.status_code == 400


@pytest.mark.asyncio
async def test_refresh_user_blood_parameters_success_advances_cursor(test_db_session):
    await _seed_assessment(
        test_db_session,
        assessment_id=98041,
        user_id=3841,
        engagement_id=4841,
        record_id="REC1",
    )
    test_db_session.add(
        Engagement(
            engagement_id=4842,
            engagement_code="ENG4842",
            assessment_package_id=41,
            diagnostic_package_id=1,
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=98042,
            user_id=3841,
            package_id=41,
            engagement_id=4842,
            status="completed",
            metsights_record_id="REC2",
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime.now(timezone.utc),
        )
    )
    await test_db_session.commit()
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3841,
            last_synced_assessment_instance_id=98040,
            sync_status="in_progress",
        )
    )
    await test_db_session.commit()

    session_factory = async_sessionmaker(bind=test_db_session.bind, expire_on_commit=False)
    sync_service = _OkMetsightsSyncService()
    service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={"albumin": 4.2, "albumin_unit": "g/dL"}),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        session_factory=session_factory,
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        metsights_sync_service=sync_service,
    )
    await service._refresh_user_blood_parameters(user_id=3841)

    state_row = (
        await test_db_session.execute(select(ReportsUserSyncState).where(ReportsUserSyncState.user_id == 3841))
    ).scalar_one()
    assert state_row.sync_status == "idle"
    assert state_row.last_synced_assessment_instance_id == 98042
    assert state_row.last_sync_error is None
    assert all(call.get("reload") == 1 for call in sync_service.calls)


@pytest.mark.asyncio
async def test_refresh_user_blood_parameters_app_error_does_not_advance_cursor(test_db_session):
    await _seed_assessment(
        test_db_session,
        assessment_id=98051,
        user_id=3851,
        engagement_id=4851,
        record_id="REC_FAIL",
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3851,
            last_synced_assessment_instance_id=98050,
            sync_status="in_progress",
        )
    )
    await test_db_session.commit()

    session_factory = async_sessionmaker(bind=test_db_session.bind, expire_on_commit=False)
    service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FailingMetsightsService(),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        session_factory=session_factory,
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        metsights_sync_service=_AppErrorMetsightsSyncService(),
    )
    await service._refresh_user_blood_parameters(user_id=3851)

    state_row = (
        await test_db_session.execute(select(ReportsUserSyncState).where(ReportsUserSyncState.user_id == 3851))
    ).scalar_one()
    assert state_row.sync_status == "idle"
    assert state_row.last_synced_assessment_instance_id == 98050
    assert state_row.last_sync_error is None


@pytest.mark.asyncio
async def test_refresh_user_blood_parameters_failure_sets_failed(test_db_session):
    await _seed_assessment(
        test_db_session,
        assessment_id=98052,
        user_id=3852,
        engagement_id=4852,
        record_id="REC_FAIL_HARD",
    )
    test_db_session.add(
        ReportsUserSyncState(
            user_id=3852,
            last_synced_assessment_instance_id=98050,
            sync_status="in_progress",
        )
    )
    await test_db_session.commit()

    session_factory = async_sessionmaker(bind=test_db_session.bind, expire_on_commit=False)
    service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FailingMetsightsService(),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        session_factory=session_factory,
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        metsights_sync_service=_FailingMetsightsSyncService(),
    )
    await service._refresh_user_blood_parameters(user_id=3852)

    state_row = (
        await test_db_session.execute(select(ReportsUserSyncState).where(ReportsUserSyncState.user_id == 3852))
    ).scalar_one()
    assert state_row.sync_status == "failed"
    assert state_row.last_sync_error is not None


@pytest.mark.asyncio
async def test_get_overview_met_cached_skips_metsights(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99001,
        user_id=3901,
        engagement_id=5901,
        record_id="REC99001",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79001,
            user_id=3901,
            engagement_id=5901,
            assessment_instance_id=99001,
            reports={
                "metabolic_age": 42.5,
                "diseases": [
                    {
                        "code": "A",
                        "name": "A",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 10,
                        "disease_percentile": 90,
                    },
                    {
                        "code": "B",
                        "name": "B",
                        "risk_status": "Moderate",
                        "risk_score_scaled": 55,
                        "disease_percentile": 40,
                    },
                ],
            },
            blood_parameters={"haemoglobin": 12.0},
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99001/overview", headers=_auth_header(3901))
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["metabolic_age"] == 42.5
    assert len(body["positive_wins"]["low_risk"]) == 1
    assert body["positive_wins"]["low_risk"][0]["code"] == "A"
    assert body["positive_wins"]["healthy_profiles"] == []
    assert body["positive_wins"]["healthy_habits"] == []
    assert [x["code"] for x in body["risk_analysis"]] == ["B", "A"]
    assert fake_metsights.report_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_top_three_low_and_high_risk_scores(
    async_client,
    fastapi_app,
    test_db_session,
):
    """low_risk: at most 3 Healthy, lowest risk_score_scaled first. risk_analysis: at most 3, highest score first."""
    await _seed_assessment(
        test_db_session,
        assessment_id=99010,
        user_id=3920,
        engagement_id=5920,
        record_id="REC99010",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79010,
            user_id=3920,
            engagement_id=5920,
            assessment_instance_id=99010,
            reports={
                "metabolic_age": 35.0,
                "diseases": [
                    {
                        "code": "high_score",
                        "name": "High Score Healthy",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 21,
                        "disease_percentile": 80,
                    },
                    {
                        "code": "low_a",
                        "name": "Low A",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 12,
                        "disease_percentile": 22,
                    },
                    {
                        "code": "low_b",
                        "name": "Low B",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 12,
                        "disease_percentile": 60,
                    },
                    {
                        "code": "mid",
                        "name": "Mid",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 16,
                        "disease_percentile": 72,
                    },
                    {
                        "code": "nafld",
                        "name": "NAFLD",
                        "risk_status": "Increased",
                        "risk_score_scaled": 49,
                        "disease_percentile": 86,
                    },
                ],
            },
            blood_parameters={"haemoglobin": 12.0},
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99010/overview", headers=_auth_header(3920))
    assert response.status_code == 200
    low_risk = response.json()["data"]["positive_wins"]["low_risk"]
    assert len(low_risk) == 3
    assert [x["code"] for x in low_risk] == ["low_a", "low_b", "mid"]
    assert [x["risk_score_scaled"] for x in low_risk] == [12, 12, 16]

    ra = response.json()["data"]["risk_analysis"]
    assert len(ra) == 3
    assert [x["code"] for x in ra] == ["nafld", "high_score", "mid"]
    assert [x["risk_score_scaled"] for x in ra] == [49, 21, 16]
    assert response.json()["data"]["positive_wins"]["healthy_profiles"] == []
    assert response.json()["data"]["positive_wins"]["healthy_habits"] == []

    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_healthy_profiles_lists_top_groups_by_in_range_count(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Groups ranked by count of tests with value in [lower, higher]; at most three names."""

    def _hp(tid: int, tname: str, pkey: str) -> HealthParameterResponse:
        return HealthParameterResponse(
            test_id=tid,
            parameter_type=ParameterType.TEST,
            test_name=tname,
            parameter_key=pkey,
            unit="u",
            meaning=None,
            low_risk_lower_range_male=1.0,
            low_risk_higher_range_male=10.0,
            low_risk_lower_range_female=1.0,
            low_risk_higher_range_female=10.0,
            causes_when_high=None,
            causes_when_low=None,
            effects_when_high=None,
            effects_when_low=None,
            what_to_do_when_low=None,
            what_to_do_when_high=None,
            is_available=True,
            display_order=tid,
        )

    class _DiagMultiGroup:
        async def get_package_tests(self, db, *, package_id: int) -> PackageTestsResponse:
            return PackageTestsResponse(
                diagnostic_package_id=1,
                groups=[
                    DiagnosticTestGroupResponse(
                        group_id=1,
                        group_name="Beta",
                        group_key="beta",
                        test_count=3,
                        display_order=2,
                        tests=[_hp(1, "b1", "b1"), _hp(2, "b2", "b2"), _hp(3, "b3", "b3")],
                    ),
                    DiagnosticTestGroupResponse(
                        group_id=2,
                        group_name="Alpha",
                        group_key="alpha",
                        test_count=2,
                        display_order=1,
                        tests=[_hp(4, "a1", "a1"), _hp(5, "a2", "a2")],
                    ),
                    DiagnosticTestGroupResponse(
                        group_id=3,
                        group_name="Gamma",
                        group_key="gamma",
                        test_count=1,
                        display_order=3,
                        tests=[_hp(6, "g1", "g1")],
                    ),
                    DiagnosticTestGroupResponse(
                        group_id=4,
                        group_name="Delta",
                        group_key="delta",
                        test_count=1,
                        display_order=4,
                        tests=[_hp(7, "d1", "d1")],
                    ),
                ],
            )

        async def get_health_parameter_by_parameter_key(self, db, *, parameter_key: str):
            return None

    await _seed_assessment(
        test_db_session,
        assessment_id=99011,
        user_id=3921,
        engagement_id=5921,
        record_id="REC99011",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79011,
            user_id=3921,
            engagement_id=5921,
            assessment_instance_id=99011,
            reports={"metabolic_age": 30.0, "diseases": []},
            blood_parameters={
                "b1": 5.0,
                "b2": 5.0,
                "b3": 5.0,
                "a1": 5.0,
                "a2": 5.0,
                "g1": 5.0,
                "d1": 99.0,
            },
        )
    )
    await test_db_session.commit()

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={}, should_fail=True),
        diagnostics_service=_DiagMultiGroup(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99011/overview", headers=_auth_header(3921))
    assert response.status_code == 200
    assert response.json()["data"]["positive_wins"]["healthy_profiles"] == ["Beta", "Alpha", "Gamma"]
    assert response.json()["data"]["positive_wins"]["healthy_habits"] == []

    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_healthy_profiles_when_blood_values_in_range(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99012,
        user_id=3922,
        engagement_id=5922,
        record_id="REC99012",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79012,
            user_id=3922,
            engagement_id=5922,
            assessment_instance_id=99012,
            reports={"metabolic_age": 28.0, "diseases": []},
            blood_parameters={"haemoglobin": 14.0, "glucose_fasting": 90.0},
        )
    )
    await test_db_session.commit()

    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=_FakeMetsightsService(payload={}, should_fail=True),
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99012/overview", headers=_auth_header(3922))
    assert response.status_code == 200
    assert response.json()["data"]["positive_wins"]["healthy_profiles"] == ["Blood parameters"]
    assert response.json()["data"]["positive_wins"]["healthy_habits"] == []

    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_includes_healthy_habits_from_questionnaire(
    async_client,
    fastapi_app,
    test_db_session,
):
    from modules.assessments.models import AssessmentPackageCategory
    from modules.questionnaire.models import (
        QuestionnaireCategory,
        QuestionnaireCategoryQuestion,
        QuestionnaireDefinition,
        QuestionnaireHealthyHabitRule,
        QuestionnaireOption,
        QuestionnaireResponse,
    )

    await _seed_assessment(
        test_db_session,
        assessment_id=99501,
        user_id=3951,
        engagement_id=5951,
        record_id="REC99501",
        package_code="PKG_HABIT",
        assessment_type_code="2",
    )
    pkg_id = 99501 % 1000
    cat_id = 9501
    q_id = 9501
    test_db_session.add(
        QuestionnaireCategory(
            category_id=cat_id,
            category_key="hab_cat",
            display_name="Habits category",
            status="active",
        )
    )
    test_db_session.add(
        QuestionnaireDefinition(
            question_id=q_id,
            question_key="alcohol_consumption",
            question_text="Weekly alcohol?",
            question_type="single_choice",
            status="active",
        )
    )
    test_db_session.add_all(
        [
            QuestionnaireOption(question_id=q_id, option_value="no_alcohol", display_name="None"),
            QuestionnaireOption(question_id=q_id, option_value="more", display_name="More"),
        ]
    )
    await test_db_session.flush()
    test_db_session.add_all(
        [
            QuestionnaireCategoryQuestion(id=88001, category_id=cat_id, question_id=q_id, display_order=1),
            AssessmentPackageCategory(id=88002, package_id=pkg_id, category_id=cat_id, display_order=1),
            QuestionnaireResponse(
                response_id=88003,
                assessment_instance_id=99501,
                question_id=q_id,
                category_ids=[cat_id],
                answer="no_alcohol",
            ),
            QuestionnaireHealthyHabitRule(
                question_id=q_id,
                habit_key="no_alcohol",
                habit_label="No Alcohol",
                display_order=1,
                condition_type="option_match",
                matched_option_values=["no_alcohol"],
                status="active",
            ),
            IndividualHealthReport(
                report_id=79501,
                user_id=3951,
                engagement_id=5951,
                assessment_instance_id=99501,
                reports={"metabolic_age": 31.0, "diseases": []},
                blood_parameters={"haemoglobin": 12.0},
            ),
        ]
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99501/overview", headers=_auth_header(3951))
    assert response.status_code == 200
    habits = response.json()["data"]["positive_wins"]["healthy_habits"]
    assert len(habits) == 1
    assert habits[0]["habit_key"] == "no_alcohol"
    assert habits[0]["habit_label"] == "No Alcohol"

    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_met_fetches_then_uses_cache(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99002,
        user_id=3902,
        engagement_id=5902,
        record_id="REC99002",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    met_payload = {"metabolic_age": 33.0, "diseases": []}
    fake_metsights = _FakeMetsightsService(payload={"haemoglobin": 1}, report_payload=met_payload)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    r1 = await async_client.get("/reports/99002/overview", headers=_auth_header(3902))
    assert r1.status_code == 200
    assert r1.json()["data"]["metabolic_age"] == 33.0
    assert fake_metsights.report_calls == 1

    r2 = await async_client.get("/reports/99002/overview", headers=_auth_header(3902))
    assert r2.status_code == 200
    assert r2.json()["data"]["metabolic_age"] == 33.0
    assert fake_metsights.report_calls == 1

    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_fitprint_not_allowed(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99003,
        user_id=3903,
        engagement_id=5903,
        record_id="REC99003",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )
    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99003/overview", headers=_auth_header(3903))
    assert response.status_code == 403
    assert response.json() == {
        "error_code": "FORBIDDEN",
        "message": "FitPrint report overview is not allowed",
    }
    assert fake_metsights.report_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_wrong_user_returns_404(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99004,
        user_id=3910,
        engagement_id=5904,
        record_id="REC99004",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(User(user_id=3911, phone="3911000000", age=30, gender="male", status="active"))
    await test_db_session.commit()
    fake_metsights = _FakeMetsightsService(payload={}, report_payload={})
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99004/overview", headers=_auth_header(3911))
    assert response.status_code == 404
    assert response.json()["error_code"] == "ASSESSMENT_NOT_FOUND"
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_missing_metsights_record_returns_422(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99005,
        user_id=3905,
        engagement_id=5905,
        record_id=None,
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    fake_metsights = _FakeMetsightsService(payload={}, report_payload={})
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99005/overview", headers=_auth_header(3905))
    assert response.status_code == 422
    assert response.json() == {
        "error_code": "INVALID_STATE",
        "message": "Metsights record id is missing for this assessment",
    }
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


def _reports_service_with_nutrition_mock(
    fake_metsights: _FakeMetsightsService,
    *,
    nutrition_score: float = 68.0,
) -> ReportsService:
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        questionnaire_repository=QuestionnaireRepository(),
    )

    async def _mock_call_nutrition_api(db, payload, **kwargs):
        return {"nutrition_score": nutrition_score}

    reports_service._call_nutrition_api = _mock_call_nutrition_api
    return reports_service


@pytest.mark.asyncio
async def test_get_home_summary_includes_overview_and_health_span_scores(
    async_client,
    fastapi_app,
    test_db_session,
):
    pro_id = 99301
    fitprint_id = 99302
    user_id = 39301
    engagement_id = 59301

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_PRO_99301",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await _add_assessment_instance(
        test_db_session,
        assessment_id=fitprint_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_FIT_99302",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79301,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
            reports={
                "metabolic_age": 43.0,
                "diseases": [
                    {
                        "code": "A",
                        "name": "A",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 12,
                        "disease_percentile": 88,
                    },
                    {
                        "code": "B",
                        "name": "B",
                        "risk_status": "Increased",
                        "risk_score_scaled": 58,
                        "disease_percentile": 35,
                    },
                ],
            },
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79302,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=fitprint_id,
            reports={
                "fitness_specification": {"score": 72.5},
                "activity_specification": {"score": 81.0},
            },
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = _reports_service_with_nutrition_mock(fake_metsights, nutrition_score=68.0)
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(f"/reports/{pro_id}/home-summary", headers=_auth_header(user_id))
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["assessment_id"] == pro_id
    assert body["metabolic_age"] == 43.0
    assert len(body["positive_wins"]["low_risk"]) == 1
    assert body["positive_wins"]["low_risk"][0]["code"] == "A"
    assert [x["code"] for x in body["risk_analysis"]] == ["B", "A"]
    assert body["health_span_index"] == {
        "lifestyle_score": 72.5,
        "nutrition_score": 68.0,
        "fitness_score": 81.0,
    }
    assert fake_metsights.report_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_home_summary_without_fitprint_returns_null_health_span_index(
    async_client,
    fastapi_app,
    test_db_session,
):
    pro_id = 99311
    user_id = 39311
    engagement_id = 59311

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_PRO_99311",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79311,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
            reports={
                "metabolic_age": 40.0,
                "diseases": [
                    {
                        "code": "A",
                        "name": "A",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 10,
                        "disease_percentile": 90,
                    },
                ],
            },
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = _reports_service_with_nutrition_mock(fake_metsights)
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(f"/reports/{pro_id}/home-summary", headers=_auth_header(user_id))
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["metabolic_age"] == 40.0
    assert body["health_span_index"] is None
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_home_summary_fitprint_not_allowed(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99312,
        user_id=39312,
        engagement_id=59312,
        record_id="REC99312",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )
    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = _reports_service_with_nutrition_mock(fake_metsights)
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99312/home-summary", headers=_auth_header(39312))
    assert response.status_code == 403
    assert response.json() == {
        "error_code": "FORBIDDEN",
        "message": "FitPrint report overview is not allowed",
    }
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_home_summary_wrong_user_returns_404(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99313,
        user_id=39313,
        engagement_id=59313,
        record_id="REC99313",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(User(user_id=39314, phone="39314000000", age=30, gender="male", status="active"))
    await test_db_session.commit()
    fake_metsights = _FakeMetsightsService(payload={}, report_payload={})
    reports_service = _reports_service_with_nutrition_mock(fake_metsights)
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99313/home-summary", headers=_auth_header(39314))
    assert response.status_code == 404
    assert response.json()["error_code"] == "ASSESSMENT_NOT_FOUND"
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_cached_skips_metsights(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99101,
        user_id=39101,
        engagement_id=59101,
        record_id="REC99101",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79101,
            user_id=39101,
            engagement_id=59101,
            assessment_instance_id=99101,
            reports={
                "metabolic_score": 72.5,
                "diseases": [
                    {"code": "oxidative_stress", "name": "Oxidative stress", "risk_score_scaled": 40},
                ],
            },
            blood_parameters=None,
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99101/risk-analysis", headers=_auth_header(39101))
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["assessment_id"] == 99101
    assert body["metabolic_score"] == 72.5
    assert body["diseases"] == [
        {"code": "oxidative_stress", "name": "Oxidative stress", "risk_score_scaled": 40},
    ]
    assert fake_metsights.report_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_fetches_then_second_call_uses_cache(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99102,
        user_id=39102,
        engagement_id=59102,
        record_id="REC99102",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    met_report = {
        "metabolic_score": 65.0,
        "diseases": [{"code": "A", "name": "A", "risk_score_scaled": 5}],
    }
    fake_metsights = _FakeMetsightsService(payload={}, report_payload=met_report)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    r1 = await async_client.get("/reports/99102/risk-analysis", headers=_auth_header(39102))
    assert r1.status_code == 200
    assert r1.json()["data"]["metabolic_score"] == 65.0
    assert fake_metsights.report_calls == 1

    r2 = await async_client.get("/reports/99102/risk-analysis", headers=_auth_header(39102))
    assert r2.status_code == 200
    assert r2.json()["data"]["metabolic_score"] == 65.0
    assert fake_metsights.report_calls == 1

    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_disease_query_returns_detail(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99103,
        user_id=39103,
        engagement_id=59103,
        record_id="REC99103",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79103,
            user_id=39103,
            engagement_id=59103,
            assessment_instance_id=99103,
            reports={
                "metabolic_score": 70.0,
                "diseases": [
                    {
                        "code": "oxidative_stress",
                        "name": "Oxidative stress",
                        "risk_score_scaled": 40,
                        "lifestyle_contribution": 12,
                        "disease_percentile": 55,
                    },
                ],
            },
            blood_parameters=None,
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/99103/risk-analysis?disease=oxidative_stress",
        headers=_auth_header(39103),
    )
    assert response.status_code == 200
    assert response.json()["data"] == {
        "code": "oxidative_stress",
        "name": "Oxidative stress",
        "meaning": None,
        "unit": None,
        "risk_score_scaled": 40,
        "lifestyle_contribution": 12,
        "disease_percentile": 55,
        "low_risk_lower_range_male": None,
        "low_risk_higher_range_male": None,
        "moderate_risk_lower_range_male": None,
        "moderate_risk_higher_range_male": None,
        "high_risk_lower_range_male": None,
        "high_risk_higher_range_male": None,
        "low_risk_lower_range_female": None,
        "low_risk_higher_range_female": None,
        "moderate_risk_lower_range_female": None,
        "moderate_risk_higher_range_female": None,
        "high_risk_lower_range_female": None,
        "high_risk_higher_range_female": None,
        "causes_when_high": None,
        "causes_when_low": None,
        "effects_when_high": None,
        "effects_when_low": None,
        "what_to_do_when_low": None,
        "what_to_do_when_high": None,
    }
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_disease_not_found(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99104,
        user_id=39104,
        engagement_id=59104,
        record_id="REC99104",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79104,
            user_id=39104,
            engagement_id=59104,
            assessment_instance_id=99104,
            reports={"diseases": [{"code": "A", "name": "A", "risk_score_scaled": 1}]},
            blood_parameters=None,
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(
        "/reports/99104/risk-analysis?disease=invalid_code",
        headers=_auth_header(39104),
    )
    assert response.status_code == 404
    assert response.json()["error_code"] == "DISEASE_NOT_FOUND"
    assert "invalid_code" in response.json()["message"]
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_wrong_user_returns_404(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99105,
        user_id=39105,
        engagement_id=59105,
        record_id="REC99105",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(User(user_id=39106, phone="3910600000", age=30, gender="male", status="active"))
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, report_payload={})
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99105/risk-analysis", headers=_auth_header(39106))
    assert response.status_code == 404
    assert response.json()["error_code"] == "ASSESSMENT_NOT_FOUND"
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_missing_metsights_record_returns_422(
    async_client,
    fastapi_app,
    test_db_session,
):
    await _seed_assessment(
        test_db_session,
        assessment_id=99106,
        user_id=39107,
        engagement_id=59106,
        record_id=None,
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    fake_metsights = _FakeMetsightsService(payload={}, report_payload={})
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99106/risk-analysis", headers=_auth_header(39107))
    assert response.status_code == 422
    assert response.json() == {
        "error_code": "INVALID_STATE",
        "message": "Metsights record id is missing for this assessment",
    }
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_risk_analysis_fitprint_allowed_empty_diseases(
    async_client,
    fastapi_app,
    test_db_session,
):
    """FitPrint has no diseases in Metsights payload; endpoint still returns 200."""
    await _seed_assessment(
        test_db_session,
        assessment_id=99107,
        user_id=39108,
        engagement_id=59107,
        record_id="REC99107",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )
    fitprint_report = {"metabolic_score": None}
    fake_metsights = _FakeMetsightsService(payload={}, report_payload=fitprint_report)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99107/risk-analysis", headers=_auth_header(39108))
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["assessment_id"] == 99107
    assert data["metabolic_score"] is None
    assert data["diseases"] == []
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


async def _add_assessment_instance(
    test_db_session,
    *,
    assessment_id: int,
    user_id: int,
    engagement_id: int,
    record_id: str,
    package_code: str,
    assessment_type_code: str,
):
    """Add another assessment instance for an existing user/engagement."""
    pkg_id = assessment_id % 1000
    await test_db_session.execute(
        text(
            "INSERT INTO assessment_packages (package_id, package_code, display_name, status, assessment_type_code) "
            "VALUES (:pkg_id, :pcode, :dname, 1, :atype) "
            "ON CONFLICT (package_id) DO UPDATE SET package_code = EXCLUDED.package_code, "
            "display_name = EXCLUDED.display_name, status = EXCLUDED.status, "
            "assessment_type_code = EXCLUDED.assessment_type_code"
        ),
        {
            "pkg_id": pkg_id,
            "pcode": package_code,
            "dname": f"Package {assessment_id}",
            "atype": assessment_type_code,
        },
    )
    await test_db_session.flush()
    test_db_session.add(
        AssessmentInstance(
            assessment_instance_id=assessment_id,
            user_id=user_id,
            package_id=pkg_id,
            engagement_id=engagement_id,
            status="completed",
            metsights_record_id=record_id,
            assigned_at=datetime.now(timezone.utc),
            completed_at=datetime.now(timezone.utc),
        )
    )
    await test_db_session.commit()


@pytest.mark.asyncio
async def test_get_overview_uses_pro_reports_when_fitprint_row_also_exists(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Pro and FitPrint on same engagement must not share reports JSON."""
    pro_id = 99201
    fitprint_id = 99202
    user_id = 39201
    engagement_id = 59201

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_PRO_99201",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await _add_assessment_instance(
        test_db_session,
        assessment_id=fitprint_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_FIT_99202",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )

    test_db_session.add(
        IndividualHealthReport(
            report_id=79201,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
            reports={
                "metabolic_age": 41.0,
                "diseases": [
                    {
                        "code": "A",
                        "name": "A",
                        "risk_status": "Healthy",
                        "risk_score_scaled": 8,
                        "disease_percentile": 90,
                    },
                    {
                        "code": "B",
                        "name": "B",
                        "risk_status": "Increased",
                        "risk_score_scaled": 60,
                        "disease_percentile": 30,
                    },
                ],
            },
        )
    )
    # Newer FitPrint row must not be used for Pro overview.
    test_db_session.add(
        IndividualHealthReport(
            report_id=79202,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=fitprint_id,
            reports={
                "fitness_specification": {"score": 70},
                "activity_specification": {"score": 65},
            },
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(f"/reports/{pro_id}/overview", headers=_auth_header(user_id))
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["metabolic_age"] == 41.0
    assert len(body["positive_wins"]["low_risk"]) == 1
    assert body["positive_wins"]["low_risk"][0]["code"] == "A"
    assert [x["code"] for x in body["risk_analysis"]] == ["B", "A"]
    assert fake_metsights.report_calls == 0
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_refetches_when_pro_row_has_fitprint_shaped_cache(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Corrupt shared-row cache (FitPrint JSON on Pro assessment) must re-fetch Pro report."""
    pro_id = 99211
    user_id = 39211
    engagement_id = 59211

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_PRO_99211",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79211,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
            reports={
                "fitness_specification": {"score": 70},
                "activity_specification": {"score": 65},
            },
        )
    )
    await test_db_session.commit()

    pro_payload = {
        "metabolic_age": 38.5,
        "diseases": [
            {
                "code": "C",
                "name": "C",
                "risk_status": "Healthy",
                "risk_score_scaled": 5,
                "disease_percentile": 95,
            },
            {
                "code": "D",
                "name": "D",
                "risk_status": "Moderate",
                "risk_score_scaled": 40,
                "disease_percentile": 50,
            },
        ],
    }
    fake_metsights = _FakeMetsightsService(payload={}, report_payload=pro_payload)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get(f"/reports/{pro_id}/overview", headers=_auth_header(user_id))
    assert response.status_code == 200
    body = response.json()["data"]
    assert body["metabolic_age"] == 38.5
    assert body["positive_wins"]["low_risk"][0]["code"] == "C"
    assert [x["code"] for x in body["risk_analysis"]] == ["D", "C"]
    assert fake_metsights.report_calls == 1
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_engagement_blood_parameters_reads_blood_from_other_assessment_row(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Blood on FitPrint row is still served for engagement and Pro assessment blood APIs."""
    pro_id = 99221
    fitprint_id = 99222
    user_id = 39221
    engagement_id = 59221

    await _seed_assessment(
        test_db_session,
        assessment_id=pro_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_PRO_99221",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await _add_assessment_instance(
        test_db_session,
        assessment_id=fitprint_id,
        user_id=user_id,
        engagement_id=engagement_id,
        record_id="REC_FIT_99222",
        package_code="MY_FITNESS_PRINT",
        assessment_type_code="7",
    )

    test_db_session.add(
        IndividualHealthReport(
            report_id=79221,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=pro_id,
            reports={"metabolic_age": 40.0, "diseases": []},
            blood_parameters=None,
        )
    )
    test_db_session.add(
        IndividualHealthReport(
            report_id=79222,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=fitprint_id,
            reports={
                "fitness_specification": {"score": 70},
                "activity_specification": {"score": 65},
            },
            blood_parameters={"haemoglobin": 13.2, "haemoglobin_unit": "g/dL"},
        )
    )
    await test_db_session.commit()

    fake_metsights = _FakeMetsightsService(payload={"haemoglobin": 99}, should_fail=True)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    eng_response = await async_client.get(
        f"/reports/engagement/{engagement_id}/blood-parameters",
        headers=_auth_header(user_id),
    )
    assert eng_response.status_code == 200
    eng_groups = eng_response.json()["data"]
    assert eng_groups
    assert any(
        t.get("parameter_key") == "haemoglobin" and t.get("value") == 13.2
        for g in eng_groups
        for t in g.get("tests", [])
    )

    pro_response = await async_client.get(
        f"/reports/{pro_id}/blood-parameters",
        headers=_auth_header(user_id),
    )
    assert pro_response.status_code == 200
    pro_groups = pro_response.json()["data"]
    assert pro_groups
    assert any(
        t.get("parameter_key") == "haemoglobin" and t.get("value") == 13.2
        for g in pro_groups
        for t in g.get("tests", [])
    )
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


@pytest.mark.asyncio
async def test_get_overview_fetch_after_expire_does_not_missinggreenlet(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Regression: post-release work must use snapshots, not expired ORM attrs."""
    await _seed_assessment(
        test_db_session,
        assessment_id=99301,
        user_id=39301,
        engagement_id=59301,
        record_id="REC99301",
        package_code="MET_PRO",
        assessment_type_code="2",
    )
    await test_db_session.commit()
    test_db_session.expire_all()

    met_payload = {"metabolic_age": 31.0, "diseases": []}
    fake_metsights = _FakeMetsightsService(payload={"haemoglobin": 1}, report_payload=met_payload)
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99301/overview", headers=_auth_header(39301))
    assert response.status_code == 200, response.text
    assert response.json()["data"]["metabolic_age"] == 31.0
    assert fake_metsights.report_calls == 1
    fastapi_app.dependency_overrides.pop(get_reports_service, None)


async def _failing_healthians_digital_value(access_token: str, booking_id: str) -> dict:
    assert access_token == "fake-token"
    raise AppError(
        status_code=503,
        error_code="EXTERNAL_SERVICE_UNAVAILABLE",
        message="Healthians booking digital value request failed",
    )


@pytest.mark.asyncio
async def test_get_blood_parameters_provider_soft_fail_after_expire_uses_questionnaire(
    async_client,
    fastapi_app,
    test_db_session,
):
    """Regression: provider soft-fail after release must fall back without MissingGreenlet."""
    await _seed_assessment(
        test_db_session,
        assessment_id=99302,
        user_id=39302,
        engagement_id=59302,
        record_id="REC99302",
        diagnostic_package_id=99302,
        diagnostic_provider="healthians",
    )
    await _seed_glucose_questionnaire_response(
        test_db_session,
        assessment_instance_id=99302,
        category_id=89302,
        question_id=89302,
        option_id=89302,
        response_id=89302,
    )
    await test_db_session.commit()
    test_db_session.expire_all()

    fake_metsights = _FakeMetsightsService(
        payload={},
        fetch_collections_payload={
            "provider": {"code": "Healthians"},
            "reference_id": "9930200001",
        },
    )
    reports_service = ReportsService(
        repository=ReportsRepository(),
        assessments_repository=AssessmentsRepository(),
        metsights_service=fake_metsights,
        diagnostics_service=_FakeDiagnosticsService(),
        audit_service=AuditService(AuditRepository()),
        healthy_habits_service=HealthyHabitsService(QuestionnaireRepository()),
        questionnaire_repository=QuestionnaireRepository(),
        healthians_get_access_token=_fake_healthians_access_token,
        healthians_get_booking_digital_value=_failing_healthians_digital_value,
    )
    fastapi_app.dependency_overrides[get_reports_service] = lambda: reports_service

    response = await async_client.get("/reports/99302/blood-parameters", headers=_auth_header(39302))
    assert response.status_code == 200, response.text
    body = response.json()["data"]
    glucose_test = next(t for g in body for t in g["tests"] if t["parameter_key"] == "glucose_fasting")
    assert glucose_test["value"] == 91
    assert fake_metsights.fetch_collections_calls == 1
    fastapi_app.dependency_overrides.pop(get_reports_service, None)
