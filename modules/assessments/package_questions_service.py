"""Assessment package category linking service."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.assessments.models import AssessmentPackageCategory
from modules.assessments.repository import AssessmentsRepository
from modules.audit.service import AuditService
from modules.employee.service import EmployeeContext
from modules.questionnaire.repository import QuestionnaireRepository

_BLOOD_ENGAGEMENT_TYPE_CODES = frozenset(
    {
        "bio_ai",
        "bio_ai_with_consultation",
        "blood_test",
        "blood_test_with_consultation",
    }
)


def _normalize_int(value: int) -> int:
    if not isinstance(value, int) or value <= 0:
        raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
    return value


class AssessmentPackageCategoriesService:
    """Business logic for package-category linking."""

    def __init__(
        self,
        repository: AssessmentsRepository,
        questionnaire_repository: QuestionnaireRepository,
        audit_service: AuditService | None = None,
    ):
        self._repository = repository
        self._questionnaire_repository = questionnaire_repository
        self._audit_service = audit_service

    def _ensure_employee_access(self, employee: EmployeeContext | None) -> None:
        if employee is None:
            raise AppError(status_code=403, error_code="FORBIDDEN", message="You do not have permission to perform this action")

    def _require_audit_service(self) -> AuditService:
        if self._audit_service is None:
            raise RuntimeError("Audit service is required")
        return self._audit_service

    def _validate_exact_assignment_ids(self, *, requested_ids: list[int], assigned_ids: list[int], field_name: str) -> list[int]:
        requested_unique = list(dict.fromkeys(requested_ids))
        if len(requested_unique) != len(requested_ids):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"{field_name} contains duplicate ids",
            )
        if set(requested_unique) != set(assigned_ids):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"{field_name} must contain exactly the currently assigned ids",
            )
        return requested_unique

    async def list_categories_for_package(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        package_id: int,
    ) -> list[dict]:
        self._ensure_employee_access(employee)

        package_id = _normalize_int(package_id)

        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Package does not exist")

        links = await self._repository.list_package_categories(db, package_id=package_id)
        categories: list[dict] = []
        for link in links:
            category = await self._questionnaire_repository.get_category_by_id(db, link.category_id)
            if category is None:
                continue
            categories.append(
                {
                    "id": link.id,
                    "category_id": category.category_id,
                    "category_key": category.category_key,
                    "display_name": category.display_name,
                    "category_of": getattr(category, "category_of", "supershyft") or "supershyft",
                }
            )
        return categories

    async def list_categories_for_package_for_user(
        self,
        db: AsyncSession,
        *,
        package_id: int,
    ) -> list[dict]:
        package_id = _normalize_int(package_id)

        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Package does not exist")

        links = await self._repository.list_package_categories(db, package_id=package_id)
        categories: list[dict] = []
        for link in links:
            category = await self._questionnaire_repository.get_category_by_id(db, link.category_id)
            if category is None:
                continue
            categories.append(
                {
                    "id": link.id,
                    "category_id": category.category_id,
                    "category_key": category.category_key,
                    "display_name": category.display_name,
                    "category_of": getattr(category, "category_of", "supershyft") or "supershyft",
                }
            )
        return categories

    async def list_category_completion_for_assessment_instance(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
        category_of: str = "supershyft",
    ) -> list[dict]:
        """Package categories for the instance's package, with per-category complete/incomplete for that instance."""
        assessment_instance_id = _normalize_int(assessment_instance_id)

        row = await self._repository.get_instance_for_user(
            db,
            assessment_instance_id=assessment_instance_id,
            user_id=user_id,
        )
        if row is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")

        instance, _package = row
        package_id = int(instance.package_id)

        links = await self._repository.list_package_categories(db, package_id=package_id)
        categories: list[dict] = []
        for link in links:
            category = await self._questionnaire_repository.get_category_by_id(db, link.category_id)
            if category is None:
                continue
            cat_of = getattr(category, "category_of", "supershyft") or "supershyft"
            if category_of != "all" and cat_of != category_of:
                continue
            progress = await self._repository.get_category_progress(
                db,
                assessment_instance_id=int(instance.assessment_instance_id),
                category_id=category.category_id,
            )
            status = "incomplete"
            if progress is not None and (progress.status or "").strip().lower() == "complete":
                status = "complete"
            categories.append(
                {
                    "id": link.id,
                    "category_id": category.category_id,
                    "category_key": category.category_key,
                    "display_name": category.display_name,
                    "category_of": cat_of,
                    "status": status,
                }
            )
        return categories

    async def resolve_is_sample_collected_for_instance(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        assessment_instance_id: int,
    ) -> bool | None:
        """Null when engagement has no blood test; otherwise mirrors upcoming-slot collected_at semantics."""
        from sqlalchemy import select

        from modules.engagements.blood_bookings_repository import BloodBookingsRepository
        from modules.engagements.models import EngagementType
        from modules.engagements.repository import EngagementsRepository

        assessment_instance_id = _normalize_int(assessment_instance_id)

        row = await self._repository.get_instance_for_user_with_engagement(
            db,
            assessment_instance_id=assessment_instance_id,
            user_id=user_id,
        )
        if row is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_NOT_FOUND", message="Assessment does not exist")

        instance, _package, engagement = row
        if engagement is None or engagement.engagement_type is None:
            return None

        type_code = (
            await db.execute(
                select(EngagementType.code).where(EngagementType.id == engagement.engagement_type).limit(1)
            )
        ).scalar_one_or_none()
        if (type_code or "").strip() not in _BLOOD_ENGAGEMENT_TYPE_CODES:
            return None

        participant = await EngagementsRepository().get_participant_for_user_engagement(
            db,
            user_id=user_id,
            engagement_id=int(instance.engagement_id),
        )
        if participant is None:
            return False

        booking = await BloodBookingsRepository().get_current_collection(
            db,
            engagement_participant_id=int(participant.engagement_participant_id),
        )
        if booking is None:
            return False

        return booking.collected_at is not None

    async def add_categories_to_package(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        package_id: int,
        category_ids: list[int],
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> dict:
        self._ensure_employee_access(employee)

        package_id = _normalize_int(package_id)

        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Package does not exist")

        if not isinstance(category_ids, list) or len(category_ids) == 0:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")

        normalized_ids: list[int] = []
        seen: set[int] = set()
        for raw in category_ids:
            category_id = _normalize_int(raw)
            if category_id in seen:
                continue
            seen.add(category_id)
            normalized_ids.append(category_id)

        added: list[int] = []
        skipped: list[int] = []

        for category_id in normalized_ids:
            category = await self._questionnaire_repository.get_category_by_id(db, category_id)
            if category is None:
                raise AppError(
                    status_code=404,
                    error_code="QUESTIONNAIRE_CATEGORY_NOT_FOUND",
                    message="Category does not exist",
                )

            existing = await self._repository.get_package_category_link(db, package_id=package_id, category_id=category_id)
            if existing is not None:
                skipped.append(category_id)
                continue

            link = AssessmentPackageCategory(package_id=package_id, category_id=category_id)
            await self._repository.create_package_category_link(db, link)
            added.append(category_id)

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="EMPLOYEE_ADD_ASSESSMENT_PACKAGE_CATEGORIES",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
            session_id=None,
        )

        return {"package_id": package_id, "added_category_ids": added, "skipped_category_ids": skipped}

    async def remove_category_from_package(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        package_id: int,
        category_id: int,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> dict:
        self._ensure_employee_access(employee)

        package_id = _normalize_int(package_id)
        category_id = _normalize_int(category_id)

        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Package does not exist")

        deleted = await self._repository.delete_package_category_link(
            db, package_id=package_id, category_id=category_id
        )
        if deleted == 0:
            raise AppError(
                status_code=404,
                error_code="ASSESSMENT_PACKAGE_CATEGORY_NOT_FOUND",
                message="Category is not attached to this package",
            )

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="EMPLOYEE_REMOVE_ASSESSMENT_PACKAGE_CATEGORY",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
            session_id=None,
        )

        return {"package_id": package_id, "removed_category_id": category_id}

    async def reorder_categories_for_package(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        package_id: int,
        category_ids: list[int],
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> dict:
        self._ensure_employee_access(employee)
        package_id = _normalize_int(package_id)
        package = await self._repository.get_package_by_id(db, package_id=package_id)
        if package is None:
            raise AppError(status_code=404, error_code="ASSESSMENT_PACKAGE_NOT_FOUND", message="Package does not exist")

        assigned_ids = await self._repository.get_assigned_category_ids_for_package_ordered(
            db,
            package_id=package_id,
        )
        ordered_ids = self._validate_exact_assignment_ids(
            requested_ids=category_ids,
            assigned_ids=assigned_ids,
            field_name="category_ids",
        )
        await self._repository.reorder_package_categories(
            db,
            package_id=package_id,
            category_ids=ordered_ids,
        )

        audit = self._require_audit_service()
        await audit.log_event(
            db,
            action="EMPLOYEE_REORDER_ASSESSMENT_PACKAGE_CATEGORIES",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
            session_id=None,
        )
        return {"package_id": package_id, "category_ids": ordered_ids}
