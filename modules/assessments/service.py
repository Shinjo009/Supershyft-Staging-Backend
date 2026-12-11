"""Assessments service.

Business rules live here.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from common.blood_unit_normalizer import map_unit_to_metsights_option_value
from core.exceptions import AppError
from db.seed.blood_parameters_registry import (
    ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY,
    BLOOD_PARAMETER_CATEGORY_KEY,
    BLOOD_PARAMETER_INTERNAL_FALLBACKS,
    PRO_FEMALE_HORMONE_PLACEHOLDERS,
    UNITLESS_BLOOD_PARAMETER_KEYS,
)
from modules.audit.service import AuditService
from modules.assessments.models import AssessmentCategoryProgress, AssessmentInstance
from modules.assessments.repository import AssessmentsRepository
from modules.assessments.schemas import MetsightsRecordIdUpdate
from modules.employee.service import EmployeeContext
from modules.questionnaire.models import QuestionnaireOption, QuestionnaireResponse
from modules.questionnaire.repository import QuestionnaireRepository
from modules.reports.blood_booking_reports import (
    get_current_report_root,
    has_archived_diagnostic_blood_report,
    merged_blood_parameters_blob,
)
from modules.reports.blood_parameters_read_service import build_parameter_value_map
from modules.reports.blood_parameters_schemas import has_usable_provider_blood_parameters
from modules.reports.repository import ReportsRepository
from modules.users.models import User


_ALLOWED_USER_ASSESSMENT_STATUSES = {"active", "completed"}

_METSIGHTS_BLOOD_PACKAGE_CODES = frozenset(
    {"METSIGHTS_BASIC", "METSIGHTS_ESSENTIALS", "METSIGHTS_PRO"}
)

_PACKAGE_BLOOD_CATEGORY_KEYS: dict[str, tuple[str, ...]] = {
    "METSIGHTS_BASIC": (BLOOD_PARAMETER_CATEGORY_KEY,),
    "METSIGHTS_ESSENTIALS": (BLOOD_PARAMETER_CATEGORY_KEY,),
    "METSIGHTS_PRO": (BLOOD_PARAMETER_CATEGORY_KEY, ADVANCED_BLOOD_PARAMETER_CATEGORY_KEY),
}

_VITALS_BP_CATEGORY_KEY = "vitals"
_VITALS_BLOOD_PRESSURE_QUESTION_KEYS = frozenset(
    {"systolic_blood_pressure", "diastolic_blood_pressure"}
)
_VITALS_BLOOD_PRESSURE_FALLBACKS: dict[str, tuple[float, str]] = {
    "systolic_blood_pressure": (120.0, "0"),
    "diastolic_blood_pressure": (80.0, "0"),
}


def _normalize_status(value: str | None) -> str:
    return (value or "").strip().lower()


def _map_unit_to_option_value(unit: str | None, options: list[QuestionnaireOption]) -> str | None:
    """Map an IHR unit (display name or option code) to questionnaire option_value."""
    return map_unit_to_metsights_option_value(unit, options)


def _is_female_gender(gender: str | None) -> bool:
    normalized = (gender or "").strip().lower()
    return normalized in {"female", "f", "2", "woman", "women"}


def _internal_blood_fallback_entry(
    question_key: str,
    *,
    is_pro_female: bool,
) -> tuple[float, str] | None:
    """Return the default value for a missing blood answer, if one is configured.

    Luteinizing hormone and follicle-stimulating hormone use the same defaults
    for every gender. Those two stay required on the blood categories, so a
    missing lab value must be filled before the category can be marked complete.
    Testosterone defaults stay limited to Pro female participants.
    """
    if question_key in PRO_FEMALE_HORMONE_PLACEHOLDERS:
        if question_key in {"lh_value", "fsh_value"} or is_pro_female:
            return PRO_FEMALE_HORMONE_PLACEHOLDERS[question_key]
        return None
    return BLOOD_PARAMETER_INTERNAL_FALLBACKS.get(question_key)


def _should_replace_stale_hormone_placeholder(
    question_key: str,
    existing_answer: dict[str, Any],
    *,
    target_value: float,
    target_unit: str,
) -> bool:
    """Replace legacy Pro female hormone defaults that used wrong Metsights unit codes."""
    if question_key not in PRO_FEMALE_HORMONE_PLACEHOLDERS:
        return False
    raw_value = existing_answer.get("value")
    if raw_value is None:
        return False
    unit = str(existing_answer.get("unit") or "").strip()
    if unit != target_unit:
        return True
    if question_key == "testosterone":
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            return True
        if value >= 100:
            return True
    return False

class AssessmentsService:
    def __init__(
        self,
        repository: AssessmentsRepository,
        *,
        questionnaire_repository: QuestionnaireRepository | None = None,
        reports_repository: ReportsRepository | None = None,
        audit_service: AuditService | None = None,
    ):
        self._repository = repository
        self._questionnaire = questionnaire_repository
        self._reports = reports_repository
        self._audit_service = audit_service

    async def list_instances_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[AssessmentInstance]:
        return await self._repository.list_all_instances_for_engagement(db, engagement_id=engagement_id)

    async def ensure_instance_assigned(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
        package_id: int,
        ip_address: str,
        user_agent: str,
        endpoint: str,
        metsights_record_id: str | None = None,
    ) -> AssessmentInstance:
        """Ensure an assessment instance exists for this (user, engagement, package).

        This is idempotent.
        """

        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None or (package.status or "").lower() != "active":
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment package is not active")

        existing = await self._repository.get_instance_by_user_engagement_package(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            package_id=package_id,
        )
        if existing is not None:
            if metsights_record_id is not None:
                mid = (metsights_record_id or "").strip()
                ex_mid = (existing.metsights_record_id or "").strip()
                if mid:
                    if ex_mid and ex_mid != mid:
                        raise AppError(
                            status_code=409,
                            error_code="CONFLICT",
                            message="Metsights record id does not match existing assessment instance",
                        )
                    if not ex_mid:
                        await self._repository.set_metsights_record_id(
                            db,
                            assessment_instance_id=existing.assessment_instance_id,
                            metsights_record_id=mid,
                        )
                        existing.metsights_record_id = mid
            return existing

        mid_new = (metsights_record_id or "").strip() or None
        instance = AssessmentInstance(
            user_id=user_id,
            engagement_id=engagement_id,
            package_id=package_id,
            status="active",
            metsights_record_id=mid_new,
            assigned_at=datetime.now(timezone.utc),
            completed_at=None,
        )
        instance = await self._repository.create_instance(db, instance)
        package_categories = await self._repository.list_package_categories(db, package_id=package_id)
        for link in package_categories:
            existing_progress = await self._repository.get_category_progress(
                db,
                assessment_instance_id=instance.assessment_instance_id,
                category_id=link.category_id,
            )
            if existing_progress is not None:
                continue
            await self._repository.create_category_progress(
                db,
                AssessmentCategoryProgress(
                    assessment_instance_id=instance.assessment_instance_id,
                    category_id=link.category_id,
                    status="incomplete",
                    completed_at=None,
                ),
            )

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="SYSTEM_ASSIGN_ASSESSMENT_INSTANCE",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=user_id,
            session_id=None,
        )

        return instance

    async def create_instance_for_metsights_record(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
        package_id: int,
        metsights_record_id: str,
        metsights_is_complete: bool,
        ip_address: str,
        user_agent: str,
        endpoint: str,
        assigned_at: datetime | None = None,
    ) -> AssessmentInstance:
        """Create an assessment instance keyed by Metsights record id.

        Idempotent on ``metsights_record_id`` only. Allows multiple instances per
        (user_id, engagement_id, package_id) when Metsights record ids differ.
        """

        mid = (metsights_record_id or "").strip()
        if not mid:
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Metsights record id is missing")

        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None or (package.status or "").lower() != "active":
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment package is not active")

        existing = await self._repository.get_instance_by_metsights_record_id(db, metsights_record_id=mid)
        if existing is not None:
            if int(existing.user_id) != int(user_id):
                raise AppError(
                    status_code=409,
                    error_code="CONFLICT",
                    message="Metsights record id is already linked to another user",
                )
            return existing

        status = "completed" if metsights_is_complete else "active"
        completed_at = datetime.now(timezone.utc) if metsights_is_complete else None
        resolved_assigned_at = assigned_at if assigned_at is not None else datetime.now(timezone.utc)
        instance = AssessmentInstance(
            user_id=user_id,
            engagement_id=engagement_id,
            package_id=package_id,
            status=status,
            metsights_record_id=mid,
            assigned_at=resolved_assigned_at,
            completed_at=completed_at,
        )
        instance = await self._repository.create_instance(db, instance)
        package_categories = await self._repository.list_package_categories(db, package_id=package_id)
        for link in package_categories:
            existing_progress = await self._repository.get_category_progress(
                db,
                assessment_instance_id=instance.assessment_instance_id,
                category_id=link.category_id,
            )
            if existing_progress is not None:
                continue
            progress_status = "complete" if metsights_is_complete else "incomplete"
            progress_completed = datetime.now(timezone.utc) if metsights_is_complete else None
            await self._repository.create_category_progress(
                db,
                AssessmentCategoryProgress(
                    assessment_instance_id=instance.assessment_instance_id,
                    category_id=link.category_id,
                    status=progress_status,
                    completed_at=progress_completed,
                ),
            )

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="SYSTEM_ASSIGN_ASSESSMENT_INSTANCE",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=user_id,
            session_id=None,
        )

        return instance

    def _require_audit_service(self) -> AuditService:
        if self._audit_service is None:
            raise RuntimeError("Audit service is required")
        return self._audit_service

    async def get_instance_by_metsights_record_id(self, db: AsyncSession, metsights_record_id: str) -> AssessmentInstance | None:
        return await self._repository.get_instance_by_metsights_record_id(
            db, metsights_record_id=metsights_record_id
        )

    async def get_instances_by_metsights_record_ids(
        self, db: AsyncSession, metsights_record_ids: list[str]
    ) -> dict[str, AssessmentInstance]:
        return await self._repository.get_instances_by_metsights_record_ids(
            db, metsights_record_ids=metsights_record_ids
        )

    async def get_instance_by_id(self, db: AsyncSession, *, assessment_instance_id: int) -> AssessmentInstance | None:
        return await self._repository.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)

    async def get_package_by_id(self, db: AsyncSession, package_id: int):
        return await self._repository.get_package_by_id(db, package_id=package_id)

    async def get_first_category_id_for_question_in_package(
        self,
        db: AsyncSession,
        *,
        package_id: int,
        question_id: int,
    ) -> int | None:
        return await self._repository.get_first_category_id_for_question_in_package(
            db,
            package_id=package_id,
            question_id=question_id,
        )

    async def get_package_by_assessment_type_code(self, db: AsyncSession, *, assessment_type_code: str):
        return await self._repository.get_package_by_assessment_type_code(
            db, assessment_type_code=assessment_type_code
        )

    async def list_my_assessments(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        page: int,
        limit: int,
    ) -> tuple[list[tuple], int]:
        instances = await self._repository.list_instances_for_user(db, user_id=user_id, page=page, limit=limit)
        total = await self._repository.count_instances_for_user(db, user_id=user_id)
        return instances, total

    async def get_assessment_details_for_user(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        user_id: int,
    ):
        row = await self._repository.get_instance_for_user(
            db,
            assessment_instance_id=assessment_instance_id,
            user_id=user_id,
        )
        if row is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
        return row

    async def change_assessment_status_for_user(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        user_id: int,
        status: str,
        employee_ok: bool = False,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> AssessmentInstance:
        if employee_ok:
            instance = await self._repository.get_instance_by_id(db, assessment_instance_id)
            if instance is None:
                raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
        else:
            row = await self._repository.get_instance_for_user(
                db,
                assessment_instance_id=assessment_instance_id,
                user_id=user_id,
            )
            if row is None:
                raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
            instance, _package = row

        normalized = _normalize_status(status)
        if normalized not in _ALLOWED_USER_ASSESSMENT_STATUSES:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")

        current = _normalize_status(instance.status)

        if current == normalized:
            return instance

        if employee_ok:
            if current not in {"active", "completed"} or normalized not in {"active", "completed"}:
                raise AppError(
                    status_code=422,
                    error_code="INVALID_STATE",
                    message="Assessment status change is not allowed",
                )
        else:
            if current == "completed":
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is already completed")

            if current != "active":
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is not active")

            if normalized != "completed":
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment status change is not allowed")

        instance.status = normalized
        if normalized == "completed":
            instance.completed_at = datetime.now(timezone.utc)
        else:
            instance.completed_at = None
        instance = await self._repository.update_instance(db, instance)

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="EMPLOYEE_UPDATE_ASSESSMENT_STATUS" if employee_ok else "USER_UPDATE_ASSESSMENT_STATUS",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=user_id,
            session_id=None,
        )

        return instance

    async def set_metsights_record_id(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
        data: MetsightsRecordIdUpdate,
        current_employee: EmployeeContext,
    ) -> AssessmentInstance:
        instance = await self._repository.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")

        await self._repository.set_metsights_record_id(
            db,
            assessment_instance_id=assessment_instance_id,
            metsights_record_id=data.metsights_record_id.strip(),
        )

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="EMPLOYEE_SET_METSIGHTS_RECORD_ID",
            endpoint="/assessments/{assessment_id}/metsights-record-id",
            ip_address="0.0.0.0",
            user_agent="employee-api",
            user_id=None,
            session_id=None,
        )

        updated = await self._repository.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if updated is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")
        return updated

    async def submit_assessment_for_user(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
        ip_address: str,
        user_agent: str,
        endpoint: str,
        metsights_sync: object | None = None,
        source_assessment_instance_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """Mark questionnaire responses submitted, category progress and instance completed; push answers to Metsights."""

        if self._questionnaire is None:
            raise RuntimeError("QuestionnaireRepository is required for submit_assessment_for_user")

        instance = await self._repository.get_instance_by_id(db, assessment_instance_id=assessment_instance_id)
        if instance is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")

        if int(instance.user_id) != int(user_id):
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )

        current_status = (instance.status or "").lower()
        if current_status == "completed":
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is already completed")
        if current_status != "active":
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is not active")

        if instance.engagement_id is not None:
            from modules.engagements.repository import EngagementsRepository
            from modules.engagements.participant_eligibility import ensure_participant_paid

            participant = await EngagementsRepository().get_participant_for_user_engagement(
                db,
                user_id=int(user_id),
                engagement_id=int(instance.engagement_id),
            )
            if participant is not None:
                ensure_participant_paid(participant)

        if metsights_sync is not None:
            await metsights_sync.push_questionnaire_to_metsights_for_submit(
                db,
                assessment_instance_id=assessment_instance_id,
                current_user_id=user_id,
                source_assessment_instance_ids=source_assessment_instance_ids,
            )

        now = datetime.now(timezone.utc)

        package_categories = await self._repository.list_package_categories(db, package_id=instance.package_id)
        for link in package_categories:
            progress = await self._repository.get_category_progress(
                db,
                assessment_instance_id=assessment_instance_id,
                category_id=link.category_id,
            )
            if progress is None:
                progress = AssessmentCategoryProgress(
                    assessment_instance_id=assessment_instance_id,
                    category_id=link.category_id,
                    status="complete",
                    is_submitted=True,
                    completed_at=now,
                )
                await self._repository.create_category_progress(db, progress)
            else:
                progress.status = "complete"
                progress.is_submitted = True
                progress.completed_at = now
                await self._repository.update_category_progress(db, progress)

        instance.status = "completed"
        instance.completed_at = now
        await self._repository.update_instance(db, instance)

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="USER_SUBMIT_ASSESSMENT",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=user_id,
            session_id=None,
        )

        return {"message": "Assessment submitted successfully"}

    async def draft_blood_parameters_from_report(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
        employee_ok: bool = False,
        allow_completed: bool = False,
    ) -> dict[str, Any]:
        """Draft blood-parameter questionnaire answers from participant blood booking data."""

        if self._questionnaire is None:
            raise RuntimeError("QuestionnaireRepository is required for draft_blood_parameters_from_report")
        if self._reports is None:
            raise RuntimeError("ReportsRepository is required for draft_blood_parameters_from_report")

        if employee_ok:
            instance = await self._repository.get_instance_by_id(
                db, assessment_instance_id=assessment_instance_id
            )
            if instance is None:
                raise AppError(
                    status_code=404,
                    error_code="ASSESSMENT_NOT_FOUND",
                    message="Assessment does not exist",
                )
            package = await self._repository.get_package_by_id(db, package_id=int(instance.package_id))
        else:
            row = await self._repository.get_instance_for_user(
                db,
                assessment_instance_id=assessment_instance_id,
                user_id=user_id,
            )
            if row is None:
                raise AppError(
                    status_code=404,
                    error_code="ASSESSMENT_NOT_FOUND",
                    message="Assessment does not exist",
                )
            instance, package = row

        package_code = (getattr(package, "package_code", None) or "").strip() if package is not None else ""
        if package_code not in _METSIGHTS_BLOOD_PACKAGE_CODES:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Assessment package is not eligible for blood parameter import",
            )

        required_category_keys = _PACKAGE_BLOOD_CATEGORY_KEYS[package_code]
        package_links = await self._repository.list_package_categories(db, package_id=int(instance.package_id))
        linked_category_keys: set[str] = set()
        for link in package_links:
            category = await self._questionnaire.get_category_by_id(db, link.category_id)
            if category is None:
                continue
            if (category.category_of or "").strip().lower() != "metsights":
                continue
            key = (category.category_key or "").strip()
            if key:
                linked_category_keys.add(key)

        missing = [key for key in required_category_keys if key not in linked_category_keys]
        if missing:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message=(
                    "Assessment package is not linked to required blood parameter categories: "
                    + ", ".join(missing)
                ),
            )

        mrid = (instance.metsights_record_id or "").strip()
        if not mrid:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Assessment has no Metsights record id",
            )

        current_status = (instance.status or "").lower()
        if allow_completed:
            if current_status not in {"active", "completed"}:
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is not active")
        else:
            if current_status == "completed":
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is already completed")
            if current_status != "active":
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Assessment is not active")

        blood_root = await get_current_report_root(
            db,
            user_id=int(instance.user_id),
            engagement_id=int(instance.engagement_id),
        )
        blood_blob = merged_blood_parameters_blob(blood_root)

        if not has_usable_provider_blood_parameters(blood_blob):
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Blood parameters report is not available",
            )

        values_by_key = build_parameter_value_map(blood_blob)
        category_results: list[dict[str, Any]] = []
        total_drafted = 0
        changed_keys: set[str] = set()

        for category_key in required_category_keys:
            category = await self._questionnaire.get_category_by_key_and_category_of(
                db,
                category_key=category_key,
                category_of="metsights",
            )
            if category is None:
                raise AppError(
                    status_code=422,
                    error_code="INVALID_STATE",
                    message=f"Category '{category_key}' is not configured",
                )

            questions = await self._questionnaire.list_questions_by_category(
                db,
                category_id=int(category.category_id),
            )
            drafted = 0
            skipped: list[str] = []

            for question in questions:
                question_key = (question.question_key or "").strip()
                if not question_key:
                    continue
                if (question.status or "").strip().lower() != "active":
                    skipped.append(f"{question_key}:inactive")
                    continue

                entry = values_by_key.get(question_key)
                if entry is None:
                    skipped.append(f"{question_key}:no_value")
                    continue

                value, unit = entry
                if question_key in UNITLESS_BLOOD_PARAMETER_KEYS:
                    answer: dict[str, Any] = {"value": value, "unit": "0"}
                else:
                    options = await self._questionnaire.list_options_for_question(
                        db,
                        question_id=int(question.question_id),
                    )
                    option_value = _map_unit_to_option_value(unit, options)
                    if option_value is None:
                        skipped.append(f"{question_key}:unmappable_unit")
                        continue
                    answer = {"value": value, "unit": option_value}

                resolved_cat_ids = await self._questionnaire.resolve_category_ids_for_question(
                    db,
                    question_id=int(question.question_id),
                    package_id=int(instance.package_id),
                )
                if not resolved_cat_ids:
                    resolved_cat_ids = [int(category.category_id)]

                existing = await self._questionnaire.get_response_by_instance_and_question_id(
                    db,
                    assessment_instance_id=int(instance.assessment_instance_id),
                    question_id=int(question.question_id),
                )
                if existing is None or existing.answer != answer:
                    changed_keys.add(category_key)
                if existing is not None:
                    existing.answer = answer
                    existing.category_ids = resolved_cat_ids
                    await self._questionnaire.update_response(db, existing)
                else:
                    await self._questionnaire.create_response(
                        db,
                        QuestionnaireResponse(
                            assessment_instance_id=int(instance.assessment_instance_id),
                            question_id=int(question.question_id),
                            category_ids=resolved_cat_ids,
                            answer=answer,
                        ),
                    )
                drafted += 1

            total_drafted += drafted
            category_results.append(
                {
                    "category": category_key,
                    "responses_drafted": drafted,
                    "skipped": skipped,
                }
            )

        await self._sync_blood_category_progress(
            db,
            instance=instance,
            category_keys=required_category_keys,
            changed_category_keys=changed_keys,
        )

        return {
            "assessment_instance_id": int(instance.assessment_instance_id),
            "package_code": package_code,
            "responses_drafted": total_drafted,
            "categories": category_results,
        }

    async def redraft_blood_questionnaire_responses(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
        allow_completed: bool = True,
    ) -> dict[str, Any]:
        """Re-draft blood ``questionnaire_responses`` from IHR lab data, then internal defaults.

        1. ``draft_blood_parameters_from_report`` — overwrite/create answers from
           ``individual_health_report.blood_parameters`` (Healthians values + mapped units).
        2. ``draft_blood_parameter_internal_fallbacks`` — fill remaining mandatory keys
           from configured averages. LH and FSH defaults apply for every gender;
           testosterone defaults stay Pro-female only (including refresh of legacy
           wrong hormone unit codes).
        """
        report_result = await self.draft_blood_parameters_from_report(
            db,
            user_id=user_id,
            assessment_instance_id=assessment_instance_id,
            allow_completed=allow_completed,
        )
        instance = await self._repository.get_instance_by_id(
            db, assessment_instance_id=assessment_instance_id
        )
        fallback_result: dict[str, Any] = {"responses_drafted": 0, "category_keys": []}
        if (
            instance is not None
            and instance.engagement_id is not None
            and await has_archived_diagnostic_blood_report(
                db,
                user_id=user_id,
                engagement_id=int(instance.engagement_id),
            )
        ):
            fallback_result = await self.draft_blood_parameter_internal_fallbacks(
                db,
                user_id=user_id,
                assessment_instance_id=assessment_instance_id,
            )
        from_report = int(report_result.get("responses_drafted") or 0)
        from_fallbacks = int(fallback_result.get("responses_drafted") or 0)
        return {
            "assessment_instance_id": int(assessment_instance_id),
            "responses_drafted": from_report + from_fallbacks,
            "responses_drafted_from_report": from_report,
            "responses_drafted_from_fallbacks": from_fallbacks,
            "from_report": report_result,
            "from_fallbacks": fallback_result,
        }

    async def draft_blood_parameter_internal_fallbacks(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
        category_keys: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Fill missing mandatory blood answers with internal average fallbacks.

        Only writes when a response is absent or has no usable ``value``. Existing
        real values are left unchanged. Intended for full-report Metsights push
        retries — not for partial reports.
        """
        if self._questionnaire is None:
            raise RuntimeError(
                "QuestionnaireRepository is required for draft_blood_parameter_internal_fallbacks"
            )

        instance = await self._repository.get_instance_by_id(
            db, assessment_instance_id=assessment_instance_id
        )
        if instance is None:
            raise AppError(
                status_code=404,
                error_code="ASSESSMENT_NOT_FOUND",
                message="Assessment does not exist",
            )
        if int(instance.user_id) != int(user_id):
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )

        package = await self._repository.get_package_by_id(db, package_id=int(instance.package_id))
        package_code = (getattr(package, "package_code", None) or "").strip() if package is not None else ""
        if category_keys is None:
            keys = list(_PACKAGE_BLOOD_CATEGORY_KEYS.get(package_code, ()))
        else:
            keys = [str(k).strip() for k in category_keys if str(k).strip()]

        user_row = await db.get(User, int(user_id))
        is_pro_female = package_code == "METSIGHTS_PRO" and _is_female_gender(
            getattr(user_row, "gender", None) if user_row is not None else None
        )

        total_drafted = 0
        changed_keys: set[str] = set()
        drafted_keys: list[str] = []

        for category_key in keys:
            category = await self._questionnaire.get_category_by_key_and_category_of(
                db,
                category_key=category_key,
                category_of="metsights",
            )
            if category is None:
                continue

            questions = await self._questionnaire.list_questions_by_category(
                db,
                category_id=int(category.category_id),
            )
            for question in questions:
                question_key = (question.question_key or "").strip()
                if not question_key:
                    continue
                if (question.status or "").strip().lower() != "active":
                    continue

                fallback_entry = _internal_blood_fallback_entry(
                    question_key,
                    is_pro_female=is_pro_female,
                )
                if fallback_entry is None:
                    continue

                existing = await self._questionnaire.get_response_by_instance_and_question_id(
                    db,
                    assessment_instance_id=int(instance.assessment_instance_id),
                    question_id=int(question.question_id),
                )
                value, unit_code = fallback_entry
                if existing is not None:
                    existing_answer = existing.answer if isinstance(existing.answer, dict) else {}
                    if existing_answer.get("value") is not None:
                        replace_stale_hormone = (
                            question_key in PRO_FEMALE_HORMONE_PLACEHOLDERS
                            and _should_replace_stale_hormone_placeholder(
                                question_key,
                                existing_answer,
                                target_value=float(value),
                                target_unit=str(unit_code),
                            )
                        )
                        if not replace_stale_hormone:
                            continue

                if question_key in UNITLESS_BLOOD_PARAMETER_KEYS:
                    answer: dict[str, Any] = {"value": value, "unit": "0"}
                else:
                    options = await self._questionnaire.list_options_for_question(
                        db,
                        question_id=int(question.question_id),
                    )
                    option_value = _map_unit_to_option_value(unit_code, options)
                    if option_value is None and options:
                        # Fallbacks use Metsights option codes; if options are not
                        # seeded yet, still push the configured code.
                        option_value = unit_code
                    if option_value is None:
                        continue
                    answer = {"value": value, "unit": option_value}

                resolved_cat_ids = await self._questionnaire.resolve_category_ids_for_question(
                    db,
                    question_id=int(question.question_id),
                    package_id=int(instance.package_id),
                )
                if not resolved_cat_ids:
                    resolved_cat_ids = [int(category.category_id)]

                if existing is None or existing.answer != answer:
                    changed_keys.add(category_key)
                if existing is not None:
                    existing.answer = answer
                    existing.category_ids = resolved_cat_ids
                    await self._questionnaire.update_response(db, existing)
                else:
                    await self._questionnaire.create_response(
                        db,
                        QuestionnaireResponse(
                            assessment_instance_id=int(instance.assessment_instance_id),
                            question_id=int(question.question_id),
                            category_ids=resolved_cat_ids,
                            answer=answer,
                        ),
                    )
                total_drafted += 1
                drafted_keys.append(question_key)

        if keys:
            await self._sync_blood_category_progress(
                db,
                instance=instance,
                category_keys=tuple(keys),
                changed_category_keys=changed_keys,
            )

        return {
            "assessment_instance_id": int(instance.assessment_instance_id),
            "responses_drafted": total_drafted,
            "fallback_keys": drafted_keys,
            "category_keys": keys,
        }

    async def is_vitals_blood_pressure_missing(
        self,
        db: AsyncSession,
        *,
        assessment_instance_id: int,
    ) -> bool:
        """Return True when systolic or diastolic BP has no usable local answer."""
        if self._questionnaire is None:
            raise RuntimeError(
                "QuestionnaireRepository is required for is_vitals_blood_pressure_missing"
            )

        category = await self._questionnaire.get_category_by_key_and_category_of(
            db,
            category_key=_VITALS_BP_CATEGORY_KEY,
            category_of="metsights",
        )
        if category is None:
            return True

        questions = await self._questionnaire.list_questions_by_category(
            db,
            category_id=int(category.category_id),
        )
        for question in questions:
            question_key = (question.question_key or "").strip()
            if question_key not in _VITALS_BLOOD_PRESSURE_QUESTION_KEYS:
                continue
            if (question.status or "").strip().lower() != "active":
                continue

            existing = await self._questionnaire.get_response_by_instance_and_question_id(
                db,
                assessment_instance_id=int(assessment_instance_id),
                question_id=int(question.question_id),
            )
            if existing is None or bool(getattr(existing, "is_carried_forward", False)):
                return True
            existing_answer = existing.answer if isinstance(existing.answer, dict) else {}
            if existing_answer.get("value") is None:
                return True

        return False

    async def draft_vitals_blood_pressure_fallbacks(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
    ) -> dict[str, Any]:
        """Fill missing systolic/diastolic BP with default 120/80 mmHG.

        Only writes when a response is absent or has no usable ``value``.
        """
        if self._questionnaire is None:
            raise RuntimeError(
                "QuestionnaireRepository is required for draft_vitals_blood_pressure_fallbacks"
            )

        instance = await self._repository.get_instance_by_id(
            db, assessment_instance_id=assessment_instance_id
        )
        if instance is None:
            raise AppError(
                status_code=404,
                error_code="ASSESSMENT_NOT_FOUND",
                message="Assessment does not exist",
            )
        if int(instance.user_id) != int(user_id):
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )

        category = await self._questionnaire.get_category_by_key_and_category_of(
            db,
            category_key=_VITALS_BP_CATEGORY_KEY,
            category_of="metsights",
        )
        if category is None:
            return {
                "assessment_instance_id": int(assessment_instance_id),
                "responses_drafted": 0,
                "fallback_keys": [],
            }

        total_drafted = 0
        changed_keys: set[str] = set()
        drafted_keys: list[str] = []

        questions = await self._questionnaire.list_questions_by_category(
            db,
            category_id=int(category.category_id),
        )
        for question in questions:
            question_key = (question.question_key or "").strip()
            if not question_key or question_key not in _VITALS_BLOOD_PRESSURE_FALLBACKS:
                continue
            if (question.status or "").strip().lower() != "active":
                continue

            existing = await self._questionnaire.get_response_by_instance_and_question_id(
                db,
                assessment_instance_id=int(instance.assessment_instance_id),
                question_id=int(question.question_id),
            )
            if existing is not None and not bool(getattr(existing, "is_carried_forward", False)):
                existing_answer = existing.answer if isinstance(existing.answer, dict) else {}
                if existing_answer.get("value") is not None:
                    continue

            value, unit_code = _VITALS_BLOOD_PRESSURE_FALLBACKS[question_key]
            options = await self._questionnaire.list_options_for_question(
                db,
                question_id=int(question.question_id),
            )
            option_value = _map_unit_to_option_value(unit_code, options)
            if option_value is None and options:
                option_value = unit_code
            if option_value is None:
                option_value = unit_code
            answer: dict[str, Any] = {"value": value, "unit": option_value}

            resolved_cat_ids = await self._questionnaire.resolve_category_ids_for_question(
                db,
                question_id=int(question.question_id),
                package_id=int(instance.package_id),
            )
            if not resolved_cat_ids:
                resolved_cat_ids = [int(category.category_id)]

            if existing is None or existing.answer != answer:
                changed_keys.add(_VITALS_BP_CATEGORY_KEY)
            if existing is not None:
                existing.answer = answer
                existing.category_ids = resolved_cat_ids
                existing.is_carried_forward = False
                await self._questionnaire.update_response(db, existing)
            else:
                await self._questionnaire.create_response(
                    db,
                    QuestionnaireResponse(
                        assessment_instance_id=int(instance.assessment_instance_id),
                        question_id=int(question.question_id),
                        category_ids=resolved_cat_ids,
                        answer=answer,
                        is_carried_forward=False,
                    ),
                )
            total_drafted += 1
            drafted_keys.append(question_key)

        if total_drafted > 0:
            await self._sync_blood_category_progress(
                db,
                instance=instance,
                category_keys=(_VITALS_BP_CATEGORY_KEY,),
                changed_category_keys=changed_keys,
            )

        return {
            "assessment_instance_id": int(instance.assessment_instance_id),
            "responses_drafted": total_drafted,
            "fallback_keys": drafted_keys,
        }

    async def _sync_blood_category_progress(
        self,
        db: AsyncSession,
        *,
        instance: AssessmentInstance,
        category_keys: tuple[str, ...],
        changed_category_keys: set[str] | None = None,
    ) -> None:
        """Update category progress for drafted blood categories.

        Categories in ``changed_category_keys`` had an answer added or changed, so a previous
        MetSights push is stale: ``is_submitted`` is cleared and the next push sends them (JRN-5).
        """
        changed = changed_category_keys or set()
        from modules.questionnaire.service import QuestionnaireService
        from modules.users.repository import UsersRepository

        if self._questionnaire is None:
            return

        q_service = QuestionnaireService(
            repository=self._questionnaire,
            users_repository=UsersRepository(),
        )
        now = datetime.now(timezone.utc)

        for category_key in category_keys:
            category = await self._questionnaire.get_category_by_key_and_category_of(
                db,
                category_key=category_key,
                category_of="metsights",
            )
            if category is None:
                continue

            all_required_answered = await q_service.is_category_complete(
                db,
                assessment_instance_id=int(instance.assessment_instance_id),
                category_id=int(category.category_id),
                user_id=int(instance.user_id),
            )

            progress = await self._repository.get_category_progress(
                db,
                assessment_instance_id=int(instance.assessment_instance_id),
                category_id=int(category.category_id),
            )

            if progress is not None and category_key in changed and progress.is_submitted:
                progress.is_submitted = False
                await self._repository.update_category_progress(db, progress)

            if all_required_answered:
                if progress is None:
                    await self._repository.create_category_progress(
                        db,
                        AssessmentCategoryProgress(
                            assessment_instance_id=int(instance.assessment_instance_id),
                            category_id=int(category.category_id),
                            status="complete",
                            completed_at=now,
                        ),
                    )
                elif (progress.status or "").strip().lower() != "complete":
                    progress.status = "complete"
                    progress.completed_at = now
                    await self._repository.update_category_progress(db, progress)
            elif progress is not None and (progress.status or "").strip().lower() == "complete":
                progress.status = "incomplete"
                progress.completed_at = None
                await self._repository.update_category_progress(db, progress)
