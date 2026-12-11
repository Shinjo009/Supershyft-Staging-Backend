"""Engagement console service."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from common.masking import mask_email, mask_phone
from common.phone import to_healthians_mobile
from core.config import settings
from core.exceptions import AppError
from modules.diagnostics.healthians import client as healthians_client
from modules.diagnostics.healthians.sync_log import (
    finalize_healthians_sync_log_isolated,
    log_healthians_call,
    persist_healthians_sync_log_isolated,
)
from modules.diagnostics.models import DiagnosticPackage
from modules.diagnostics.orange_health.booking_helpers import is_orange_health
from modules.diagnostics.redcliffe.booking_helpers import is_redcliffe
from modules.engagements.console import home_collection_orange, home_collection_redcliffe
from modules.metsights.service import outbound_last_name
from modules.engagements.diagnostic_package_resolution import (
    engagement_has_diagnostic_package,
    healthians_gender_code,
    is_split_diagnostic_engagement,
    resolve_diagnostic_package_id,
)
from modules.employee.access_control import (
    ensure_console_access,
    ensure_employee_present,
    has_route_admin_scope,
    ensure_engagement_running,
    ensure_participant_department_access,
    resolve_org_manager_scope_for_organization,
)
from modules.employee.models import EmployeeRole
from modules.employee.service import EmployeeContext
from modules.organizations.models import Organization
from modules.assessments.package_questions_service import AssessmentPackageCategoriesService
from modules.assessments.repository import AssessmentsRepository
from modules.assessments.service import AssessmentsService
from modules.engagements.models import BloodCollectionType, Engagement, EngagementParticipant
from modules.engagements.participant_list_filters import (
    ParticipantListFilters,
    filters_are_active,
)
from modules.engagements.repository import EngagementsRepository
from modules.engagements.service import _participant_enrollment_to_dict
from db.transaction import release_request_transaction
from modules.geocoding.client import search_places
from modules.metsights.sync_service import MetsightsSyncService
from modules.questionnaire.service import QuestionnaireService
from modules.users.models import User
from modules.users.repository import UsersRepository
from modules.bookings import service as booking_service

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

_BARCODE_COLLECTED_MESSAGE = (
    "Barcode collected. You can proceed with the next booking."
)


def _raise_console_book_partner_error_after_barcode_saved(
    message: str,
    *,
    error_code: str,
    barcode: str,
    status_code: int = 422,
) -> None:
    raise AppError(
        status_code=status_code,
        error_code=error_code,
        message=message,
        details={"barcode_saved": True, "barcode": barcode},
    )


def _console_book_barcode_soft_success(
    *,
    engagement_participant_id: int,
    user_id: int,
    barcode: str,
    internal_reason: str | None = None,
) -> dict[str, Any]:
    """Internal/transport failure after barcode was committed; phlebo can continue."""
    if internal_reason:
        logger.warning(
            "Console book internal failure after barcode save user_id=%s: %s",
            user_id,
            internal_reason,
        )
    return {
        "status": False,
        "booking_created": False,
        "barcode_saved": True,
        "internal_failure": True,
        "message": _BARCODE_COLLECTED_MESSAGE,
        "booking_id": None,
        "barcode": barcode,
        "engagement_participant_id": engagement_participant_id,
        "user_id": user_id,
    }

_CONSOLE_PARTICIPANT_FIELDS = (
    "engagement_participant_id",
    "engagement_id",
    "user_id",
    "first_name",
    "last_name",
    "phone",
    "email",
    "age",
    "address",
    "pin_code",
    "city",
    "slot_start_time",
    "engagement_date",
    "participants_employee_id",
    "participant_department",
    "participant_blood_group",
    "consultations",
    "barcode",
    "booking_id",
)


def _console_participant_to_dict(row: tuple) -> dict[str, Any]:
    """Slim + PII-masked participant payload for console list only."""
    full = _participant_enrollment_to_dict(row)
    slim = {key: full.get(key) for key in _CONSOLE_PARTICIPANT_FIELDS}
    slim["phone"] = mask_phone(slim.get("phone"))
    slim["email"] = mask_email(slim.get("email"))
    return slim


def _to_healthians_gender(raw: str | None) -> str | None:
    return healthians_gender_code(raw)


def _format_healthians_dob(user: User) -> str | None:
    if user.date_of_birth is not None:
        return user.date_of_birth.strftime("%d/%m/%Y")
    return None


def _assessment_instance_to_dict(instance, package) -> dict:
    return {
        "assessment_instance_id": instance.assessment_instance_id,
        "package_id": instance.package_id,
        "package_code": getattr(package, "package_code", None) if package is not None else None,
        "package_display_name": getattr(package, "display_name", None) if package is not None else None,
        "assessment_type_code": getattr(package, "assessment_type_code", None) if package is not None else None,
        "engagement_id": instance.engagement_id,
        "status": instance.status,
        "metsights_record_id": instance.metsights_record_id,
        "assigned_at": instance.assigned_at,
        "completed_at": instance.completed_at,
    }



def _provider_key(raw_provider) -> str:
    if raw_provider is not None and hasattr(raw_provider, "value"):
        return str(raw_provider.value).strip().lower()
    return str(raw_provider or "").strip().lower()

class ConsoleService:
    def __init__(
        self,
        repository: EngagementsRepository,
        users_repository: UsersRepository | None = None,
        assessments_repository: AssessmentsRepository | None = None,
        assessments_service: AssessmentsService | None = None,
        categories_service: AssessmentPackageCategoriesService | None = None,
        questionnaire_service: QuestionnaireService | None = None,
        metsights_sync_service: MetsightsSyncService | None = None,
    ):
        self._repository = repository
        self._users_repository = users_repository or UsersRepository()
        self._assessments_repository = assessments_repository or AssessmentsRepository()
        self._assessments_service = assessments_service
        self._categories_service = categories_service
        self._questionnaire_service = questionnaire_service
        self._metsights_sync_service = metsights_sync_service

    async def _ensure_assessment_instances_for_participant(
        self,
        db: AsyncSession,
        *,
        engagement: Engagement,
        user_id: int,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> None:
        """Ensure journey-visible assessment rows exist for an enrolled console participant."""
        if self._assessments_service is None:
            return
        participant = await self._repository.get_participant_for_user_engagement(
            db,
            user_id=user_id,
            engagement_id=int(engagement.engagement_id),
        )
        if participant is not None:
            from modules.engagements.participant_eligibility import ensure_participant_paid

            ensure_participant_paid(participant)
        package_id = engagement.assessment_package_id
        if package_id is not None:
            await self._assessments_service.ensure_instance_assigned(
                db,
                user_id=user_id,
                engagement_id=int(engagement.engagement_id),
                package_id=int(package_id),
                ip_address=ip_address,
                user_agent=user_agent,
                endpoint=endpoint,
            )
        if bool(engagement.enroll_for_fitprint_full):
            fitprint_package = await self._assessments_service.get_package_by_assessment_type_code(
                db,
                assessment_type_code="7",
            )
            if fitprint_package is not None:
                await self._assessments_service.ensure_instance_assigned(
                    db,
                    user_id=user_id,
                    engagement_id=int(engagement.engagement_id),
                    package_id=int(fitprint_package.package_id),
                    ip_address=ip_address,
                    user_agent=user_agent,
                    endpoint=endpoint,
                )

    async def _resolve_console_participant_department_slugs(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext | None = None,
        partner=None,
        engagement: Engagement,
    ) -> set[str] | None:
        from modules.employee.access_control import org_manager_contact_id

        contact_id = org_manager_contact_id(employee=employee, partner=partner)
        if contact_id is None or engagement.organization_id is None:
            return None
        organization = await db.get(Organization, engagement.organization_id)
        if organization is None:
            return set()
        scope = resolve_org_manager_scope_for_organization(organization, contact_id)
        if scope is None:
            return set()
        return scope.participant_department_slugs_for_city(engagement.city)

    async def _ensure_console_participant_access(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext | None = None,
        partner=None,
        engagement_id: int,
        user_id: int,
    ) -> EngagementParticipant:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(
                status_code=404,
                error_code="ENGAGEMENT_NOT_FOUND",
                message="Engagement does not exist",
            )

        participant = await self._repository.get_participant_for_user_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(
                status_code=404,
                error_code="PARTICIPANT_NOT_FOUND",
                message="Participant is not enrolled in this engagement",
            )

        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )
        return participant

    async def _ensure_participant_department_scope(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext | None,
        partner,
        engagement: Engagement,
        participant: EngagementParticipant,
    ) -> None:
        """Org managers limited to some departments/cities may only act on those participants."""
        from modules.employee.access_control import org_manager_contact_id

        contact_id = org_manager_contact_id(employee=employee, partner=partner)
        if contact_id is None or engagement.organization_id is None:
            return
        organization = await db.get(Organization, engagement.organization_id)
        if organization is None:
            return
        scope = resolve_org_manager_scope_for_organization(organization, contact_id)
        if scope is not None:
            ensure_participant_department_access(
                scope,
                engagement_city=engagement.city,
                participant_department=participant.participant_department,
            )

    async def _reload_participant(
        self,
        db: AsyncSession,
        engagement_participant_id: int,
    ) -> EngagementParticipant:
        result = await db.execute(
            select(EngagementParticipant).where(
                EngagementParticipant.engagement_participant_id == engagement_participant_id
            )
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise AppError(
                status_code=404,
                error_code="PARTICIPANT_NOT_FOUND",
                message="Participant is not enrolled in this engagement",
            )
        return participant

    async def _ensure_console_participant_instance(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
        assessment_instance_id: int,
    ):
        row = await self._assessments_repository.get_instance_for_user(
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
        instance, _package = row
        if int(instance.engagement_id or 0) != int(engagement_id):
            raise AppError(
                status_code=404,
                error_code="ASSESSMENT_NOT_FOUND",
                message="Assessment does not exist",
            )
        return row

    async def _ensure_console_write_access(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> Engagement:
        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(
                status_code=404,
                error_code="ENGAGEMENT_NOT_FOUND",
                message="Engagement does not exist",
            )
        ensure_engagement_running(engagement)
        return engagement

    def _require_categories_service(self) -> AssessmentPackageCategoriesService:
        if self._categories_service is None:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="Assessment categories service is not configured",
            )
        return self._categories_service

    def _require_questionnaire_service(self) -> QuestionnaireService:
        if self._questionnaire_service is None:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="Questionnaire service is not configured",
            )
        return self._questionnaire_service

    def _require_metsights_sync_service(self) -> MetsightsSyncService:
        if self._metsights_sync_service is None:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="Metsights sync service is not configured",
            )
        return self._metsights_sync_service

    @staticmethod
    async def _engagement_to_console_dict(
        db: AsyncSession,
        engagement: Engagement,
        *,
        participant_count: int,
    ) -> dict:
        diagnostic_provider: str | None = None
        if engagement.diagnostic_package_id:
            pkg = (
                await db.execute(
                    select(DiagnosticPackage).where(
                        DiagnosticPackage.diagnostic_package_id == engagement.diagnostic_package_id
                    )
                )
            ).scalar_one_or_none()
            if pkg is not None:
                diagnostic_provider = pkg.diagnostic_provider
        return {
            "engagement_id": engagement.engagement_id,
            "engagement_name": engagement.engagement_name,
            "engagement_code": engagement.engagement_code,
            "start_date": engagement.start_date,
            "end_date": engagement.end_date,
            "status": engagement.status,
            "participant_count": participant_count,
            "blood_collection_type": engagement.blood_collection_type.value if engagement.blood_collection_type else None,
            "consultation_mode": engagement.consultation_mode.value if engagement.consultation_mode else None,
            "diagnostic_provider": diagnostic_provider,
        }

    async def list_console_engagements(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext | None = None,
        partner=None,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[dict], int]:
        from modules.partners.models import PartnerRole

        if employee is not None and has_route_admin_scope(employee):
            engagements = await self._repository.list_scheduled_or_running_engagements(db)
        elif partner is not None:
            from modules.employee.access_control import is_organization_manager_partner
            from modules.partners.models import PartnerRole

            if is_organization_manager_partner(partner):
                assigned = await self._repository.list_engagements_for_assigned_org_contact_person(
                    db,
                    contact_id=partner.partner_id,
                )
                engagements = []
                for engagement in assigned:
                    if engagement.organization_id is None:
                        continue
                    organization = await db.get(Organization, engagement.organization_id)
                    if organization is None:
                        continue
                    scope = resolve_org_manager_scope_for_organization(organization, partner.partner_id)
                    if scope is not None and scope.can_access_engagement_city(engagement.city):
                        engagements.append(engagement)
            else:
                role = partner.role.value if hasattr(partner.role, "value") else str(partner.role or "")
                if role != PartnerRole.phlebo.value:
                    raise AppError(
                        status_code=403,
                        error_code="FORBIDDEN",
                        message="You do not have permission to perform this action",
                    )
                engagements = await self._repository.list_running_engagements_for_assigned_partner(
                    db, partner_id=partner.partner_id
                )
        elif employee is not None and employee.role == EmployeeRole.organization_manager:
            assigned = await self._repository.list_engagements_for_assigned_org_contact_person(
                db,
                contact_id=employee.employee_id,
            )
            engagements = []
            for engagement in assigned:
                if engagement.organization_id is None:
                    continue
                organization = await db.get(Organization, engagement.organization_id)
                if organization is None:
                    continue
                scope = resolve_org_manager_scope_for_organization(organization, employee.employee_id)
                if scope is not None and scope.can_access_engagement_city(engagement.city):
                    engagements.append(engagement)
        else:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )
        total = len(engagements)
        start = (page - 1) * limit
        page_engagements = engagements[start : start + limit]
        engagement_ids = [int(e.engagement_id) for e in page_engagements]
        counts_by_id = await self._repository.count_distinct_participants_by_engagement_ids(
            db,
            engagement_ids=engagement_ids,
        )
        items: list[dict] = []
        for e in page_engagements:
            items.append(
                await self._engagement_to_console_dict(
                    db,
                    e,
                    participant_count=counts_by_id.get(int(e.engagement_id), 0),
                )
            )
        return items, total

    async def get_engagement_for_console(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(
                status_code=404,
                error_code="ENGAGEMENT_NOT_FOUND",
                message="Engagement does not exist",
            )

        department_slugs = await self._resolve_console_participant_department_slugs(
            db,
            employee=employee,
            engagement=engagement,
        )
        participant_count = await self._repository.count_distinct_participants_for_engagement(
            db,
            engagement_id=engagement_id,
            participant_department_slugs=department_slugs,
        )
        result = await self._engagement_to_console_dict(
            db, engagement, participant_count=participant_count
        )
        result["booking_readiness"] = await self._camp_booking_readiness(db, engagement)
        return result

    async def _camp_booking_readiness(self, db: AsyncSession, engagement: Engagement) -> dict:
        if engagement.blood_collection_type == BloodCollectionType.home_collection:
            return {"ready": True, "issues": []}

        issues: list[dict[str, str]] = []
        seen_messages: set[str] = set()

        def add_issue(code: str, message: str) -> None:
            if message in seen_messages:
                return
            seen_messages.add(message)
            issues.append({"code": code, "message": message})

        status = (engagement.status or "").strip().lower()
        if status != "running":
            display_status = (engagement.status or "unknown").strip()
            add_issue(
                "ENGAGEMENT_NOT_RUNNING",
                f"The engagement is {display_status}, not running. Bookings open once it is running.",
            )

        if not engagement_has_diagnostic_package(engagement):
            add_issue(
                "NO_DIAGNOSTIC_PACKAGE",
                "No blood test package is set for this camp.",
            )

        male_id = engagement.diagnostic_package_id_male
        female_id = engagement.diagnostic_package_id_female
        split = is_split_diagnostic_engagement(engagement)
        if split and (male_id is None) != (female_id is None):
            add_issue(
                "SPLIT_PACKAGE_INCOMPLETE",
                "The male or female blood test package is missing for this camp.",
            )

        packages_to_check: list[tuple[int, str | None]] = []
        if split:
            if male_id is not None:
                packages_to_check.append((int(male_id), "male"))
            if female_id is not None:
                packages_to_check.append((int(female_id), "female"))
        elif engagement.diagnostic_package_id is not None:
            packages_to_check.append((int(engagement.diagnostic_package_id), None))

        for pkg_id, gender_label in packages_to_check:
            pkg = (
                await db.execute(
                    select(DiagnosticPackage).where(DiagnosticPackage.diagnostic_package_id == pkg_id)
                )
            ).scalar_one_or_none()
            if pkg is None:
                add_issue(
                    "PACKAGE_NOT_FOUND",
                    "The blood test package set for this camp does not exist.",
                )
                continue
            raw_provider = pkg.diagnostic_provider
            if raw_provider is not None and hasattr(raw_provider, "value"):
                provider = str(raw_provider.value).strip().lower()
            else:
                provider = str(raw_provider or "").strip().lower()
            if provider != "healthians":
                # Matches book_participant: camp barcode booking is Healthians-only.
                add_issue(
                    "PACKAGE_PROVIDER_UNSUPPORTED",
                    "Camp booking supports Healthians blood test packages only.",
                )
            from modules.diagnostics.healthians.deal_ids import is_custom_diagnostic_package

            package_code_missing = not (pkg.external_package_code or "").strip()
            if package_code_missing and not is_custom_diagnostic_package(pkg):
                if gender_label:
                    add_issue(
                        "PACKAGE_EXTERNAL_CODE_MISSING",
                        f"The blood test package has no external package ID (deal ID) for the {gender_label} package.",
                    )
                else:
                    add_issue(
                        "PACKAGE_EXTERNAL_CODE_MISSING",
                        "The blood test package has no external package ID (deal ID).",
                    )

        if engagement.external_camp_id is None:
            add_issue(
                "EXTERNAL_CAMP_ID_MISSING",
                "The camp has no external camp ID (Healthians camp ID).",
            )

        missing_location: list[str] = []
        if engagement.latitude is None:
            missing_location.append("latitude")
        if engagement.longitude is None:
            missing_location.append("longitude")
        if not (engagement.pincode or "").strip():
            missing_location.append("pincode")
        if missing_location:
            if len(missing_location) == 1:
                loc_text = missing_location[0]
            elif len(missing_location) == 2:
                loc_text = f"{missing_location[0]} and {missing_location[1]}"
            else:
                loc_text = f"{missing_location[0]}, {missing_location[1]} and {missing_location[2]}"
            add_issue(
                "LOCATION_MISSING",
                f"The camp location is incomplete: {loc_text} are required.",
            )

        return {"ready": len(issues) == 0, "issues": issues}

    async def get_console_filter_facets(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
    ) -> dict[str, list[str]]:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)
        collection_dates = await self._repository.list_distinct_engagement_dates_for_engagement(
            db,
            engagement_id=engagement_id,
        )
        departments = await self._repository.list_distinct_participant_departments_for_engagement(
            db,
            engagement_id=engagement_id,
        )
        return {"collection_dates": collection_dates, "departments": departments}

    async def list_participants_for_console(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        page: int,
        limit: int,
        filters: ParticipantListFilters | None = None,
    ) -> tuple[list[dict], int]:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(
                status_code=404,
                error_code="ENGAGEMENT_NOT_FOUND",
                message="Engagement does not exist",
            )

        department_slugs = await self._resolve_console_participant_department_slugs(
            db,
            employee=employee,
            engagement=engagement,
        )

        active_filters = filters if filters is not None and filters_are_active(filters) else None

        participants = await self._repository.list_participants_by_engagement_id(
            db,
            engagement_id=engagement_id,
            page=page,
            limit=limit,
            participant_department_slugs=department_slugs,
            filters=active_filters,
        )
        total = await self._repository.count_distinct_participants_for_engagement(
            db,
            engagement_id=engagement_id,
            participant_department_slugs=department_slugs,
            filters=active_filters,
        )

        ep_ids = [int(row[0]) for row in participants if row[0] is not None]
        participant_rows: dict[int, EngagementParticipant] = {}
        if ep_ids:
            ep_result = await db.execute(
                select(EngagementParticipant).where(
                    EngagementParticipant.engagement_participant_id.in_(ep_ids)
                )
            )
            for ep in ep_result.scalars().all():
                participant_rows[int(ep.engagement_participant_id)] = ep

        from modules.engagements.participant_location import overlay_console_display_address

        result: list[dict] = []
        for row in participants:
            slim = _console_participant_to_dict(row)
            ep = participant_rows.get(int(row[0])) if row[0] is not None else None
            overlay_console_display_address(slim, participant=ep, engagement=engagement)
            result.append(slim)
        return result, total

    async def book_participant(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        barcode: str,
        sync_collection_to_now: bool | None = None,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(
                status_code=404,
                error_code="ENGAGEMENT_NOT_FOUND",
                message="Engagement does not exist",
            )
        ensure_engagement_running(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(
                status_code=404,
                error_code="PARTICIPANT_NOT_FOUND",
                message="Participant is not enrolled in this engagement",
            )
        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)

        from modules.employee.access_control import org_manager_contact_id

        contact_id = org_manager_contact_id(employee=employee, partner=partner)
        if contact_id is not None and engagement.organization_id is not None:
            organization = await db.get(Organization, engagement.organization_id)
            if organization is not None:
                scope = resolve_org_manager_scope_for_organization(organization, contact_id)
                if scope is not None:
                    ensure_participant_department_access(
                        scope,
                        engagement_city=engagement.city,
                        participant_department=participant.participant_department,
                    )

        from modules.engagements.blood_bookings_access import has_active_booking

        if await has_active_booking(db, participant):
            raise AppError(
                status_code=409,
                error_code="BOOKING_ALREADY_EXISTS",
                message="A Healthians booking already exists for this participant",
            )

        if not engagement_has_diagnostic_package(engagement):
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Engagement has no diagnostic package configured",
            )

        if (
            engagement.latitude is None
            or engagement.longitude is None
            or not (engagement.pincode or "").strip()
        ):
            raise AppError(
                status_code=422,
                error_code="MISSING_LOCATION",
                message="Engagement is missing latitude, longitude, or pincode",
            )

        if not settings.HEALTHIANS_CHECKSUM_KEY:
            raise AppError(
                status_code=500,
                error_code="CONFIG_ERROR",
                message="Healthians checksum key is not configured",
            )

        user = await self._users_repository.get_user_by_id(db, user_id=user_id)
        if user is None:
            raise AppError(
                status_code=404,
                error_code="USER_NOT_FOUND",
                message="User does not exist",
            )

        first_name = (user.first_name or "").strip()
        last_name = outbound_last_name(user.last_name)
        phone_raw = (user.phone or "").strip()
        gender = _to_healthians_gender(user.gender)
        dob = _format_healthians_dob(user)
        if not first_name or not phone_raw or gender is None or (user.age is None and dob is None):
            raise AppError(
                status_code=422,
                error_code="INCOMPLETE_PARTICIPANT_PROFILE",
                message="Participant profile is missing required fields (first name, phone, gender, age or date of birth)",
            )

        diagnostic_package = await self._diagnostic_package_for_participant(
            db,
            engagement,
            user_gender=user.gender,
        )
        provider = (diagnostic_package.diagnostic_provider or "").strip()
        if _provider_key(diagnostic_package.diagnostic_provider) != "healthians":
            # Camp (barcode) booking is implemented for Healthians only. Booking anything else here
            # would create a Healthians booking while cancel/reschedule route to the package's lab.
            raise AppError(
                status_code=422,
                error_code="CAMP_PROVIDER_UNSUPPORTED",
                message=(
                    "Camp barcode booking supports Healthians packages only; this camp's blood test "
                    f"package uses {provider or 'no provider'}."
                ),
            )
        from modules.diagnostics.healthians.deal_ids import (
            is_custom_diagnostic_package,
            resolve_healthians_deal_ids,
        )

        package_code_missing = not (diagnostic_package.external_package_code or "").strip()
        if engagement.external_camp_id is None or (
            package_code_missing and not is_custom_diagnostic_package(diagnostic_package)
        ):
            raise AppError(
                status_code=422,
                error_code="MISSING_DIAGNOSTIC_CONFIG",
                message="Engagement is missing external camp ID or diagnostic package is missing external package ID",
            )

        phone = to_healthians_mobile(phone_raw)
        if len(phone) != 10:
            raise AppError(
                status_code=422,
                error_code="INVALID_PHONE",
                message="Participant phone must be a valid 10-digit mobile number",
            )

        customer_name = f"{first_name} {last_name}".strip().upper()
        lat = str(engagement.latitude)
        long = str(engagement.longitude)
        zipcode = str(engagement.pincode).strip()
        relation = (user.relationship or "self").strip() or "self"
        vendor_billing_user_id = str(participant.booked_by_user_id)
        provider_label = (provider or "healthians").lower()

        # Snapshot ORM attrs before release_request_transaction (read-only rollback expires instances).
        user_age = user.age
        user_email = (user.email or "").strip()
        external_camp_id = engagement.external_camp_id
        engagement_sub_locality = (engagement.sub_locality or "").strip()
        engagement_address = (engagement.address or "").strip()
        package_deal_ids = await resolve_healthians_deal_ids(db, diagnostic_package)
        engagement_participant_id = participant.engagement_participant_id
        trimmed_barcode = barcode.strip()

        # Heal missing journey assessments for late/failed onboard enrollments before we
        # commit barcode + release the request transaction for Healthians I/O.
        await self._ensure_assessment_instances_for_participant(
            db,
            engagement=engagement,
            user_id=user_id,
            ip_address="",
            user_agent="engagement-console",
            endpoint=f"/engagements/{engagement_id}/console/participants/{user_id}/book",
        )

        # BK-9: claim the participant before any lab I/O so two devices can't both book it.
        from modules.bookings.booking_fulfillment import (
            release_manual_booking_claim,
            try_claim_manual_booking,
        )

        prior_fulfillment_status = participant.booking_fulfillment_status
        if not await try_claim_manual_booking(db, engagement_participant_id=engagement_participant_id):
            raise AppError(
                status_code=409,
                error_code="BOOKING_IN_PROGRESS",
                message=(
                    "A lab booking for this participant is already in progress. Wait a few minutes "
                    "and refresh before trying again."
                ),
            )
        await db.refresh(participant, ["booking_fulfillment_status", "booking_fulfillment_updated_at"])
        # The claim holds the row lock: a booking another device finished meanwhile is visible now.
        if await has_active_booking(db, participant):
            raise AppError(
                status_code=409,
                error_code="BOOKING_ALREADY_EXISTS",
                message="A Healthians booking already exists for this participant",
            )

        async def _release_claim() -> None:
            await release_manual_booking_claim(
                db,
                engagement_participant_id=engagement_participant_id,
                prior_status=prior_fulfillment_status,
            )

        # Persist barcode before Healthians I/O so it survives API outages / booking failures.
        # release_request_transaction commits this write (and the claim).
        await self._repository.update_participant_barcode(
            db,
            engagement_participant_id=engagement_participant_id,
            barcode=trimmed_barcode,
        )
        await release_request_transaction(db)

        try:
            access_token = await healthians_client.get_access_token()
        except Exception as exc:
            logger.warning(
                "Console book: Healthians token failed after barcode save engagement_id=%s user_id=%s: %s",
                engagement_id,
                user_id,
                exc,
            )
            await _release_claim()
            return _console_book_barcode_soft_success(
                engagement_participant_id=engagement_participant_id,
                user_id=user_id,
                barcode=trimmed_barcode,
                internal_reason=str(exc),
            )

        serviceability_url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/checkServiceabilityByLocation_v2"
        serviceability_payload = {
            "lat": lat,
            "long": long,
            "zipcode": zipcode,
            "is_ppmc_booking": 0,
        }
        serviceability_log_id = await persist_healthians_sync_log_isolated(
            engagement_id=engagement_id,
            user_id=user_id,
            provider=provider_label,
            api_url=serviceability_url,
            request_payload=serviceability_payload,
            status="pending",
        )

        try:
            serviceability_response = await healthians_client.check_serviceability_by_location_v2(
                access_token,
                lat=lat,
                long=long,
                zipcode=zipcode,
                is_ppmc_booking=0,
            )
            await finalize_healthians_sync_log_isolated(
                sync_log_id=serviceability_log_id,
                status="success" if serviceability_response.get("status") else "failed",
                response_payload=serviceability_response,
            )
        except Exception as exc:
            await finalize_healthians_sync_log_isolated(
                sync_log_id=serviceability_log_id,
                status="failed",
                error_message=str(exc),
            )
            await _release_claim()
            return _console_book_barcode_soft_success(
                engagement_participant_id=engagement_participant_id,
                user_id=user_id,
                barcode=trimmed_barcode,
                internal_reason=str(exc),
            )

        if not serviceability_response.get("status"):
            message = serviceability_response.get("message") or "Location is not serviceable"
            await _release_claim()
            _raise_console_book_partner_error_after_barcode_saved(
                message,
                error_code="LOCATION_NOT_SERVICEABLE",
                barcode=trimmed_barcode,
            )

        zone_data = serviceability_response.get("data") or {}
        zone_id_raw = zone_data.get("zone_id")
        if zone_id_raw is None:
            await _release_claim()
            _raise_console_book_partner_error_after_barcode_saved(
                "Serviceability response did not include zone_id",
                error_code="LOCATION_NOT_SERVICEABLE",
                barcode=trimmed_barcode,
                status_code=502,
            )
        zone_id = int(zone_id_raw)

        booking_payload = {
            "customer": [
                {
                    "customer_id": str(user_id),
                    "customer_name": customer_name,
                    "relation": relation,
                    "age": user_age,
                    "dob": dob or "",
                    "gender": gender,
                    "contact_number": phone,
                    "email": user_email,
                    "barcode": trimmed_barcode,
                }
            ],
            "camp_id": external_camp_id,
            "slot": {"slot_id": ""},
            "sample_collected": "y",
            "package": [{"deal_id": package_deal_ids}],
            "customer_calling_number": phone,
            "billing_cust_name": customer_name,
            "gender": gender,
            "mobile": phone,
            "email": user_email,
            "sub_locality": engagement_sub_locality,
            "latitude": lat,
            "longitude": long,
            "address": engagement_address,
            "zipcode": zipcode,
            "hard_copy": 0,
            "vendor_billing_user_id": vendor_billing_user_id,
            "payment_option": "prepaid",
            "discounted_price": 0,
            "zone_id": zone_id,
        }

        booking_url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/createBooking_v3"
        booking_log_id = await persist_healthians_sync_log_isolated(
            engagement_id=engagement_id,
            user_id=user_id,
            provider=provider_label,
            api_url=booking_url,
            request_payload=booking_payload,
            status="pending",
        )

        try:
            booking_response = await healthians_client.create_booking_v3(
                access_token,
                booking_payload,
                checksum_key=settings.HEALTHIANS_CHECKSUM_KEY,
            )
            if not booking_response.get("status"):
                await finalize_healthians_sync_log_isolated(
                    sync_log_id=booking_log_id,
                    status="failed",
                    response_payload=booking_response,
                    error_message=booking_response.get("message"),
                )
                # Healthians rejected the booking: nothing was created, a retry is safe.
                await _release_claim()
                _raise_console_book_partner_error_after_barcode_saved(
                    booking_response.get("message") or "Healthians booking failed",
                    error_code="HEALTHIANS_BOOKING_FAILED",
                    barcode=trimmed_barcode,
                )

            healthians_booking_id = booking_response.get("booking_id")
            if not healthians_booking_id:
                await finalize_healthians_sync_log_isolated(
                    sync_log_id=booking_log_id,
                    status="failed",
                    response_payload=booking_response,
                    error_message="Missing booking_id in Healthians response",
                )
                _raise_console_book_partner_error_after_barcode_saved(
                    "Healthians response did not include booking_id",
                    error_code="HEALTHIANS_BOOKING_FAILED",
                    barcode=trimmed_barcode,
                    status_code=502,
                )

            await finalize_healthians_sync_log_isolated(
                sync_log_id=booking_log_id,
                status="success",
                response_payload=booking_response,
            )
        except AppError:
            raise
        except Exception as exc:
            await finalize_healthians_sync_log_isolated(
                sync_log_id=booking_log_id,
                status="failed",
                error_message=str(exc),
            )
            # createBooking was sent and the outcome is unknown (timeout etc.): keep the claim so an
            # immediate retry can't create a second booking. It goes stale after 15 minutes.
            outcome_unknown = _console_book_barcode_soft_success(
                engagement_participant_id=engagement_participant_id,
                user_id=user_id,
                barcode=trimmed_barcode,
                internal_reason=str(exc),
            )
            outcome_unknown["booking_outcome_unknown"] = True
            return outcome_unknown

        if sync_collection_to_now is None:
            effective_sync_collection = (
                engagement.blood_collection_type != BloodCollectionType.home_collection
            )
        else:
            effective_sync_collection = sync_collection_to_now
        collected_at = datetime.now(_IST) if effective_sync_collection else None

        await self._repository.update_participant_healthians_booking(
            db,
            engagement_participant_id=engagement_participant_id,
            barcode=trimmed_barcode,
            booking_id=str(healthians_booking_id),
            collected_at=collected_at,
        )
        from modules.bookings.booking_fulfillment import mark_fulfillment_succeeded_if_booked

        await mark_fulfillment_succeeded_if_booked(
            db,
            participant=participant,
            booking_id=str(healthians_booking_id),
        )

        result = {
            "status": booking_response.get("status"),
            "booking_created": True,
            "barcode_saved": True,
            "message": booking_response.get("message"),
            "lead_id": booking_response.get("lead_id"),
            "booking_id": str(healthians_booking_id),
            "resCode": booking_response.get("resCode"),
            "tatDetail": booking_response.get("tatDetail"),
            "barcode": trimmed_barcode,
            "engagement_participant_id": engagement_participant_id,
            "user_id": user_id,
        }
        if collected_at is not None:
            result["collected_at"] = collected_at.isoformat()
        return result

    async def cancel_participant_booking(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        remarks: str,
        cancellation_explanation: str | None = None,
    ) -> dict:
        from modules.bookings.service import cancel_participant_booking_by_provider

        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(
                status_code=404,
                error_code="ENGAGEMENT_NOT_FOUND",
                message="Engagement does not exist",
            )
        ensure_engagement_running(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(
                status_code=404,
                error_code="PARTICIPANT_NOT_FOUND",
                message="Participant is not enrolled in this engagement",
            )
        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )

        result = await cancel_participant_booking_by_provider(
            db,
            participant=participant,
            engagement=engagement,
            remarks=remarks,
            cancellation_explanation=cancellation_explanation,
            repository=self._repository,
        )
        return result

    async def list_participant_assessments(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
    ) -> list[dict]:
        await self._ensure_console_participant_access(
            db,
            employee=employee,
            partner=partner,
            engagement_id=engagement_id,
            user_id=user_id,
        )

        instances = await self._assessments_repository.list_instances_for_user_engagement(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
        )
        data: list[dict] = []
        for instance in instances:
            package = await self._assessments_repository.get_package_by_id(
                db,
                package_id=int(instance.package_id),
            )
            data.append(_assessment_instance_to_dict(instance, package))
        return data

    async def get_participant_assessment_status(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        assessment_instance_id: int,
        category_of: str = "supershyft",
    ) -> list[dict]:
        await self._ensure_console_participant_access(
            db,
            employee=employee,
            partner=partner,
            engagement_id=engagement_id,
            user_id=user_id,
        )
        await self._ensure_console_participant_instance(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=assessment_instance_id,
        )

        return await self._require_categories_service().list_category_completion_for_assessment_instance(
            db,
            user_id=user_id,
            assessment_instance_id=assessment_instance_id,
            category_of=category_of,
        )

    async def get_participant_questionnaire(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        assessment_instance_id: int,
        category_id: int,
    ) -> dict:
        participant = await self._ensure_console_participant_access(
            db,
            employee=employee,
            partner=partner,
            engagement_id=engagement_id,
            user_id=user_id,
        )
        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)
        await self._ensure_console_participant_instance(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=assessment_instance_id,
        )

        return await self._require_questionnaire_service().get_questionnaire_for_user(
            db,
            user_id=user_id,
            assessment_instance_id=assessment_instance_id,
            category_id=category_id,
            question_filter="all",
        )

    async def upsert_participant_questionnaire_responses(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        assessment_instance_id: int,
        category_id: int,
        responses: list[dict],
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> None:
        participant = await self._ensure_console_participant_access(
            db,
            employee=employee,
            partner=partner,
            engagement_id=engagement_id,
            user_id=user_id,
        )
        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)
        await self._ensure_console_write_access(db, engagement_id=engagement_id)
        await self._ensure_console_participant_instance(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=assessment_instance_id,
        )

        await self._require_questionnaire_service().upsert_responses_for_user(
            db,
            user_id=user_id,
            assessment_instance_id=assessment_instance_id,
            category_id=category_id,
            responses=responses,
            ip_address=ip_address,
            user_agent=user_agent,
            endpoint=endpoint,
        )

    async def submit_participant_assessment_category(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        assessment_instance_id: int,
        category: str,
        category_of: str,
    ) -> dict:
        participant = await self._ensure_console_participant_access(
            db,
            employee=employee,
            partner=partner,
            engagement_id=engagement_id,
            user_id=user_id,
        )
        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)
        await self._ensure_console_write_access(db, engagement_id=engagement_id)
        await self._ensure_console_participant_instance(
            db,
            user_id=user_id,
            engagement_id=engagement_id,
            assessment_instance_id=assessment_instance_id,
        )

        return await self._require_metsights_sync_service().submit_category_to_metsights(
            db,
            assessment_instance_id=assessment_instance_id,
            user_id=user_id,
            category_key=category,
            category_of=category_of,
        )

    # ── Home-collection booking flow ──────────────────────────────────────

    async def _diagnostic_package_for_participant(
        self,
        db: AsyncSession,
        engagement: Engagement,
        *,
        user_gender: str | None,
    ) -> DiagnosticPackage:
        package_id = resolve_diagnostic_package_id(engagement, user_gender=user_gender)
        pkg = (
            await db.execute(
                select(DiagnosticPackage).where(DiagnosticPackage.diagnostic_package_id == package_id)
            )
        ).scalar_one_or_none()
        if pkg is None:
            raise AppError(
                status_code=422,
                error_code="INVALID_STATE",
                message="Diagnostic package does not exist",
            )
        provider = (pkg.diagnostic_provider or "").strip().lower()
        if provider not in ("healthians", "orange_health", "redcliffe"):
            raise AppError(
                status_code=422,
                error_code="INVALID_DIAGNOSTIC_PROVIDER",
                message="Diagnostic provider is not supported for home collection",
            )
        return pkg

    async def _load_home_collection_package_for_engagement(
        self,
        db: AsyncSession,
        engagement: Engagement,
        *,
        user_id: int,
    ) -> DiagnosticPackage:
        user = await self._users_repository.get_user_by_id(db, user_id=user_id)
        return await self._diagnostic_package_for_participant(
            db,
            engagement,
            user_gender=user.gender if user is not None else None,
        )

    async def _load_healthians_package_for_engagement(
        self,
        db: AsyncSession,
        engagement: Engagement,
        *,
        user_id: int,
    ) -> DiagnosticPackage:
        user = await self._users_repository.get_user_by_id(db, user_id=user_id)
        return await self._diagnostic_package_for_participant(
            db,
            engagement,
            user_gender=user.gender if user is not None else None,
        )

    @staticmethod
    def _ensure_home_collection_engagement(engagement: Engagement) -> None:
        if engagement.blood_collection_type != BloodCollectionType.home_collection:
            raise AppError(
                status_code=422,
                error_code="NOT_HOME_COLLECTION",
                message="This action is only allowed for home collection engagements",
            )

    @staticmethod
    def _parse_slot_time(slot_str: str) -> time:
        text = (slot_str or "").strip()
        if not text:
            raise ValueError("Empty slot time")
        meridiem_match = re.search(r"\b(AM|PM)\b", text, re.IGNORECASE)
        meridiem = meridiem_match.group(1).upper() if meridiem_match else None
        time_part = re.sub(r"\s*(AM|PM)\s*", "", text, flags=re.IGNORECASE).strip()
        segments = time_part.split(":")
        if len(segments) < 2:
            raise ValueError(f"Invalid slot time format: {slot_str}")
        hour = int(segments[0])
        minute = int(segments[1])
        if meridiem == "PM" and hour != 12:
            hour += 12
        elif meridiem == "AM" and hour == 12:
            hour = 0
        return time(hour, minute)

    async def check_home_collection_service_availability(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        address_line: str,
        landmark: str | None,
        city: str,
        pincode: str,
        for_reschedule: bool = False,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")
        ensure_engagement_running(engagement)
        self._ensure_home_collection_engagement(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db, user_id=user_id, engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(status_code=404, error_code="PARTICIPANT_NOT_FOUND", message="Participant is not enrolled in this engagement")
        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )
        from modules.engagements.blood_bookings_access import current_booking_id, has_active_booking

        if for_reschedule:
            if not (await current_booking_id(db, participant) or "").strip():
                raise AppError(
                    status_code=422,
                    error_code="NO_BOOKING",
                    message="No booking exists for this participant",
                )
        elif await has_active_booking(db, participant):
            raise AppError(status_code=409, error_code="BOOKING_ALREADY_EXISTS", message="A booking already exists for this participant")

        pkg = await self._load_home_collection_package_for_engagement(db, engagement, user_id=user_id)

        from modules.diagnostics.redcliffe.booking_helpers import (
            geocoded_dict_from_participant,
            participant_address_matches_form,
        )

        address_unchanged = participant_address_matches_form(
            participant,
            address_line=address_line,
            landmark=landmark,
            city=city,
            pincode=pincode,
        )
        if for_reschedule and (participant.address or "").strip() and not address_unchanged:
            # No lab's reschedule API takes an address: saving a new one here would leave the
            # phlebotomist going to the old address while the console shows the new one.
            raise AppError(
                status_code=422,
                error_code="RESCHEDULE_ADDRESS_CHANGE_NOT_SUPPORTED",
                message=(
                    "The lab keeps the booked address when rescheduling. To collect at a different "
                    "address, cancel this booking and book again."
                ),
            )
        reuse_stored_location = (
            for_reschedule
            and address_unchanged
            and participant.latitude is not None
            and participant.longitude is not None
        )

        engagement_participant_id = participant.engagement_participant_id

        from modules.platform_settings.repository import PlatformSettingsRepository

        primary = await PlatformSettingsRepository().resolve_geocoding_provider(db)

        await release_request_transaction(db)

        if reuse_stored_location:
            # Same address as the booking: keep its coordinates instead of a coarser re-geocode.
            geocoded = geocoded_dict_from_participant(participant)
        elif is_redcliffe(pkg):
            from modules.diagnostics.redcliffe import service as redcliffe_location_service

            geocoded = await redcliffe_location_service.resolve_coordinates_for_booking(
                db,
                address_line=address_line,
                landmark=landmark,
                city=city,
                pincode=pincode,
                engagement_id=engagement_id,
                user_id=user_id,
            )
        else:
            results = await search_places(
                f"{city.strip()} {pincode.strip()}",
                limit=1,
                primary=primary,
                engagement_id=engagement_id,
                user_id=user_id,
            )
            geocoded = results[0] if results else {}

        latitude = geocoded.get("latitude")
        longitude = geocoded.get("longitude")
        if latitude is None or longitude is None:
            if is_redcliffe(pkg):
                raise AppError(
                    status_code=422,
                    error_code="REDCLIFFE_LOCATION_LOOKUP_FAILED",
                    message="Could not resolve location via Redcliffe. Check address, city, and pincode.",
                )
            raise AppError(status_code=422, error_code="GEOCODE_FAILED", message="Could not geocode address")

        participant = await self._reload_participant(db, engagement_participant_id)
        participant.address = address_line.strip()
        participant.sub_locality = address_line.strip()
        participant.landmark = landmark.strip() if landmark else None
        participant.pincode = pincode.strip()
        participant.city = city.strip()
        participant.state = geocoded.get("state")
        participant.country = geocoded.get("country")
        participant.latitude = latitude
        participant.longitude = longitude
        await db.flush()
        await db.commit()

        if is_orange_health(pkg):
            participant = await self._reload_participant(db, engagement_participant_id)
            return await home_collection_orange.check_serviceability(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                participant=participant,
                latitude=float(latitude),
                longitude=float(longitude),
            )

        if is_redcliffe(pkg):
            participant = await self._reload_participant(db, engagement_participant_id)
            return await home_collection_redcliffe.check_serviceability(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                participant=participant,
                latitude=float(latitude),
                longitude=float(longitude),
            )

        lat = str(latitude)
        lng = str(longitude)
        zipcode = pincode.strip()
        access_token = await healthians_client.get_access_token()

        serviceability_url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/checkServiceabilityByLocation_v2"
        serviceability_payload = {"lat": lat, "long": lng, "zipcode": zipcode, "is_ppmc_booking": 0}

        try:
            resp = await healthians_client.check_serviceability_by_location_v2(
                access_token, lat=lat, long=lng, zipcode=zipcode, is_ppmc_booking=0,
            )
        except Exception as exc:
            logger.exception("Healthians serviceability check failed for user %s", user_id)
            await log_healthians_call(
                db, engagement_id=engagement_id, user_id=user_id, provider="healthians",
                api_url=serviceability_url, request_payload=serviceability_payload,
                status="failed", error_message=str(exc),
            )
            raise AppError(status_code=502, error_code="HEALTHIANS_SERVICEABILITY_FAILED", message=str(exc)) from exc

        await log_healthians_call(
            db, engagement_id=engagement_id, user_id=user_id, provider="healthians",
            api_url=serviceability_url, request_payload=serviceability_payload,
            response_payload=resp, status="success" if resp.get("status") else "failed",
        )

        if not resp.get("status"):
            raise AppError(
                status_code=422,
                error_code="LOCATION_NOT_SERVICEABLE",
                message=resp.get("message") or "This location is not serviceable.",
            )

        zone_id = (resp.get("data") or {}).get("zone_id")
        participant = await self._reload_participant(db, engagement_participant_id)
        participant.healthians_zone_id = str(zone_id) if zone_id else None
        await db.flush()

        return {
            "status": "serviceable",
            "message": resp.get("message", "Serviceable"),
            "zone_id": zone_id,
            "engagement_id": engagement_id,
            "user_id": user_id,
        }

    async def get_home_collection_available_slots(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        blood_collection_date: date,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")
        ensure_engagement_running(engagement)
        self._ensure_home_collection_engagement(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db, user_id=user_id, engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(status_code=404, error_code="PARTICIPANT_NOT_FOUND", message="Participant is not enrolled in this engagement")
        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )

        if participant.latitude is None or participant.longitude is None or not (participant.pincode or "").strip():
            raise AppError(status_code=422, error_code="MISSING_LOCATION", message="Service availability has not been checked yet")

        pkg = await self._load_home_collection_package_for_engagement(db, engagement, user_id=user_id)

        if is_orange_health(pkg):
            return await home_collection_orange.fetch_slots(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                participant=participant,
                blood_collection_date=blood_collection_date,
                pkg=pkg,
            )

        if is_redcliffe(pkg):
            user_result = await db.execute(select(User).where(User.user_id == user_id))
            user = user_result.scalar_one_or_none()
            customer_gender = (user.gender or "").strip().lower() if user and user.gender else None
            return await home_collection_redcliffe.fetch_slots(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                participant=participant,
                blood_collection_date=blood_collection_date,
                customer_gender=customer_gender,
            )

        user_result = await db.execute(select(User).where(User.user_id == user_id))
        user = user_result.scalar_one_or_none()
        has_female = 1 if user and (user.gender or "").strip().lower().startswith("f") else 0

        amount = float(pkg.original_price) if pkg.original_price else 0
        from modules.diagnostics.healthians.deal_ids import resolve_healthians_deal_ids

        deal_ids = await resolve_healthians_deal_ids(db, pkg)

        payload: dict[str, Any] = {
            "slot_date": blood_collection_date.isoformat(),
            "zone_id": str(participant.healthians_zone_id or ""),
            "lat": str(participant.latitude or ""),
            "long": str(participant.longitude or ""),
            "zipcode": participant.pincode or "",
            "get_ppmc_slots": 0,
            "has_female_patient": has_female,
            "amount": amount,
            "package": [{"deal_id": deal_ids}],
        }

        await release_request_transaction(db)

        access_token = await healthians_client.get_access_token()
        api_url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/getSlotsByLocation"

        try:
            resp = await healthians_client.get_slots_by_location(access_token, payload)
        except Exception as exc:
            logger.exception("Healthians getSlotsByLocation failed for user %s", user_id)
            await log_healthians_call(
                db, engagement_id=engagement_id, user_id=user_id, provider="healthians",
                api_url=api_url, request_payload=payload,
                status="failed", error_message=str(exc),
            )
            raise AppError(status_code=502, error_code="HEALTHIANS_SLOTS_FAILED", message=str(exc)) from exc

        await log_healthians_call(
            db, engagement_id=engagement_id, user_id=user_id, provider="healthians",
            api_url=api_url, request_payload=payload,
            response_payload=resp, status="success" if resp.get("status") else "failed",
        )

        if not resp.get("status"):
            raise AppError(
                status_code=422,
                error_code="SLOTS_FETCH_FAILED",
                message=resp.get("message", "Failed to fetch slots"),
            )

        raw_slots = resp.get("data", []) or []
        slim_slots = [
            {
                "end_time": s.get("end_time"),
                "slot_date": s.get("slot_date"),
                "slot_time": s.get("slot_time"),
                "stm_id": s.get("stm_id"),
            }
            for s in raw_slots
            if isinstance(s, dict)
        ]
        partner_message = (resp.get("message") or "").strip() or None

        return {
            "status": "success",
            "slots": slim_slots,
            "diagnostic_provider": (pkg.diagnostic_provider or "healthians").strip().lower(),
            "partner_message": partner_message if not slim_slots else None,
            "engagement_id": engagement_id,
            "user_id": user_id,
        }

    async def lock_home_collection_slot(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        blood_collection_date: date,
        blood_collection_time_slot_id: str,
        blood_collection_time_slot: str,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")
        ensure_engagement_running(engagement)
        self._ensure_home_collection_engagement(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db, user_id=user_id, engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(status_code=404, error_code="PARTICIPANT_NOT_FOUND", message="Participant is not enrolled in this engagement")
        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )

        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)

        pkg = await self._load_home_collection_package_for_engagement(db, engagement, user_id=user_id)

        if is_orange_health(pkg):
            return await home_collection_orange.lock_slot(
                db,
                participant=participant,
                blood_collection_date=blood_collection_date,
                blood_collection_time_slot_id=blood_collection_time_slot_id,
                blood_collection_time_slot=blood_collection_time_slot,
                engagement_id=engagement_id,
                user_id=user_id,
            )

        if is_redcliffe(pkg):
            return await home_collection_redcliffe.lock_slot(
                db,
                participant=participant,
                blood_collection_date=blood_collection_date,
                blood_collection_time_slot_id=blood_collection_time_slot_id,
                blood_collection_time_slot=blood_collection_time_slot,
                engagement_id=engagement_id,
                user_id=user_id,
            )

        vendor_billing_user_id = str(participant.booked_by_user_id)
        engagement_participant_id = participant.engagement_participant_id

        await release_request_transaction(db)

        access_token = await healthians_client.get_access_token()
        api_url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/freezeSlot_v1"
        req_payload = {"slot_id": blood_collection_time_slot_id, "vendor_billing_user_id": vendor_billing_user_id}

        try:
            resp = await healthians_client.freeze_slot_v1(
                access_token,
                slot_id=blood_collection_time_slot_id,
                vendor_billing_user_id=vendor_billing_user_id,
            )
        except Exception as exc:
            logger.exception("Healthians freezeSlot_v1 failed for user %s", user_id)
            await log_healthians_call(
                db, engagement_id=engagement_id, user_id=user_id, provider="healthians",
                api_url=api_url, request_payload=req_payload,
                status="failed", error_message=str(exc),
            )
            raise AppError(status_code=502, error_code="HEALTHIANS_LOCK_FAILED", message=str(exc)) from exc

        await log_healthians_call(
            db, engagement_id=engagement_id, user_id=user_id, provider="healthians",
            api_url=api_url, request_payload=req_payload,
            response_payload=resp,
            status="success" if resp.get("status") and resp.get("resCode") == "RES0001" else "failed",
        )

        if not resp.get("status") or resp.get("resCode") != "RES0001":
            raise AppError(
                status_code=422,
                error_code="SLOT_LOCK_FAILED",
                message=resp.get("message", "Slot not available"),
            )

        try:
            slot_start_time = self._parse_slot_time(blood_collection_time_slot)
        except ValueError as exc:
            raise AppError(status_code=422, error_code="INVALID_SLOT_TIME", message=str(exc)) from exc

        participant = await self._reload_participant(db, engagement_participant_id)
        from modules.engagements.blood_bookings_access import apply_slot_lock

        from modules.bookings.service import _frozen_slot_id_from_healthians_freeze_response

        frozen_slot_id = _frozen_slot_id_from_healthians_freeze_response(resp, blood_collection_time_slot_id)

        await apply_slot_lock(
            db,
            participant,
            engagement_date=blood_collection_date,
            slot_start_time=slot_start_time,
            blood_collection_time_slot_id=frozen_slot_id,
        )

        return {
            "status": "success",
            "message": resp.get("message", "Slot locked"),
            "slot_id": frozen_slot_id,
            "freeze_time": (resp.get("data") or {}).get("freeze_time"),
            "engagement_id": engagement_id,
            "user_id": user_id,
        }

    async def book_home_collection(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        partner_notes: str | None = None,
    ) -> dict:
        """Book a home collection from the console, then mark fulfillment succeeded.

        Crons (pretest reminders, blood / Bio AI loads, report URL sync) only see participants whose
        fulfillment is succeeded (or legacy NULL). A manual console booking after a failed
        auto-booking must clear that ``failed`` state, for every provider.
        """

        result = await self._book_home_collection_with_provider(
            db,
            employee=employee,
            partner=partner,
            engagement_id=engagement_id,
            user_id=user_id,
            partner_notes=partner_notes,
        )
        booking_id = str(result.get("booking_id") or "").strip()
        if booking_id:
            from modules.bookings.booking_fulfillment import mark_fulfillment_succeeded_if_booked

            participant = await self._repository.get_participant_for_user_engagement(
                db, user_id=user_id, engagement_id=engagement_id,
            )
            if participant is not None:
                await mark_fulfillment_succeeded_if_booked(
                    db, participant=participant, booking_id=booking_id
                )
        return result

    async def _book_home_collection_with_provider(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        partner_notes: str | None = None,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")
        ensure_engagement_running(engagement)
        self._ensure_home_collection_engagement(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db, user_id=user_id, engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(status_code=404, error_code="PARTICIPANT_NOT_FOUND", message="Participant is not enrolled in this engagement")
        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )

        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)

        from modules.bookings.booking_fulfillment import fulfillment_recently_in_flight
        from modules.engagements.blood_bookings_access import (
            current_booking_id,
            get_current_row,
            has_active_booking,
            read_schedule_from_row,
        )

        if fulfillment_recently_in_flight(participant):
            # The post-payment job is placing this booking with the lab right now; booking again
            # here would create a duplicate provider booking.
            raise AppError(
                status_code=409,
                error_code="BOOKING_IN_PROGRESS",
                message="Automatic booking for this participant is still in progress. Refresh in a minute.",
            )
        if await has_active_booking(db, participant):
            raise AppError(status_code=409, error_code="BOOKING_ALREADY_EXISTS", message="A booking already exists for this participant")
        coll = await get_current_row(db, participant)
        sched = read_schedule_from_row(coll)
        if not sched["blood_collection_time_slot_id"]:
            raise AppError(status_code=422, error_code="SLOT_NOT_LOCKED", message="Blood collection slot is not locked")

        pkg = await self._load_home_collection_package_for_engagement(db, engagement, user_id=user_id)

        user = await self._users_repository.get_user_by_id(db, user_id=user_id)
        if user is None:
            raise AppError(status_code=404, error_code="USER_NOT_FOUND", message="User does not exist")

        if is_orange_health(pkg):
            await self._ensure_assessment_instances_for_participant(
                db,
                engagement=engagement,
                user_id=user_id,
                ip_address="",
                user_agent="engagement-console",
                endpoint=f"/engagements/{engagement_id}/console/participants/{user_id}/book-home-collection/book",
            )
            return await home_collection_orange.create_booking(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                participant=participant,
                user=user,
                pkg=pkg,
                partner_notes=partner_notes or "",
            )

        if is_redcliffe(pkg):
            await self._ensure_assessment_instances_for_participant(
                db,
                engagement=engagement,
                user_id=user_id,
                ip_address="",
                user_agent="engagement-console",
                endpoint=f"/engagements/{engagement_id}/console/participants/{user_id}/book-home-collection/book",
            )
            return await home_collection_redcliffe.create_booking(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                participant=participant,
                user=user,
                pkg=pkg,
                partner_notes=partner_notes or "",
                is_credit=True,
            )

        if not settings.HEALTHIANS_CHECKSUM_KEY:
            raise AppError(status_code=500, error_code="CONFIG_ERROR", message="Healthians checksum key is not configured")

        first_name = (user.first_name or "").strip()
        last_name = outbound_last_name(user.last_name)
        phone_raw = (user.phone or "").strip()
        gender = _to_healthians_gender(user.gender)
        dob = _format_healthians_dob(user)
        if not first_name or not phone_raw or gender is None or (user.age is None and dob is None):
            raise AppError(
                status_code=422,
                error_code="INCOMPLETE_PARTICIPANT_PROFILE",
                message="Participant profile is missing required fields (first name, phone, gender, age or date of birth)",
            )

        phone = to_healthians_mobile(phone_raw)
        if len(phone) != 10:
            raise AppError(
                status_code=422,
                error_code="INVALID_PHONE",
                message="Participant phone must be a valid 10-digit mobile number",
            )

        customer_name = f"{first_name} {last_name}".strip().upper()
        relation = (user.relationship or "self").strip() or "self"
        vendor_billing_user_id = str(participant.booked_by_user_id)
        from modules.diagnostics.healthians.deal_ids import resolve_healthians_deal_ids

        deal_ids = await resolve_healthians_deal_ids(db, pkg)
        engagement_participant_id = participant.engagement_participant_id

        booking_payload: dict[str, Any] = {
            "customer": [{
                "customer_id": str(user_id),
                "customer_name": customer_name,
                "relation": relation,
                "age": user.age,
                "dob": dob or "",
                "gender": gender,
                "contact_number": phone,
                "email": (user.email or "").strip(),
            }],
            "package": [{"deal_id": deal_ids}],
            "customer_calling_number": phone,
            "billing_cust_name": customer_name,
            "gender": gender,
            "mobile": phone,
            "email": (user.email or "").strip(),
            "sub_locality": (participant.sub_locality or "").strip(),
            "latitude": str(participant.latitude or ""),
            "longitude": str(participant.longitude or ""),
            "address": (participant.address or "").strip(),
            "zipcode": (participant.pincode or "").strip(),
            "landmark": (participant.landmark or "").strip(),
            "hard_copy": 0,
            "vendor_billing_user_id": vendor_billing_user_id,
            "payment_option": "prepaid",
            "discounted_price": 0,
            "zone_id": int(participant.healthians_zone_id) if participant.healthians_zone_id else 0,
            "is_ppmc_booking": 0,
        }

        # Heal missing journey assessments (e.g. code-onboard enrolled but booking failed).
        await self._ensure_assessment_instances_for_participant(
            db,
            engagement=engagement,
            user_id=user_id,
            ip_address="",
            user_agent="engagement-console",
            endpoint=f"/engagements/{engagement_id}/console/participants/{user_id}/book-home-collection/book",
        )

        from modules.bookings.service import ensure_healthians_slot_ready_for_booking

        access_token, slot_id = await ensure_healthians_slot_ready_for_booking(
            db,
            engagement=engagement,
            participant=participant,
            user=user,
            pkg=pkg,
            access_token=None,
        )
        booking_payload["slot"] = {"slot_id": slot_id}

        await release_request_transaction(db)

        booking_url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/createBooking_v3"
        booking_log_id = await persist_healthians_sync_log_isolated(
            engagement_id=engagement_id,
            user_id=user_id,
            provider="healthians",
            api_url=booking_url,
            request_payload=booking_payload,
            status="pending",
        )

        try:
            booking_response = await healthians_client.create_booking_v3(
                access_token, booking_payload, checksum_key=settings.HEALTHIANS_CHECKSUM_KEY,
            )
            if not booking_response.get("status"):
                await finalize_healthians_sync_log_isolated(
                    sync_log_id=booking_log_id,
                    status="failed", response_payload=booking_response,
                    error_message=booking_response.get("message"),
                )
                from modules.notifications.emergency import emit_auto_booking_failed

                fail_msg = booking_response.get("message") or "Healthians booking failed"
                await emit_auto_booking_failed(
                    db,
                    engagement_id=engagement_id,
                    user_id=user_id,
                    provider=(getattr(pkg, "diagnostic_provider", None) or "healthians"),
                    package_name=(getattr(pkg, "package_name", None) or ""),
                    exc_or_message=fail_msg,
                    provider_response_summary=str(fail_msg),
                )
                raise AppError(
                    status_code=422,
                    error_code="HEALTHIANS_BOOKING_FAILED",
                    message=booking_response.get("message") or "Healthians booking failed",
                )

            healthians_booking_id = booking_response.get("booking_id")
            if not healthians_booking_id:
                await finalize_healthians_sync_log_isolated(
                    sync_log_id=booking_log_id,
                    status="failed", response_payload=booking_response,
                    error_message="Missing booking_id in Healthians response",
                )
                raise AppError(
                    status_code=502,
                    error_code="HEALTHIANS_BOOKING_FAILED",
                    message="Healthians response did not include booking_id",
                )

            await finalize_healthians_sync_log_isolated(
                sync_log_id=booking_log_id,
                status="success", response_payload=booking_response,
            )
        except AppError:
            raise
        except Exception as exc:
            await finalize_healthians_sync_log_isolated(
                sync_log_id=booking_log_id,
                status="failed", error_message=str(exc),
            )
            raise AppError(status_code=502, error_code="HEALTHIANS_BOOKING_FAILED", message=str(exc)) from exc

        participant = await self._reload_participant(db, engagement_participant_id)
        await self._repository.update_participant_healthians_booking(
            db,
            engagement_participant_id=engagement_participant_id,
            barcode=str(healthians_booking_id),
            booking_id=str(healthians_booking_id),
        )

        return {
            "status": booking_response.get("status"),
            "message": booking_response.get("message"),
            "lead_id": booking_response.get("lead_id"),
            "booking_id": str(healthians_booking_id),
            "resCode": booking_response.get("resCode"),
            "tatDetail": booking_response.get("tatDetail"),
            "engagement_participant_id": engagement_participant_id,
            "user_id": user_id,
            "engagement_id": engagement_id,
        }

    async def reschedule_home_collection(
        self,
        db: AsyncSession,
        *,
        employee: EmployeeContext,
        partner=None,
        engagement_id: int,
        user_id: int,
        blood_collection_date: date,
        blood_collection_time_slot_id: str,
        blood_collection_time_slot: str,
        reschedule_reason: str,
        reschedule_explanation: str | None = None,
    ) -> dict:
        await ensure_console_access(db, engagement_id, repository=self._repository, employee=employee, partner=partner)

        engagement = await self._repository.get_engagement_by_id(db, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")
        ensure_engagement_running(engagement)
        self._ensure_home_collection_engagement(engagement)

        participant = await self._repository.get_participant_for_user_engagement(
            db, user_id=user_id, engagement_id=engagement_id,
        )
        if participant is None:
            raise AppError(status_code=404, error_code="PARTICIPANT_NOT_FOUND", message="Participant is not enrolled in this engagement")
        await self._ensure_participant_department_scope(
            db, employee=employee, partner=partner, engagement=engagement, participant=participant
        )

        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)

        result = await booking_service.reschedule_home_collection_participant_booking(
            db,
            participant=participant,
            engagement=engagement,
            blood_collection_date=blood_collection_date,
            blood_collection_time_slot_id=blood_collection_time_slot_id,
            blood_collection_time_slot=blood_collection_time_slot,
            reschedule_reason=reschedule_reason,
            reschedule_explanation=reschedule_explanation,
        )

        return {
            "status": result.get("status"),
            "message": result.get("message"),
            "booking_id": result.get("booking_id"),
            "resCode": result.get("resCode"),
            "blood_collection_date": result.get("blood_collection_date"),
            "blood_collection_time_slot_id": result.get("blood_collection_time_slot_id"),
            "slot_start_time": result.get("slot_start_time"),
            "engagement_id": engagement_id,
            "user_id": user_id,
        }
