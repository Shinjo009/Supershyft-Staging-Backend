"""Experts business logic."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from common.masking import mask_email, mask_phone
from common.schedule_cutoff import (
    MSG_CONSULTATION_CANCEL,
    MSG_CONSULTATION_RESCHEDULE,
    ensure_schedule_change_allowed,
)
from core.exceptions import AppError
from modules.audit.service import AuditService
from modules.employee.access_control import ensure_expert_portal_access, ensure_not_expert_employee, has_route_admin_scope
from modules.employee.models import EmployeeRole
from modules.employee.service import EmployeeContext
from modules.partners.models import Partner, PartnerRole
from modules.partners.role_utils import partner_role_value
from modules.partners.repository import PartnersRepository
from modules.engagements.enums import ConsultationMode
from modules.engagements.consultation_booking_validation import (
    effective_consultation_mode,
    validate_consultation_cabin_slot_for_booking,
)
from modules.engagements.models import Engagement, EngagementParticipant, OnboardingAssistantAssignment
from modules.engagements.slot_availability import slot_detail_is_configured
from modules.engagements.slot_info_repository import EngagementSlotInfoRepository
from modules.experts.consultation_bookings_repository import ConsultationBookingsRepository
from modules.experts.camp_consultation_request_otp_repository import CampConsultationRequestOtpRepository
from modules.experts.consultations import (
    booking_to_api_preference,
    consultation_dashboard_status,
    is_upcoming_slot,
    normalize_consent,
    normalize_hhmm,
    normalize_preference,
)
from modules.experts.models import (
    CAMP_CONSULTATION_OTP_INTENT_CONSENT,
    CAMP_CONSULTATION_OTP_INTENT_REQUEST,
    CampConsultationRequestOtpContext,
    ConsultationBooking,
    Expert,
    ExpertAvailabilityModel,
    ExpertAvailabilityOverrideModel,
    ExpertExpertiseTag,
    ExpertReview,
    ExpertTypeModel,
)
from modules.experts.repository import (
    ExpertAvailabilityRepository,
    ExpertAvailabilityOverrideRepository,
    ExpertsRepository,
    ExpertTypesRepository,
)
from modules.experts.schemas import (
    AvailabilityBlockCreate,
    AvailabilityBulkSave,
    CampConsultationDirectRequestBody,
    CampConsultationRequestSendOtpRequest,
    CampConsultationRequestVerifyOtpRequest,
    ConsultationBookRequest,
    ConsultationCancelRequest,
    ConsultationConfirmRequest,
    ConsultationDoneRequest,
    ConsultationManageUpdateRequest,
    ConsultationRescheduleRequest,
    ExpertCreateRequest,
    ExpertReviewCreateRequest,
    ExpertTagCreateRequest,
    ExpertTypeCreateRequest,
    ExpertTypeUpdateRequest,
    ExpertUpdateRequest,
    OverrideCreate,
)
from modules.experts.expert_card_enrichment import card_fields_for_expert
from modules.experts.slot_engine import (
    aggregate_slots,
    compute_expert_day_slots,
    expert_effective_on,
    is_slot_available_for_expert,
    next_n_days,
    parse_slot_time,
)
from modules.users.models import User
from modules.users.repository import UsersRepository
from sqlalchemy import func, select


_ALLOWED_STATUS = {"active", "inactive"}
_ALLOWED_MODES = {"offline", "online"}
_ALLOWED_CONSULTATION_MODE_FILTERS = {"online", "offline", "all"}


class ExpertTypesService:
    def __init__(self, repository: ExpertTypesRepository):
        self._repository = repository

    async def list_expert_types(self, db) -> list[ExpertTypeModel]:
        return await self._repository.list_all(db)

    async def create_expert_type(self, db, *, payload: ExpertTypeCreateRequest) -> ExpertTypeModel:
        existing = await self._repository.get_by_key(db, payload.type_key)
        if existing is not None:
            raise AppError(status_code=409, error_code="CONFLICT", message="Expert type with this key already exists")
        expert_type = ExpertTypeModel(type_key=payload.type_key, type=payload.type.strip())
        return await self._repository.create(db, expert_type)

    async def update_expert_type(self, db, *, expert_type_id: int, payload: ExpertTypeUpdateRequest) -> ExpertTypeModel:
        expert_type = await self._repository.get_by_id(db, expert_type_id)
        if expert_type is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert type not found")
        if payload.type_key is not None and payload.type_key != expert_type.type_key:
            existing = await self._repository.get_by_key(db, payload.type_key)
            if existing is not None:
                raise AppError(status_code=409, error_code="CONFLICT", message="Expert type with this key already exists")
            expert_type.type_key = payload.type_key
        if payload.type is not None:
            expert_type.type = payload.type.strip()
        return await self._repository.update(db, expert_type)

    async def delete_expert_type(self, db, *, expert_type_id: int) -> None:
        expert_type = await self._repository.get_by_id(db, expert_type_id)
        if expert_type is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert type not found")
        await self._repository.delete(db, expert_type)

    async def validate_type_key(self, db, type_key: str) -> None:
        existing = await self._repository.get_by_key(db, type_key)
        if existing is None:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message=f"Unknown expert type: {type_key}")


class ExpertsService:
    def __init__(
        self,
        repository: ExpertsRepository,
        audit_service: AuditService | None = None,
        expert_types_service: ExpertTypesService | None = None,
            ):
        self._repository = repository
        self._audit_service = audit_service
        self._users_repository = UsersRepository()
        self._expert_types_service = expert_types_service
        self._partners_repository = PartnersRepository()
        self._availability_repository = ExpertAvailabilityRepository()

    def _require_audit(self) -> AuditService:
        if self._audit_service is None:
            raise RuntimeError("Audit service is required")
        return self._audit_service

    def _normalize_status(self, value: str | None) -> str:
        return (value or "").strip().lower()

    def _validate_modes(self, modes: list[str] | None) -> None:
        if modes is None:
            return
        for m in modes:
            if m not in _ALLOWED_MODES:
                raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")

    def _resolve_list_consultation_mode_filter(self, consultation_mode_query: str | None) -> str | None:
        raw = (consultation_mode_query or "").strip().lower()
        if not raw:
            return "online"
        if raw not in _ALLOWED_CONSULTATION_MODE_FILTERS:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
        if raw == "all":
            return None
        return raw

    async def _ensure_expert_partner(self, db, partner_id: int) -> Partner:
        partner = await self._partners_repository.get_by_id(db, partner_id)
        if partner is None:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
        if (partner.status or "").lower() != "active":
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
        role = partner_role_value(partner.role)
        if role != PartnerRole.expert.value:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
        return partner

    async def _partner_eligible_for_expert_catalog(
        self,
        db,
        expert: Expert,
        *,
        require_active_partner: bool,
    ) -> bool:
        if expert.partner_id is None:
            return False
        partner = await self._partners_repository.get_by_id(db, expert.partner_id)
        if partner is None:
            return False
        role = partner_role_value(partner.role)
        if role != PartnerRole.expert.value:
            return False
        if require_active_partner and (partner.status or "").lower() != "active":
            return False
        return True

    async def _expert_visible_to_public(
        self,
        db,
        expert: Expert,
        employee: EmployeeContext | None,
    ) -> bool:
        if employee is not None:
            return True
        if (expert.status or "").lower() != "active":
            return False
        return await self._partner_eligible_for_expert_catalog(
            db, expert, require_active_partner=True
        )

    async def list_experts(
        self,
        db,
        *,
        employee: EmployeeContext | None,
        page: int,
        limit: int,
        expert_type: str | None,
        status_query: str | None,
        search: str | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
        consultation_mode_query: str | None = None,
    ) -> tuple[list[Expert], int]:
        expert_type_filter = None
        if expert_type is not None:
            expert_type_filter = (expert_type or "").strip().lower()

        status_filter: str | None = "active"
        if employee is not None and status_query is not None:
            normalized = self._normalize_status(status_query)
            if normalized not in _ALLOWED_STATUS:
                raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
            status_filter = normalized
        elif employee is not None and status_query is None:
            status_filter = None

        consultation_mode_filter = self._resolve_list_consultation_mode_filter(consultation_mode_query)

        require_active_partner = employee is None
        experts = await self._repository.list_experts(
            db,
            page=page,
            limit=limit,
            expert_type=expert_type_filter,
            status=status_filter,
            search=search,
            sort_by=sort_by,
            sort_dir=sort_dir,
            require_active_partner=require_active_partner,
            consultation_mode=consultation_mode_filter,
        )
        total = await self._repository.count_experts(
            db,
            expert_type=expert_type_filter,
            status=status_filter,
            search=search,
            require_active_partner=require_active_partner,
            consultation_mode=consultation_mode_filter,
        )
        return experts, total

    async def card_enrichment_for_experts(
        self,
        db,
        experts: list[Expert],
    ) -> dict[int, dict[str, Any]]:
        if not experts:
            return {}

        partner_ids = [e.partner_id for e in experts if e.partner_id is not None]
        partner_names: dict[int, str] = {}
        if partner_ids:
            result = await db.execute(select(Partner).where(Partner.partner_id.in_(partner_ids)))
            for partner in result.scalars().all():
                partner_names[partner.partner_id] = partner.name

        expert_ids = [e.expert_id for e in experts]
        blocks = await self._availability_repository.list_by_expert_ids(db, expert_ids)
        blocks_by_expert: dict[int, list[ExpertAvailabilityModel]] = defaultdict(list)
        for block in blocks:
            blocks_by_expert[block.expert_id].append(block)

        enrichment: dict[int, dict[str, Any]] = {}
        for expert in experts:
            partner_name = partner_names.get(expert.partner_id) if expert.partner_id else None
            enrichment[expert.expert_id] = card_fields_for_expert(
                expert,
                partner_name=partner_name,
                availability_blocks=blocks_by_expert.get(expert.expert_id, []),
            )
        return enrichment

    async def get_expert_detail(
        self,
        db,
        *,
        employee: EmployeeContext | None,
        expert_id: int,
    ) -> tuple[Expert, list[ExpertExpertiseTag]]:
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        if not await self._expert_visible_to_public(db, expert, employee):
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        tags = await self._repository.list_tags(db, expert_id)
        return expert, tags

    async def get_embedded_reviews(
        self,
        db,
        *,
        employee: EmployeeContext | None,
        expert_id: int,
        reviews_limit: int,
    ) -> tuple[list[ExpertReview], int]:
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        if not await self._expert_visible_to_public(db, expert, employee):
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")

        total = await self._repository.count_reviews(db, expert_id)
        if reviews_limit <= 0:
            return [], total
        reviews = await self._repository.list_reviews(
            db, expert_id=expert_id, page=1, limit=reviews_limit
        )
        return reviews, total

    async def create_expert_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
        payload: ExpertCreateRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> Expert:
        ensure_not_expert_employee(employee)
        await self._ensure_expert_partner(db, payload.partner_id)
        self._validate_modes(list(payload.consultation_modes) if payload.consultation_modes else None)
        if self._expert_types_service:
            await self._expert_types_service.validate_type_key(db, payload.expert_type)

        expert = Expert(
            partner_id=payload.partner_id,
            expert_type=payload.expert_type,
            specialization=payload.specialization.strip(),
            profile_photo=payload.profile_photo,
            experience_years=payload.experience_years,
            qualifications=payload.qualifications,
            about_text=payload.about_text,
            consultation_modes=payload.consultation_modes,
            languages=payload.languages,
            session_duration_mins=payload.session_duration_mins,
            appointment_fee_paise=payload.appointment_fee_paise,
            original_fee_paise=payload.original_fee_paise,
            patient_count=payload.patient_count or 0,
            effective_from=payload.effective_from,
            effective_until=payload.effective_until,
            status="active",
        )
        expert = await self._repository.create(db, expert)
        audit = self._require_audit()
        await audit.log_event(
            db,
            action="EMPLOYEE_CREATE_EXPERT",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
        )
        return expert

    async def update_expert_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
        expert_id: int,
        payload: ExpertUpdateRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> Expert:
        ensure_not_expert_employee(employee)
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")

        await self._ensure_expert_partner(db, payload.partner_id)
        self._validate_modes(list(payload.consultation_modes) if payload.consultation_modes else None)
        if self._expert_types_service:
            await self._expert_types_service.validate_type_key(db, payload.expert_type)

        expert.partner_id = payload.partner_id
        expert.expert_type = payload.expert_type
        expert.specialization = payload.specialization.strip()
        expert.profile_photo = payload.profile_photo
        expert.experience_years = payload.experience_years
        expert.qualifications = payload.qualifications
        expert.about_text = payload.about_text
        expert.consultation_modes = payload.consultation_modes
        expert.languages = payload.languages
        expert.session_duration_mins = payload.session_duration_mins
        expert.appointment_fee_paise = payload.appointment_fee_paise
        expert.original_fee_paise = payload.original_fee_paise
        expert.effective_from = payload.effective_from
        expert.effective_until = payload.effective_until
        if payload.patient_count is not None:
            expert.patient_count = payload.patient_count

        expert = await self._repository.update(db, expert)
        audit = self._require_audit()
        await audit.log_event(
            db,
            action="EMPLOYEE_UPDATE_EXPERT",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
        )
        return expert

    async def patch_expert_status_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
        expert_id: int,
        status: str,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> Expert:
        ensure_not_expert_employee(employee)
        normalized = self._normalize_status(status)
        if normalized not in _ALLOWED_STATUS:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")

        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")

        expert.status = normalized
        expert = await self._repository.update(db, expert)
        audit = self._require_audit()
        await audit.log_event(
            db,
            action="EMPLOYEE_UPDATE_EXPERT_STATUS",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
        )
        return expert

    async def delete_expert_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
        expert_id: int,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> None:
        ensure_not_expert_employee(employee)
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        await self._repository.delete(db, expert)
        audit = self._require_audit()
        await audit.log_event(
            db,
            action="EMPLOYEE_DELETE_EXPERT",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
        )

    async def add_tag_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
        expert_id: int,
        payload: ExpertTagCreateRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> ExpertExpertiseTag:
        ensure_not_expert_employee(employee)
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")

        tag = ExpertExpertiseTag(
            expert_id=expert_id,
            tag_name=payload.tag_name.strip(),
            display_order=payload.display_order,
        )
        tag = await self._repository.add_tag(db, tag)
        audit = self._require_audit()
        await audit.log_event(
            db,
            action="EMPLOYEE_ADD_EXPERT_TAG",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
        )
        return tag

    async def delete_tag_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
        expert_id: int,
        tag_id: int,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> None:
        ensure_not_expert_employee(employee)
        tag = await self._repository.get_tag(db, tag_id, expert_id)
        if tag is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Tag does not exist")

        await self._repository.delete_tag(db, tag)
        audit = self._require_audit()
        await audit.log_event(
            db,
            action="EMPLOYEE_DELETE_EXPERT_TAG",
            endpoint=endpoint,
            ip_address=ip_address,
            user_agent=user_agent,
            user_id=None,
        )

    async def get_portal_me(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
    ) -> tuple[Expert, list[ExpertExpertiseTag]]:
        ensure_expert_portal_access(employee, partner=partner)
        if partner is not None:
            expert = await self._repository.get_by_partner_id(db, partner.partner_id)
            if expert is None:
                raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
            tags = await self._repository.list_tags(db, expert.expert_id)
            return expert, tags
        # Admin employee path: no linked expert profile required for listing; own lookup N/A
        raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")

    async def get_portal_me_for_partner(
        self,
        db,
        *,
        partner: Partner,
    ) -> tuple[Expert, list[ExpertExpertiseTag]]:
        return await self.get_portal_me(db, partner=partner)

    async def get_portal_me_for_employee(
        self,
        db,
        *,
        employee: EmployeeContext,
    ) -> tuple[Expert, list[ExpertExpertiseTag]]:
        return await self.get_portal_me(db, employee=employee)

    async def _resolve_portal_actor_expert(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        expert_id: int | None = None,
    ) -> Expert | None:
        """Resolve the acting expert for portal ops (partner own profile, or admin expert_id)."""
        ensure_expert_portal_access(employee, partner=partner)
        if partner is not None:
            return await self._repository.get_by_partner_id(db, partner.partner_id)
        if employee is not None and has_route_admin_scope(employee) and expert_id is not None:
            return await self._repository.get_by_id(db, expert_id)
        return None

    async def list_reviews(
        self,
        db,
        *,
        employee: EmployeeContext | None,
        expert_id: int,
        page: int,
        limit: int,
    ) -> tuple[list[ExpertReview], int]:
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        if not await self._expert_visible_to_public(db, expert, employee):
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")

        reviews = await self._repository.list_reviews(db, expert_id=expert_id, page=page, limit=limit)
        total = await self._repository.count_reviews(db, expert_id)
        return reviews, total

    async def create_review_for_user(
        self,
        db,
        *,
        user_id: int,
        expert_id: int,
        payload: ExpertReviewCreateRequest,
    ) -> ExpertReview:
        expert = await self._repository.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        if (expert.status or "").lower() != "active":
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")

        existing = await self._repository.get_review_by_expert_and_user(db, expert_id=expert_id, user_id=user_id)
        if existing is not None:
            raise AppError(status_code=409, error_code="CONFLICT", message="You have already reviewed this expert")

        review = ExpertReview(
            expert_id=expert_id,
            user_id=user_id,
            rating=payload.rating,
            review_text=payload.review_text,
        )
        review = await self._repository.create_review(db, review)
        await self._repository.refresh_expert_rating_from_reviews(db, expert_id)
        return review


class ExpertAvailabilityService:
    def __init__(
        self,
        experts_repository: ExpertsRepository,
        availability_repository: ExpertAvailabilityRepository,
        override_repository: ExpertAvailabilityOverrideRepository,
        consultation_bookings_repository: ConsultationBookingsRepository | None = None,
    ):
        self._experts = experts_repository
        self._availability = availability_repository
        self._overrides = override_repository
        self._consultation_bookings = consultation_bookings_repository or ConsultationBookingsRepository()
        self._partners_repository = PartnersRepository()

    async def _resolve_portal_actor_expert(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        expert_id: int | None = None,
    ) -> Expert | None:
        """Resolve the acting expert for portal ops (partner own profile, or admin expert_id)."""
        ensure_expert_portal_access(employee, partner=partner)
        if partner is not None:
            return await self._experts.get_by_partner_id(db, partner.partner_id)
        if employee is not None and has_route_admin_scope(employee) and expert_id is not None:
            return await self._experts.get_by_id(db, expert_id)
        return None

    async def _get_expert_or_404(self, db, expert_id: int) -> Expert:
        expert = await self._experts.get_by_id(db, expert_id)
        if expert is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Expert does not exist")
        return expert

    # ─── Weekly blocks ─────────────────────────────────────────────────────

    async def list_blocks(self, db, *, expert_id: int) -> list[ExpertAvailabilityModel]:
        await self._get_expert_or_404(db, expert_id)
        return await self._availability.list_by_expert(db, expert_id)

    async def create_block(
        self, db, *, expert_id: int, payload: AvailabilityBlockCreate
    ) -> ExpertAvailabilityModel:
        await self._get_expert_or_404(db, expert_id)
        block = ExpertAvailabilityModel(
            expert_id=expert_id,
            day_of_week=payload.day_of_week,
            start_time=payload.start_time,
            end_time=payload.end_time,
            slot_duration=payload.slot_duration,
            buffer_time=payload.buffer_time,
        )
        return await self._availability.create(db, block)

    async def update_block(
        self, db, *, expert_id: int, block_id: int, payload: AvailabilityBlockCreate
    ) -> ExpertAvailabilityModel:
        block = await self._availability.get_by_id(db, block_id)
        if block is None or block.expert_id != expert_id:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Availability block not found")
        block.day_of_week = payload.day_of_week
        block.start_time = payload.start_time
        block.end_time = payload.end_time
        block.slot_duration = payload.slot_duration
        block.buffer_time = payload.buffer_time
        return await self._availability.update(db, block)

    async def delete_block(self, db, *, expert_id: int, block_id: int) -> None:
        block = await self._availability.get_by_id(db, block_id)
        if block is None or block.expert_id != expert_id:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Availability block not found")
        await self._availability.delete(db, block)

    async def bulk_save_blocks(
        self, db, *, expert_id: int, payload: AvailabilityBulkSave
    ) -> list[ExpertAvailabilityModel]:
        await self._get_expert_or_404(db, expert_id)
        models = [
            ExpertAvailabilityModel(
                expert_id=expert_id,
                day_of_week=b.day_of_week,
                start_time=b.start_time,
                end_time=b.end_time,
                slot_duration=b.slot_duration,
                buffer_time=b.buffer_time,
            )
            for b in payload.blocks
        ]
        return await self._availability.bulk_replace(db, expert_id, models)

    # ─── Overrides ─────────────────────────────────────────────────────────

    async def list_overrides(self, db, *, expert_id: int) -> list[ExpertAvailabilityOverrideModel]:
        await self._get_expert_or_404(db, expert_id)
        return await self._overrides.list_by_expert(db, expert_id)

    async def create_override(
        self, db, *, expert_id: int, payload: OverrideCreate
    ) -> ExpertAvailabilityOverrideModel:
        await self._get_expert_or_404(db, expert_id)
        override = ExpertAvailabilityOverrideModel(
            expert_id=expert_id,
            override_date=payload.override_date,
            status=payload.status,
            start_time=payload.start_time,
            end_time=payload.end_time,
            buffer_time=payload.buffer_time,
        )
        return await self._overrides.create(db, override)

    async def delete_override(self, db, *, expert_id: int, override_id: int) -> None:
        override = await self._overrides.get_by_id(db, override_id)
        if override is None or override.expert_id != expert_id:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Override not found")
        await self._overrides.delete(db, override)

    # ─── Consultation slots / booking ──────────────────────────────────────

    async def get_consultation_slots(
        self,
        db,
        *,
        expert_type: str | None = None,
        expert_id: int | None = None,
        days: int = 7,
    ) -> dict[str, dict[str, list[dict[str, Any]]]]:
        if expert_id is not None:
            expert = await self._get_expert_or_404(db, expert_id)
            if expert_type and expert.expert_type != expert_type:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="expert_id does not match expert_type",
                )
            experts = [expert] if (expert.status or "").lower() == "active" else []
        else:
            experts = await self._experts.list_for_slots(db, expert_type=expert_type)

        dates = next_n_days(days)
        if not experts:
            if expert_type:
                return {expert_type: {d.isoformat(): [] for d in dates}}
            types = await ExpertTypesRepository().list_all(db)
            return {t.type_key: {d.isoformat(): [] for d in dates} for t in types}

        expert_ids = [e.expert_id for e in experts]
        blocks = await self._availability.list_by_expert_ids(db, expert_ids)
        overrides = await self._overrides.list_by_expert_ids_and_dates(
            db, expert_ids, start_date=dates[0], end_date=dates[-1]
        )

        blocks_by_expert: dict[int, list[ExpertAvailabilityModel]] = defaultdict(list)
        for b in blocks:
            blocks_by_expert[b.expert_id].append(b)
        overrides_by_expert: dict[int, list[ExpertAvailabilityOverrideModel]] = defaultdict(list)
        for o in overrides:
            overrides_by_expert[o.expert_id].append(o)

        by_type_raw: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
        for expert in experts:
            default_duration = expert.session_duration_mins or 30
            e_blocks = blocks_by_expert.get(expert.expert_id, [])
            e_overrides = overrides_by_expert.get(expert.expert_id, [])
            for day in dates:
                if not expert_effective_on(expert, day):
                    continue
                day_slots = compute_expert_day_slots(
                    day=day,
                    blocks=e_blocks,
                    overrides=e_overrides,
                    default_duration=default_duration,
                )
                date_iso = day.isoformat()
                for start, duration in day_slots:
                    by_type_raw[expert.expert_type].append((date_iso, start, duration))

        type_keys: list[str]
        if expert_type:
            type_keys = [expert_type]
        elif expert_id is not None and experts:
            type_keys = [experts[0].expert_type]
        else:
            types = await ExpertTypesRepository().list_all(db)
            type_keys = [t.type_key for t in types]
            for key in by_type_raw:
                if key not in type_keys:
                    type_keys.append(key)

        result: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for key in type_keys:
            aggregated = aggregate_slots(by_type_raw.get(key, []))
            # Ensure all dates present
            day_map: dict[str, list[dict[str, Any]]] = {
                d.isoformat(): aggregated.get(d.isoformat(), []) for d in dates
            }
            for d_iso, slots in aggregated.items():
                day_map[d_iso] = slots
            result[key] = day_map
        return result

    async def _slot_is_available(
        self,
        db,
        *,
        expert_type: str,
        day: date,
        slot_hhmm: str,
        expert_id: int | None,
    ) -> bool:
        if expert_id is not None:
            experts = await self._experts.list_for_slots(db, expert_id=expert_id)
        else:
            experts = await self._experts.list_for_slots(db, expert_type=expert_type)

        if not experts:
            return False

        expert_ids = [e.expert_id for e in experts]
        blocks = await self._availability.list_by_expert_ids(db, expert_ids)
        overrides = await self._overrides.list_by_expert_ids_and_dates(
            db, expert_ids, start_date=day, end_date=day
        )
        blocks_by_expert: dict[int, list[ExpertAvailabilityModel]] = defaultdict(list)
        for b in blocks:
            blocks_by_expert[b.expert_id].append(b)
        overrides_by_expert: dict[int, list[ExpertAvailabilityOverrideModel]] = defaultdict(list)
        for o in overrides:
            overrides_by_expert[o.expert_id].append(o)

        for expert in experts:
            if expert.expert_type != expert_type:
                continue
            if not expert_effective_on(expert, day):
                continue
            if is_slot_available_for_expert(
                day=day,
                slot_hhmm=slot_hhmm,
                blocks=blocks_by_expert.get(expert.expert_id, []),
                overrides=overrides_by_expert.get(expert.expert_id, []),
                default_duration=expert.session_duration_mins or 30,
            ):
                return True
        return False

    async def book_consultation_slot(
        self,
        db,
        *,
        user_id: int,
        payload: ConsultationBookRequest,
    ) -> dict[str, Any]:
        slot_hhmm = normalize_hhmm(payload.slot)
        engagement = await db.get(Engagement, payload.engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        allowed = engagement.consultations if isinstance(engagement.consultations, dict) else {}
        if allowed.get(payload.expert_type) is not True:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Consultation not available for this engagement: {payload.expert_type}",
            )

        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id == payload.engagement_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")

        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)

        booking = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            payload.expert_type,
        )
        if booking is not None and not booking.want:
            booking = None
        if booking is None or not booking.want:
            booking = await self._consultation_bookings.create_or_update_for_type(
                db,
                participant,
                payload.expert_type,
                want=True,
            )
        if booking.expert_id is not None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation already confirmed by an expert",
            )

        mode = effective_consultation_mode(engagement)
        persisted_cabin: str | None = None

        if mode == ConsultationMode.offline:
            cabin_key = (payload.cabin or "").strip()
            if not cabin_key:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="cabin is required for offline consultations",
                )
            persisted_cabin, slot_hhmm = await validate_consultation_cabin_slot_for_booking(
                db,
                engagement=engagement,
                expert_type=payload.expert_type,
                consultation_date=payload.date,
                cabin_key=cabin_key,
                slot_val=payload.slot,
                consultation_bookings=self._consultation_bookings,
            )
        else:
            slot_hhmm = normalize_hhmm(payload.slot)
            available = await self._slot_is_available(
                db,
                expert_type=payload.expert_type,
                day=payload.date,
                slot_hhmm=slot_hhmm,
                expert_id=payload.expert_id,
            )
            if not available:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Selected slot is not available",
                )

        booking.consultation_date = payload.date
        booking.consultation_slot = slot_hhmm
        booking.consultation_cabin = persisted_cabin
        db.add(booking)
        db.add(participant)
        await db.flush()

        participant_user = await db.get(User, user_id)
        if participant_user is not None:
            from modules.engagements.repository import EngagementsRepository
            from modules.notifications.consultation_booking_alert_notify import (
                notify_onboarding_assistants_on_consultation_booking,
            )
            from modules.notifications.repository import NotificationsRepository
            from modules.notifications.service import NotificationsService

            await notify_onboarding_assistants_on_consultation_booking(
                db,
                notifications_service=NotificationsService(
                    repository=NotificationsRepository(),
                ),
                notifications_repository=NotificationsRepository(),
                engagements_repository=EngagementsRepository(),
                engagement=engagement,
                participant_user=participant_user,
                participant_user_id=user_id,
                expert_type=payload.expert_type,
                expert_id=payload.expert_id,
                consultation_date=payload.date,
                consultation_slot=slot_hhmm,
                consultation_cabin=persisted_cabin,
            )

        return {
            "message": "We have received your slot. We will let you know when expert confirms",
            "engagement_id": payload.engagement_id,
            "expert_type": payload.expert_type,
            "date": payload.date.isoformat(),
            "slot": slot_hhmm,
        }

    async def _release_booked_override_for_slot(
        self,
        db,
        *,
        expert_id: int,
        consultation_date: date,
        slot_hhmm: str,
    ) -> None:
        overrides = await self._overrides.list_by_expert_ids_and_dates(
            db,
            [expert_id],
            start_date=consultation_date,
            end_date=consultation_date,
        )
        slot_time = parse_slot_time(slot_hhmm)
        for override in overrides:
            if (override.status or "").lower() != "booked":
                continue
            if override.start_time != slot_time:
                continue
            await self._overrides.delete(db, override)

    async def reschedule_consultation_slot(
        self,
        db,
        *,
        user_id: int,
        payload: ConsultationRescheduleRequest,
    ) -> dict[str, Any]:
        engagement = await db.get(Engagement, payload.engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        allowed = engagement.consultations if isinstance(engagement.consultations, dict) else {}
        if not any(bool(v) for v in allowed.values()):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Engagement does not offer any consultation",
            )
        if allowed.get(payload.expert_type) is not True:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Consultation not available for this engagement: {payload.expert_type}",
            )

        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id == payload.engagement_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")

        from modules.engagements.participant_eligibility import ensure_participant_paid

        ensure_participant_paid(participant)

        booking = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            payload.expert_type,
        )
        if booking is None or not booking.want:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant did not request this consultation",
            )
        if booking.done:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation is already completed",
            )

        ensure_schedule_change_allowed(
            booking.consultation_date,
            booking.consultation_slot,
            message=MSG_CONSULTATION_RESCHEDULE,
        )

        previous_expert_id = booking.expert_id
        previous_date = booking.consultation_date
        previous_slot = normalize_hhmm(booking.consultation_slot) if booking.consultation_slot else None

        if previous_expert_id is not None and previous_date is not None and previous_slot:
            await self._release_booked_override_for_slot(
                db,
                expert_id=previous_expert_id,
                consultation_date=previous_date,
                slot_hhmm=previous_slot,
            )

        slot_detail = None
        if engagement.slot_detail_id is not None:
            slot_detail = await EngagementSlotInfoRepository().get_by_id(
                db,
                int(engagement.slot_detail_id),
            )

        persisted_cabin: str | None = None
        if slot_detail_is_configured(slot_detail):
            cabin_key = (payload.consultation_cabin or "").strip()
            persisted_cabin, slot_hhmm = await validate_consultation_cabin_slot_for_booking(
                db,
                engagement=engagement,
                expert_type=payload.expert_type,
                consultation_date=payload.consultation_date,
                cabin_key=cabin_key,
                slot_val=payload.consultation_slot,
                consultation_bookings=self._consultation_bookings,
                exclude_consultation_id=booking.consultation_id,
            )
        else:
            if engagement.start_date and payload.consultation_date < engagement.start_date:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Consultation date is outside the engagement window",
                )
            if engagement.end_date and payload.consultation_date > engagement.end_date:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Consultation date is outside the engagement window",
                )
            slot_hhmm = normalize_hhmm(payload.consultation_slot)
            available = await self._slot_is_available(
                db,
                expert_type=payload.expert_type,
                day=payload.consultation_date,
                slot_hhmm=slot_hhmm,
                expert_id=None,
            )
            if not available:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Selected slot is not available",
                )

        booking.consultation_date = payload.consultation_date
        booking.consultation_slot = slot_hhmm
        booking.consultation_cabin = persisted_cabin
        booking.expert_id = None
        booking.meet_link = None
        db.add(booking)
        db.add(participant)
        await db.flush()

        participant_user = await db.get(User, user_id)
        if participant_user is not None:
            from modules.engagements.repository import EngagementsRepository
            from modules.notifications.consultation_booking_alert_notify import (
                notify_onboarding_assistants_on_consultation_booking,
            )
            from modules.notifications.repository import NotificationsRepository
            from modules.notifications.service import NotificationsService

            await notify_onboarding_assistants_on_consultation_booking(
                db,
                notifications_service=NotificationsService(
                    repository=NotificationsRepository(),
                ),
                notifications_repository=NotificationsRepository(),
                engagements_repository=EngagementsRepository(),
                engagement=engagement,
                participant_user=participant_user,
                participant_user_id=user_id,
                expert_type=payload.expert_type,
                expert_id=None,
                consultation_date=payload.consultation_date,
                consultation_slot=slot_hhmm,
                consultation_cabin=persisted_cabin,
            )

        return {
            "message": "Consultation rescheduled",
            "engagement_id": payload.engagement_id,
            "expert_type": payload.expert_type,
            "date": payload.consultation_date.isoformat(),
            "slot": slot_hhmm,
            "cabin": persisted_cabin,
            "expert_id": None,
        }

    async def cancel_consultation(
        self,
        db,
        *,
        user_id: int,
        payload: ConsultationCancelRequest,
    ) -> dict[str, Any]:
        engagement = await db.get(Engagement, payload.engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        allowed = engagement.consultations if isinstance(engagement.consultations, dict) else {}
        if not any(bool(v) for v in allowed.values()):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Engagement does not offer any consultation",
            )
        if allowed.get(payload.expert_type) is not True:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Consultation not available for this engagement: {payload.expert_type}",
            )

        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id == payload.engagement_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")

        booking = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            payload.expert_type,
        )
        if booking is None or not booking.want:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant did not request consultation",
            )

        ensure_schedule_change_allowed(
            booking.consultation_date,
            booking.consultation_slot,
            message=MSG_CONSULTATION_CANCEL,
        )

        if (
            booking.expert_id is not None
            and booking.consultation_date is not None
            and booking.consultation_slot
        ):
            await self._release_booked_override_for_slot(
                db,
                expert_id=booking.expert_id,
                consultation_date=booking.consultation_date,
                slot_hhmm=normalize_hhmm(booking.consultation_slot),
            )

        deleted = await self._consultation_bookings.delete_for_participant(
            db,
            participant,
            want_only=True,
            expert_type=payload.expert_type,
        )

        return {
            "message": "Consultation cancelled",
            "engagement_id": payload.engagement_id,
            "expert_type": payload.expert_type,
            "deleted_count": len(deleted),
        }

    @staticmethod
    def _online_consultation_engagement_sql_filter():
        """Engagements eligible for expert portal request flow."""
        return Engagement.consultation_mode == ConsultationMode.online

    def _pending_online_consultation_requests_base_query(self):
        return (
            select(ConsultationBooking, EngagementParticipant, Engagement, User)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == ConsultationBooking.engagement_participant_id,
            )
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .join(User, User.user_id == EngagementParticipant.user_id)
            .where(Engagement.status.in_(("running", "scheduled")))
            .where(self._online_consultation_engagement_sql_filter())
            .where(ConsultationBooking.want.is_(True))
            .where(ConsultationBooking.expert_id.is_(None))
        )

    def _portal_pending_requests_admin_scope(
        self,
        *,
        employee: EmployeeContext | None,
    ) -> bool:
        return employee is not None and (
            employee.role == EmployeeRole.admin or has_route_admin_scope(employee)
        )

    async def _apply_portal_pending_request_actor_scope(
        self,
        query,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
    ):
        if self._portal_pending_requests_admin_scope(employee=employee):
            return query
        if partner is not None:
            actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
            if actor_expert is None:
                return query.where(ConsultationBooking.consultation_id < 0)
            query = query.where(ConsultationBooking.expert_type == actor_expert.expert_type)
            return query.join(
                OnboardingAssistantAssignment,
                (OnboardingAssistantAssignment.engagement_id == Engagement.engagement_id)
                & (OnboardingAssistantAssignment.partner_id == partner.partner_id),
            )
        return query.where(ConsultationBooking.consultation_id < 0)

    async def _fetch_pending_online_consultation_request_rows(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
    ):
        query = self._pending_online_consultation_requests_base_query().order_by(
            ConsultationBooking.consultation_id.desc()
        )
        query = await self._apply_portal_pending_request_actor_scope(
            query,
            db,
            employee=employee,
            partner=partner,
        )
        result = await db.execute(query)
        return result.all()

    async def _ensure_online_portal_partner_engagement_assignment(
        self,
        db,
        *,
        partner: Partner,
        engagement_id: int,
    ) -> None:
        from modules.engagements.repository import EngagementsRepository

        repo = EngagementsRepository()
        assignment = await repo.get_onboarding_assistant_assignment(
            db,
            engagement_id=engagement_id,
            partner_id=partner.partner_id,
        )
        if assignment is None:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You are not assigned to this engagement",
            )

    async def list_consultation_requests(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        ensure_expert_portal_access(employee, partner=partner)
        rows = await self._fetch_pending_online_consultation_request_rows(
            db,
            employee=employee,
            partner=partner,
        )
        total = len(rows)
        start = (page - 1) * limit
        page_rows = rows[start : start + limit]
        items: list[dict[str, Any]] = []
        for booking, participant, engagement, user in page_rows:
            pref = booking_to_api_preference(booking)
            items.append(
                {
                    "consultation_id": booking.consultation_id,
                    "user_id": user.user_id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "email": mask_email(user.email),
                    "phone": mask_phone(user.phone),
                    "engagement_id": engagement.engagement_id,
                    "engagement_code": engagement.engagement_code,
                    "expert_type": booking.expert_type,
                    "date": pref.get("date"),
                    "slot": pref.get("slot"),
                    "engagement_participant_id": participant.engagement_participant_id,
                }
            )
        return items, total

    async def confirm_consultation_request(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        payload: ConsultationConfirmRequest,
    ) -> dict[str, Any]:
        ensure_expert_portal_access(employee, partner=partner)
        slot_hhmm = normalize_hhmm(payload.slot)

        confirming_expert_id = payload.expert_id
        if confirming_expert_id is None:
            expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
            if expert is None:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="expert_id is required when the current user is not linked to an expert",
                )
            confirming_expert_id = expert.expert_id

        expert = await self._get_expert_or_404(db, confirming_expert_id)
        if expert.expert_type != payload.expert_type:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Expert type does not match the request",
            )

        # Experts may only confirm as themselves
        if partner is not None:
            own = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
            if own is None or own.expert_id != confirming_expert_id:
                raise AppError(status_code=403, error_code="FORBIDDEN", message="Cannot confirm for another expert")

        engagement = await db.get(Engagement, payload.engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")
        if engagement.consultation_mode != ConsultationMode.online:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation requests are only available for online engagements",
            )

        if partner is not None:
            await self._ensure_online_portal_partner_engagement_assignment(
                db,
                partner=partner,
                engagement_id=payload.engagement_id,
            )

        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.user_id == payload.user_id)
            .where(EngagementParticipant.engagement_id == payload.engagement_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")

        booking = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            payload.expert_type,
        )
        if booking is None or not booking.want:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant did not request this consultation",
            )
        if booking.expert_id is not None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation already confirmed",
            )

        pref = booking_to_api_preference(booking)
        if pref.get("date") and pref["date"] != payload.date.isoformat():
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Date does not match requested slot")
        if pref.get("slot") and normalize_hhmm(pref["slot"]) != slot_hhmm:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Slot does not match requested slot")

        available = await self._slot_is_available(
            db,
            expert_type=payload.expert_type,
            day=payload.date,
            slot_hhmm=slot_hhmm,
            expert_id=confirming_expert_id,
        )
        if not available:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Selected slot is not available for this expert",
            )

        booking.consultation_date = payload.date
        booking.consultation_slot = slot_hhmm
        booking.expert_id = confirming_expert_id
        booking.done = False
        db.add(booking)
        db.add(participant)

        override = ExpertAvailabilityOverrideModel(
            expert_id=confirming_expert_id,
            override_date=payload.date,
            status="booked",
            start_time=parse_slot_time(slot_hhmm),
            end_time=None,
            buffer_time=None,
        )
        await self._overrides.create(db, override)
        await db.flush()

        from modules.notifications.consultation_confirmed_notify import (
            notify_participant_on_consultation_confirmed,
        )
        from modules.users.models import User

        participant_user = await db.get(User, int(payload.user_id))
        if participant_user is not None:
            await notify_participant_on_consultation_confirmed(
                db,
                engagement=engagement,
                participant_user=participant_user,
                participant_user_id=int(payload.user_id),
                booking=booking,
                expert=expert,
            )

        return {
            "message": "Consultation confirmed",
            "user_id": payload.user_id,
            "engagement_id": payload.engagement_id,
            "expert_type": payload.expert_type,
            "expert_id": confirming_expert_id,
            "date": payload.date.isoformat(),
            "slot": slot_hhmm,
        }

    async def list_upcoming_consultations(self, db, *, employee: EmployeeContext | None = None, partner: Partner | None = None) -> list[dict[str, Any]]:
        ensure_expert_portal_access(employee, partner=partner)
        expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        if expert is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Current user is not linked to an expert profile",
            )

        result = await db.execute(
            select(ConsultationBooking, EngagementParticipant, Engagement, User)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == ConsultationBooking.engagement_participant_id,
            )
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .join(User, User.user_id == EngagementParticipant.user_id)
            .where(ConsultationBooking.want.is_(True))
            .where(ConsultationBooking.done.is_(False))
            .where(ConsultationBooking.expert_id == expert.expert_id)
            .order_by(ConsultationBooking.consultation_date.asc(), ConsultationBooking.consultation_slot.asc())
        )
        rows = result.all()
        items: list[dict[str, Any]] = []
        for booking, participant, engagement, user in rows:
            pref = booking_to_api_preference(booking)
            if not is_upcoming_slot(pref.get("date"), pref.get("slot")):
                continue
            items.append(
                {
                    "consultation_id": booking.consultation_id,
                    "user_id": user.user_id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "email": mask_email(user.email),
                    "phone": mask_phone(user.phone),
                    "engagement_id": engagement.engagement_id,
                    "engagement_code": engagement.engagement_code,
                    "expert_type": booking.expert_type,
                    "date": pref.get("date"),
                    "slot": pref.get("slot"),
                    "expert_id": expert.expert_id,
                    "meet_link": booking.meet_link,
                    "engagement_participant_id": participant.engagement_participant_id,
                }
            )

        items.sort(key=lambda x: (x.get("date") or "", x.get("slot") or ""))
        return items

    _DASHBOARD_REQUESTS_PREVIEW = 5
    _WEEKDAY_NAMES = (
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday",
    )

    @staticmethod
    def _empty_portal_dashboard(*, session_duration_mins: int = 30) -> dict[str, Any]:
        today = date.today()
        week_start = today - timedelta(days=today.weekday())
        days = []
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            days.append(
                {
                    "date": day.isoformat(),
                    "weekday": ExpertAvailabilityService._WEEKDAY_NAMES[offset],
                    "hours": 0.0,
                    "count": 0,
                }
            )
        return {
            "summary": {
                "requests_waiting": 0,
                "consultations_today": 0,
                "consultations_today_completed": 0,
                "consultations_today_upcoming": 0,
                "open_camps": 0,
                "hours_this_week": 0.0,
            },
            "todays_consultations": [],
            "requests_waiting": [],
            "open_camps": [],
            "weekly_hours": {
                "total_hours": 0.0,
                "completed_count": 0,
                "upcoming_count": 0,
                "session_duration_mins": session_duration_mins,
                "days": days,
            },
        }

    @staticmethod
    def _waiting_minutes(created_at: datetime | None, *, now: datetime) -> int:
        if created_at is None:
            return 0
        now_aware = now if now.tzinfo is not None else datetime.now(timezone.utc)
        created = created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        delta = now_aware.astimezone(timezone.utc) - created.astimezone(timezone.utc)
        return max(0, int(delta.total_seconds() // 60))

    @staticmethod
    def _hours_from_count(count: int, session_duration_mins: int) -> float:
        return round((count * session_duration_mins) / 60.0, 1)

    async def _next_pending_camp_slot(
        self,
        db,
        *,
        engagement_id: int,
        expert_type: str | None = None,
    ) -> tuple[str | None, str | None]:
        query = (
            select(ConsultationBooking)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id
                == ConsultationBooking.engagement_participant_id,
            )
            .where(EngagementParticipant.engagement_id == engagement_id)
            .where(ConsultationBooking.want.is_(True))
            .where(ConsultationBooking.done.is_(False))
        )
        if expert_type is not None:
            query = query.where(ConsultationBooking.expert_type == expert_type)
        query = query.order_by(
            ConsultationBooking.consultation_date.asc().nulls_last(),
            ConsultationBooking.consultation_slot.asc().nulls_last(),
        ).limit(1)
        result = await db.execute(query)
        booking = result.scalar_one_or_none()
        if booking is None:
            return None, None
        pref = booking_to_api_preference(booking)
        date_val = pref.get("date")
        slot_val = pref.get("slot")
        return (
            str(date_val) if date_val else None,
            str(slot_val) if slot_val else None,
        )

    async def get_portal_dashboard(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
    ) -> dict[str, Any]:
        ensure_expert_portal_access(employee, partner=partner)
        expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        if expert is None:
            return self._empty_portal_dashboard()

        now = datetime.now()
        today = now.date()
        session_duration_mins = expert.session_duration_mins or 30
        if session_duration_mins <= 0:
            session_duration_mins = 30
        week_start = today - timedelta(days=today.weekday())
        week_end = week_start + timedelta(days=6)

        request_rows = await self._fetch_pending_online_consultation_request_rows(
            db,
            employee=employee,
            partner=partner,
        )
        requests_waiting: list[dict[str, Any]] = []
        for booking, participant, engagement, user in request_rows[: self._DASHBOARD_REQUESTS_PREVIEW]:
            pref = booking_to_api_preference(booking)
            created_at = booking.created_at
            requests_waiting.append(
                {
                    "consultation_id": booking.consultation_id,
                    "user_id": user.user_id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "expert_type": booking.expert_type,
                    "engagement_id": engagement.engagement_id,
                    "engagement_name": engagement.engagement_name,
                    "engagement_code": engagement.engagement_code,
                    "date": pref.get("date"),
                    "slot": pref.get("slot"),
                    "created_at": created_at.isoformat() if created_at else None,
                    "waiting_minutes": self._waiting_minutes(created_at, now=now),
                }
            )

        today_result = await db.execute(
            select(ConsultationBooking, EngagementParticipant, Engagement, User)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == ConsultationBooking.engagement_participant_id,
            )
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .join(User, User.user_id == EngagementParticipant.user_id)
            .where(ConsultationBooking.want.is_(True))
            .where(ConsultationBooking.expert_id == expert.expert_id)
            .where(ConsultationBooking.consultation_date == today)
            .order_by(ConsultationBooking.consultation_slot.asc().nulls_last())
        )
        todays_consultations: list[dict[str, Any]] = []
        today_completed = 0
        for booking, participant, engagement, user in today_result.all():
            pref = booking_to_api_preference(booking)
            date_val = pref.get("date")
            slot_val = pref.get("slot")
            status = consultation_dashboard_status(
                done=bool(booking.done),
                date_str=str(date_val) if date_val else None,
                slot_str=str(slot_val) if slot_val else None,
                session_duration_mins=session_duration_mins,
                now=now,
            )
            if status == "completed":
                today_completed += 1
            mode = effective_consultation_mode(engagement).value
            todays_consultations.append(
                {
                    "consultation_id": booking.consultation_id,
                    "user_id": user.user_id,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "expert_type": booking.expert_type,
                    "engagement_id": engagement.engagement_id,
                    "engagement_name": engagement.engagement_name,
                    "engagement_code": engagement.engagement_code,
                    "date": date_val,
                    "slot": slot_val,
                    "meet_link": booking.meet_link,
                    "mode": mode,
                    "done": bool(booking.done),
                    "status": status,
                }
            )

        week_result = await db.execute(
            select(ConsultationBooking)
            .where(ConsultationBooking.want.is_(True))
            .where(ConsultationBooking.expert_id == expert.expert_id)
            .where(ConsultationBooking.consultation_date >= week_start)
            .where(ConsultationBooking.consultation_date <= week_end)
        )
        week_bookings = list(week_result.scalars().all())
        counts_by_offset = [0] * 7
        completed_count = 0
        upcoming_count = 0
        for booking in week_bookings:
            if booking.consultation_date is None:
                continue
            offset = (booking.consultation_date - week_start).days
            if 0 <= offset <= 6:
                counts_by_offset[offset] += 1
            if booking.done:
                completed_count += 1
            else:
                upcoming_count += 1
        days = []
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            count = counts_by_offset[offset]
            days.append(
                {
                    "date": day.isoformat(),
                    "weekday": self._WEEKDAY_NAMES[offset],
                    "hours": self._hours_from_count(count, session_duration_mins),
                    "count": count,
                }
            )
        total_hours = self._hours_from_count(len(week_bookings), session_duration_mins)

        from modules.engagements.repository import EngagementsRepository

        repo = EngagementsRepository()
        expert_type_filter = expert.expert_type
        if partner is not None:
            engagements = await repo.list_running_engagements_for_assigned_partner(
                db,
                partner_id=partner.partner_id,
            )
        elif employee is not None and (employee.role == EmployeeRole.admin or has_route_admin_scope(employee)):
            engagements = []
        else:
            engagements = []
        open_camps: list[dict[str, Any]] = []
        for engagement in engagements:
            if not self._is_offline_b2b_engagement(engagement):
                continue
            pending_count = await self._count_camp_consultation_pending(
                db,
                engagement_id=engagement.engagement_id,
                expert_type=expert_type_filter,
            )
            if pending_count <= 0:
                continue
            next_date, next_slot = await self._next_pending_camp_slot(
                db,
                engagement_id=engagement.engagement_id,
                expert_type=expert_type_filter,
            )
            open_camps.append(
                {
                    "engagement_id": engagement.engagement_id,
                    "engagement_name": engagement.engagement_name,
                    "engagement_code": engagement.engagement_code,
                    "start_date": engagement.start_date.isoformat() if engagement.start_date else None,
                    "end_date": engagement.end_date.isoformat() if engagement.end_date else None,
                    "camp_no": engagement.camp_no,
                    "city": engagement.city,
                    "consultation_pending_count": pending_count,
                    "next_consultation_date": next_date,
                    "next_consultation_slot": next_slot,
                }
            )

        return {
            "summary": {
                "requests_waiting": len(request_rows),
                "consultations_today": len(todays_consultations),
                "consultations_today_completed": today_completed,
                "consultations_today_upcoming": len(todays_consultations) - today_completed,
                "open_camps": len(open_camps),
                "hours_this_week": total_hours,
            },
            "todays_consultations": todays_consultations,
            "requests_waiting": requests_waiting,
            "open_camps": open_camps,
            "weekly_hours": {
                "total_hours": total_hours,
                "completed_count": completed_count,
                "upcoming_count": upcoming_count,
                "session_duration_mins": session_duration_mins,
                "days": days,
            },
        }

    async def mark_consultation_done(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        payload: ConsultationDoneRequest,
    ) -> dict[str, Any]:
        ensure_expert_portal_access(employee, partner=partner)

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        acting_expert_id = payload.expert_id
        if acting_expert_id is None:
            if actor_expert is None:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="expert_id is required when the current user is not linked to an expert",
                )
            acting_expert_id = actor_expert.expert_id

        if partner is not None:
            if actor_expert is None or actor_expert.expert_id != acting_expert_id:
                raise AppError(
                    status_code=403,
                    error_code="FORBIDDEN",
                    message="Cannot mark done for another expert",
                )

        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.user_id == payload.user_id)
            .where(EngagementParticipant.engagement_id == payload.engagement_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        participant = result.scalar_one_or_none()
        if participant is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")

        meet_link = (payload.meet_link or "").strip()
        if not meet_link:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="meet_link is required",
            )

        booking = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            payload.expert_type,
        )
        if booking is None or not booking.want:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant did not request this consultation",
            )
        if booking.expert_id is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation is not assigned to an expert yet",
            )
        if booking.expert_id != acting_expert_id:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation is assigned to a different expert",
            )
        if booking.done:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation is already marked done",
            )

        engagement = await db.get(Engagement, participant.engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")
        self._ensure_within_engagement_window(engagement)

        booking.meet_link = meet_link
        from modules.reports.report_timestamps import mark_consultation_done

        mark_consultation_done(booking)
        db.add(booking)
        await db.flush()

        return {
            "message": "Consultation marked as done",
            "user_id": payload.user_id,
            "engagement_id": payload.engagement_id,
            "expert_type": payload.expert_type,
            "expert_id": acting_expert_id,
            "done": True,
        }

    @staticmethod
    def _within_engagement_window(engagement: Engagement, *, on_date: date | None = None) -> bool:
        today = on_date or date.today()
        start = engagement.start_date
        end = engagement.end_date
        if start is None or end is None:
            return False
        return start <= today <= end

    def _ensure_within_engagement_window(self, engagement: Engagement, *, on_date: date | None = None) -> None:
        today = on_date or date.today()
        start = engagement.start_date
        end = engagement.end_date
        if start is None or end is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Engagement dates are not configured",
            )
        if today < start:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation cannot be marked done before the engagement start date",
            )
        if today > end:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation cannot be marked done after the engagement end date",
            )

    @staticmethod
    def _is_offline_b2b_engagement(engagement: Engagement) -> bool:
        if engagement.organization_id is None:
            return False
        return effective_consultation_mode(engagement) == ConsultationMode.offline

    async def _ensure_camp_consultation_access(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        booking: ConsultationBooking,
        engagement: Engagement,
        actor_expert: Expert | None,
    ) -> None:
        if not self._is_offline_b2b_engagement(engagement):
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )
        if not booking.want:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant did not request this consultation",
            )
        if employee is not None and (employee.role == EmployeeRole.admin or has_route_admin_scope(employee)):
            return
        if partner is None:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )

        from modules.engagements.repository import EngagementsRepository

        repo = EngagementsRepository()
        assignment = await repo.get_onboarding_assistant_assignment(
            db,
            engagement_id=engagement.engagement_id,
            partner_id=partner.partner_id,
        )
        if assignment is None:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You are not assigned to this engagement",
            )
        if actor_expert is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Current user is not linked to an expert profile",
            )
        if booking.expert_type != actor_expert.expert_type:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="Consultation type does not match your expert profile",
            )

    async def _ensure_camp_engagement_list_access(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement: Engagement,
        actor_expert: Expert | None,
    ) -> str | None:
        """Return expert_type filter for list queries (None = all types for admin)."""
        if not self._is_offline_b2b_engagement(engagement):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Engagement is not an offline camp consultation",
            )
        if employee is not None and (employee.role == EmployeeRole.admin or has_route_admin_scope(employee)):
            return None
        if partner is None:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )
        if actor_expert is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Current user is not linked to an expert profile",
            )

        from modules.engagements.repository import EngagementsRepository

        repo = EngagementsRepository()
        assignment = await repo.get_onboarding_assistant_assignment(
            db,
            engagement_id=engagement.engagement_id,
            partner_id=partner.partner_id,
        )
        if assignment is None:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You are not assigned to this engagement",
            )
        return actor_expert.expert_type

    async def _count_camp_consultation_pending(
        self,
        db,
        *,
        engagement_id: int,
        expert_type: str | None = None,
    ) -> int:
        query = (
            select(func.count())
            .select_from(ConsultationBooking)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id
                == ConsultationBooking.engagement_participant_id,
            )
            .where(EngagementParticipant.engagement_id == engagement_id)
            .where(ConsultationBooking.want.is_(True))
            .where(ConsultationBooking.done.is_(False))
        )
        if expert_type is not None:
            query = query.where(ConsultationBooking.expert_type == expert_type)
        result = await db.execute(query)
        return int(result.scalar_one())

    async def list_camp_consultation_engagements(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
    ) -> list[dict[str, Any]]:
        ensure_expert_portal_access(employee, partner=partner)
        from modules.engagements.repository import EngagementsRepository

        repo = EngagementsRepository()
        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        expert_type_filter: str | None = None

        if partner is not None:
            if actor_expert is None:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Current user is not linked to an expert profile",
                )
            expert_type_filter = actor_expert.expert_type
            engagements = await repo.list_running_engagements_for_assigned_partner(
                db,
                partner_id=partner.partner_id,
            )
        elif employee is not None and (employee.role == EmployeeRole.admin or has_route_admin_scope(employee)):
            engagements = await repo.list_running_engagements(db)
        else:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="You do not have permission to perform this action",
            )

        offline_engagements = [e for e in engagements if self._is_offline_b2b_engagement(e)]
        items: list[dict[str, Any]] = []
        for engagement in offline_engagements:
            pending_count = await self._count_camp_consultation_pending(
                db,
                engagement_id=engagement.engagement_id,
                expert_type=expert_type_filter,
            )
            items.append(
                {
                    "engagement_id": engagement.engagement_id,
                    "engagement_name": engagement.engagement_name,
                    "engagement_code": engagement.engagement_code,
                    "start_date": engagement.start_date.isoformat() if engagement.start_date else None,
                    "end_date": engagement.end_date.isoformat() if engagement.end_date else None,
                    "status": engagement.status,
                    "camp_no": engagement.camp_no,
                    "city": engagement.city,
                    "consultation_pending_count": pending_count,
                }
            )
        return items

    async def list_camp_consultation_participants(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement_id: int,
    ) -> list[dict[str, Any]]:
        ensure_expert_portal_access(employee, partner=partner)
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        expert_type_filter = await self._ensure_camp_engagement_list_access(
            db,
            employee=employee,
            partner=partner,
            engagement=engagement,
            actor_expert=actor_expert,
        )

        participant_result = await db.execute(
            select(EngagementParticipant, User)
            .join(User, User.user_id == EngagementParticipant.user_id)
            .where(EngagementParticipant.engagement_id == engagement_id)
            .order_by(
                User.first_name.asc().nulls_last(),
                User.last_name.asc().nulls_last(),
                EngagementParticipant.engagement_participant_id.asc(),
            )
        )
        participant_rows = participant_result.all()
        participant_ids = [participant.engagement_participant_id for participant, _user in participant_rows]
        bookings_by_participant = await self._consultation_bookings.get_for_participants_batch(
            db,
            participant_ids,
        )

        items: list[dict[str, Any]] = []
        for participant, user in participant_rows:
            bookings = bookings_by_participant.get(participant.engagement_participant_id, [])
            booking: ConsultationBooking | None
            if expert_type_filter is not None:
                booking = next((b for b in bookings if b.expert_type == expert_type_filter), None)
                requested = booking is not None and bool(booking.want)
            else:
                requested = any(bool(b.want) for b in bookings)
                booking = next((b for b in bookings if b.want), None)
                if booking is None and bookings:
                    booking = bookings[0]

            row_expert_type = (
                booking.expert_type
                if booking is not None
                else (expert_type_filter or "")
            )
            items.append(
                self._camp_participant_list_item(
                    participant,
                    user,
                    booking,
                    expert_type_label=row_expert_type,
                    requested=requested,
                )
            )
        return items

    @staticmethod
    def _camp_participant_list_item(
        participant: EngagementParticipant,
        user: User,
        booking: ConsultationBooking | None,
        *,
        expert_type_label: str,
        requested: bool,
    ) -> dict[str, Any]:
        pref = booking_to_api_preference(booking) if booking is not None else {}
        consent = (
            normalize_consent(booking.consent) if booking is not None else None
        )
        return {
            "engagement_participant_id": participant.engagement_participant_id,
            "consultation_id": booking.consultation_id if booking is not None else None,
            "user_id": user.user_id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": mask_email(user.email),
            "phone": mask_phone(user.phone),
            "date": pref.get("date"),
            "slot": pref.get("slot"),
            "cabin": pref.get("cabin"),
            "done": bool(booking.done) if booking is not None else False,
            "expert_type": expert_type_label,
            "requested": requested,
            "want": requested,
            "consent": consent,
        }

    def _resolve_camp_request_expert_type(
        self,
        *,
        employee: EmployeeContext | None,
        partner: Partner | None,
        actor_expert: Expert | None,
        payload_expert_type: str | None,
    ) -> str:
        if partner is not None:
            if actor_expert is None:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Current user is not linked to an expert profile",
                )
            return actor_expert.expert_type
        if employee is not None and (
            employee.role == EmployeeRole.admin or has_route_admin_scope(employee)
        ):
            expert_type = (payload_expert_type or "").strip()
            if not expert_type:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="expert_type is required",
                )
            return expert_type
        raise AppError(
            status_code=403,
            error_code="FORBIDDEN",
            message="You do not have permission to perform this action",
        )

    async def _get_camp_participant_for_request(
        self,
        db,
        *,
        engagement_id: int,
        engagement_participant_id: int,
    ) -> tuple[EngagementParticipant, User]:
        participant = await db.get(EngagementParticipant, engagement_participant_id)
        if participant is None or participant.engagement_id != engagement_id:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")
        user = await db.get(User, participant.user_id)
        if user is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")
        return participant, user

    async def mark_camp_consultation_requested(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement_id: int,
        engagement_participant_id: int,
        payload: CampConsultationDirectRequestBody,
    ) -> dict[str, Any]:
        ensure_expert_portal_access(employee, partner=partner)
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        await self._ensure_camp_engagement_list_access(
            db,
            employee=employee,
            partner=partner,
            engagement=engagement,
            actor_expert=actor_expert,
        )

        expert_type = self._resolve_camp_request_expert_type(
            employee=employee,
            partner=partner,
            actor_expert=actor_expert,
            payload_expert_type=payload.expert_type,
        )

        allowed = engagement.consultations if isinstance(engagement.consultations, dict) else {}
        if allowed.get(expert_type) is not True:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Consultation not available for this engagement: {expert_type}",
            )

        participant, user = await self._get_camp_participant_for_request(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
        )

        existing = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            expert_type,
        )
        if existing is not None and bool(existing.want):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant has already requested this consultation",
            )

        booking = await self._consultation_bookings.create_or_update_for_type(
            db,
            participant,
            expert_type,
            want=True,
        )

        return self._camp_participant_list_item(
            participant,
            user,
            booking,
            expert_type_label=expert_type,
            requested=True,
        )

    async def send_camp_consultation_request_otp(
        self,
        db,
        *,
        auth_service: Any,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement_id: int,
        engagement_participant_id: int,
        payload: CampConsultationRequestSendOtpRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> tuple[dict[str, Any], Any]:
        from modules.auth.service import AuthService

        if not isinstance(auth_service, AuthService):
            raise TypeError("auth_service must be AuthService")

        ensure_expert_portal_access(employee, partner=partner)
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        await self._ensure_camp_engagement_list_access(
            db,
            employee=employee,
            partner=partner,
            engagement=engagement,
            actor_expert=actor_expert,
        )

        expert_type = self._resolve_camp_request_expert_type(
            employee=employee,
            partner=partner,
            actor_expert=actor_expert,
            payload_expert_type=payload.expert_type,
        )

        allowed = engagement.consultations if isinstance(engagement.consultations, dict) else {}
        if allowed.get(expert_type) is not True:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Consultation not available for this engagement: {expert_type}",
            )

        consent_payload = normalize_consent(payload.consent.model_dump())
        if not any(consent_payload.values()):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="At least one consent option must be granted",
            )

        participant, user = await self._get_camp_participant_for_request(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
        )

        existing = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            expert_type,
        )
        if existing is not None and bool(existing.want):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant has already requested this consultation",
            )

        session_id, delivery = await auth_service.send_otp_for_user_id(
            db,
            user_id=user.user_id,
            ip_address=ip_address,
            user_agent=user_agent,
            endpoint=endpoint,
        )

        otp_repo = CampConsultationRequestOtpRepository()
        context = CampConsultationRequestOtpContext(
            auth_otp_session_id=session_id,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
            expert_type=expert_type,
            intent=CAMP_CONSULTATION_OTP_INTENT_REQUEST,
            consent=consent_payload,
            initiated_by_partner_id=partner.partner_id if partner is not None else None,
            initiated_by_employee_id=employee.employee_id if employee is not None else None,
        )
        await otp_repo.create(db, context)

        return (
            {
                "session_id": session_id,
                "masked_phone": mask_phone(user.phone),
            },
            delivery,
        )

    async def verify_camp_consultation_request_otp(
        self,
        db,
        *,
        auth_service: Any,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement_id: int,
        engagement_participant_id: int,
        payload: CampConsultationRequestVerifyOtpRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> dict[str, Any]:
        from modules.auth.service import AuthService

        if not isinstance(auth_service, AuthService):
            raise TypeError("auth_service must be AuthService")

        ensure_expert_portal_access(employee, partner=partner)
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        await self._ensure_camp_engagement_list_access(
            db,
            employee=employee,
            partner=partner,
            engagement=engagement,
            actor_expert=actor_expert,
        )

        participant, user = await self._get_camp_participant_for_request(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
        )

        otp_repo = CampConsultationRequestOtpRepository()
        context = await otp_repo.get_active_for_verify(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
            auth_otp_session_id=payload.session_id,
            initiated_by_partner_id=partner.partner_id if partner is not None else None,
            initiated_by_employee_id=employee.employee_id if employee is not None else None,
            intent=CAMP_CONSULTATION_OTP_INTENT_REQUEST,
        )
        if context is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="OTP session not found or expired. Please request a new code.",
            )

        await auth_service.verify_otp_for_user_session(
            db,
            user_id=user.user_id,
            session_id=payload.session_id,
            otp=payload.otp.strip(),
            ip_address=ip_address,
            user_agent=user_agent,
            endpoint=endpoint,
        )

        consent = normalize_consent(context.consent)
        booking = await self._consultation_bookings.create_or_update_for_type(
            db,
            participant,
            context.expert_type,
            want=True,
            consent=consent,
        )
        await otp_repo.mark_consumed(db, context.id)

        return self._camp_participant_list_item(
            participant,
            user,
            booking,
            expert_type_label=context.expert_type,
            requested=True,
        )

    @staticmethod
    def _camp_health_consent_complete(consent: dict[str, Any] | None) -> bool:
        normalized = normalize_consent(consent or {})
        return bool(normalized.get("bio_ai") and normalized.get("blood_report") and normalized.get("questionnaire"))

    async def send_camp_consultation_update_consent_otp(
        self,
        db,
        *,
        auth_service: Any,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement_id: int,
        engagement_participant_id: int,
        payload: CampConsultationRequestSendOtpRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> tuple[dict[str, Any], Any]:
        from modules.auth.service import AuthService

        if not isinstance(auth_service, AuthService):
            raise TypeError("auth_service must be AuthService")

        ensure_expert_portal_access(employee, partner=partner)
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        await self._ensure_camp_engagement_list_access(
            db,
            employee=employee,
            partner=partner,
            engagement=engagement,
            actor_expert=actor_expert,
        )

        expert_type = self._resolve_camp_request_expert_type(
            employee=employee,
            partner=partner,
            actor_expert=actor_expert,
            payload_expert_type=payload.expert_type,
        )

        allowed = engagement.consultations if isinstance(engagement.consultations, dict) else {}
        if allowed.get(expert_type) is not True:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Consultation not available for this engagement: {expert_type}",
            )

        consent_payload = normalize_consent(payload.consent.model_dump())
        if not any(consent_payload.values()):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="At least one consent option must be granted",
            )

        participant, user = await self._get_camp_participant_for_request(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
        )

        existing = await self._consultation_bookings.get_by_participant_and_type(
            db,
            participant.engagement_participant_id,
            expert_type,
        )
        if existing is None or not bool(existing.want):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Participant has not requested this consultation yet",
            )
        if self._camp_health_consent_complete(existing.consent if isinstance(existing.consent, dict) else None):
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Health data consent is already complete for this consultation",
            )

        session_id, delivery = await auth_service.send_otp_for_user_id(
            db,
            user_id=user.user_id,
            ip_address=ip_address,
            user_agent=user_agent,
            endpoint=endpoint,
        )

        otp_repo = CampConsultationRequestOtpRepository()
        context = CampConsultationRequestOtpContext(
            auth_otp_session_id=session_id,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
            expert_type=expert_type,
            intent=CAMP_CONSULTATION_OTP_INTENT_CONSENT,
            consent=consent_payload,
            initiated_by_partner_id=partner.partner_id if partner is not None else None,
            initiated_by_employee_id=employee.employee_id if employee is not None else None,
        )
        await otp_repo.create(db, context)

        return (
            {
                "session_id": session_id,
                "masked_phone": mask_phone(user.phone),
            },
            delivery,
        )

    async def verify_camp_consultation_update_consent_otp(
        self,
        db,
        *,
        auth_service: Any,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        engagement_id: int,
        engagement_participant_id: int,
        payload: CampConsultationRequestVerifyOtpRequest,
        ip_address: str,
        user_agent: str,
        endpoint: str,
    ) -> dict[str, Any]:
        from modules.auth.service import AuthService

        if not isinstance(auth_service, AuthService):
            raise TypeError("auth_service must be AuthService")

        ensure_expert_portal_access(employee, partner=partner)
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        await self._ensure_camp_engagement_list_access(
            db,
            employee=employee,
            partner=partner,
            engagement=engagement,
            actor_expert=actor_expert,
        )

        participant, user = await self._get_camp_participant_for_request(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
        )

        otp_repo = CampConsultationRequestOtpRepository()
        context = await otp_repo.get_active_for_verify(
            db,
            engagement_id=engagement_id,
            engagement_participant_id=engagement_participant_id,
            auth_otp_session_id=payload.session_id,
            initiated_by_partner_id=partner.partner_id if partner is not None else None,
            initiated_by_employee_id=employee.employee_id if employee is not None else None,
            intent=CAMP_CONSULTATION_OTP_INTENT_CONSENT,
        )
        if context is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="OTP session not found or expired. Please request a new code.",
            )

        await auth_service.verify_otp_for_user_session(
            db,
            user_id=user.user_id,
            session_id=payload.session_id,
            otp=payload.otp.strip(),
            ip_address=ip_address,
            user_agent=user_agent,
            endpoint=endpoint,
        )

        consent = normalize_consent(context.consent)
        booking = await self._consultation_bookings.create_or_update_for_type(
            db,
            participant,
            context.expert_type,
            consent=consent,
        )
        await otp_repo.mark_consumed(db, context.id)

        return self._camp_participant_list_item(
            participant,
            user,
            booking,
            expert_type_label=context.expert_type,
            requested=True,
        )

    async def _load_assigned_consultation_context(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
    ) -> tuple[ConsultationBooking, EngagementParticipant, Engagement, User]:
        ensure_expert_portal_access(employee, partner=partner)
        booking = await self._consultation_bookings.get_by_id(db, consultation_id)
        if booking is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Consultation not found")

        participant = await db.get(EngagementParticipant, booking.engagement_participant_id)
        if participant is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Participant not found")

        engagement = await db.get(Engagement, participant.engagement_id)
        if engagement is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Engagement not found")

        user = await db.get(User, participant.user_id)
        if user is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="User not found")

        actor_expert = await self._resolve_portal_actor_expert(db, employee=employee, partner=partner)
        if booking.expert_id is not None:
            if partner is not None:
                if actor_expert is None or booking.expert_id != actor_expert.expert_id:
                    raise AppError(
                        status_code=403,
                        error_code="FORBIDDEN",
                        message="Consultation is not assigned to you",
                    )
            return booking, participant, engagement, user

        if self._is_offline_b2b_engagement(engagement):
            await self._ensure_camp_consultation_access(
                db,
                employee=employee,
                partner=partner,
                booking=booking,
                engagement=engagement,
                actor_expert=actor_expert,
            )
            return booking, participant, engagement, user

        if partner is not None:
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="Consultation is not assigned to you",
            )
        raise AppError(
            status_code=400,
            error_code="INVALID_INPUT",
            message="Consultation is not assigned to an expert yet",
        )

    async def get_consultation_manage_detail(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
    ) -> dict[str, Any]:
        booking, participant, engagement, user = await self._load_assigned_consultation_context(
            db, employee=employee, partner=partner, consultation_id=consultation_id
        )
        pref = booking_to_api_preference(booking)
        consent = normalize_consent(booking.consent)

        from modules.reports.blood_booking_reports import get_current_report_root
        from modules.reports.blood_report_archival import is_persistable_blood_report_url
        from modules.reports.models import IndividualHealthReport

        result = await db.execute(
            select(IndividualHealthReport)
            .where(IndividualHealthReport.user_id == user.user_id)
            .where(IndividualHealthReport.engagement_id == engagement.engagement_id)
        )
        reports = list(result.scalars().all())

        has_bio_ai = any(bool((r.report_url or "").strip()) for r in reports)
        blood_root = await get_current_report_root(
            db,
            user_id=user.user_id,
            engagement_id=engagement.engagement_id,
        )
        has_blood_report = bool(
            blood_root
            and is_persistable_blood_report_url((blood_root.diagnostic_report_url or "").strip())
        )

        from modules.assessments.repository import AssessmentsRepository
        from modules.questionnaire.repository import QuestionnaireRepository

        assessments_repo = AssessmentsRepository()
        instances = await assessments_repo.list_instances_for_user_engagement(
            db, user_id=user.user_id, engagement_id=engagement.engagement_id
        )
        has_questionnaire = False
        q_repo = QuestionnaireRepository()
        for instance in instances:
            responses = await q_repo.list_responses_for_instance(
                db, assessment_instance_id=instance.assessment_instance_id, category_id=None
            )
            if responses:
                has_questionnaire = True
                break

        date_val = pref.get("date")
        slot_val = pref.get("slot")
        within_engagement_window = self._within_engagement_window(engagement)

        return {
            "consultation_id": booking.consultation_id,
            "user_id": user.user_id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": mask_email(user.email),
            "phone": mask_phone(user.phone),
            "engagement_id": engagement.engagement_id,
            "engagement_code": engagement.engagement_code,
            "start_date": engagement.start_date.isoformat() if engagement.start_date else None,
            "end_date": engagement.end_date.isoformat() if engagement.end_date else None,
            "engagement_participant_id": participant.engagement_participant_id,
            "expert_type": booking.expert_type,
            "expert_id": booking.expert_id,
            "date": date_val,
            "slot": slot_val,
            "cabin": pref.get("cabin"),
            "done": bool(booking.done),
            "meet_link": booking.meet_link,
            "consent": consent,
            "consultation_summary": booking.consultation_summary,
            "attachments": list(booking.attachments or []) if booking.attachments is not None else [],
            "shared_resources": {
                "bio_ai": {
                    "consent": bool(consent.get("bio_ai")),
                    "available": has_bio_ai,
                },
                "blood_report": {
                    "consent": bool(consent.get("blood_report")),
                    "available": has_blood_report,
                },
                "questionnaire": {
                    "consent": bool(consent.get("questionnaire")),
                    "available": has_questionnaire,
                },
            },
            "within_engagement_window": within_engagement_window,
        }

    async def update_consultation_manage(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
        payload: ConsultationManageUpdateRequest,
    ) -> dict[str, Any]:
        booking, _participant, _engagement, _user = await self._load_assigned_consultation_context(
            db, employee=employee, partner=partner, consultation_id=consultation_id
        )
        data = payload.model_dump(exclude_unset=True)
        if "consultation_summary" in data:
            booking.consultation_summary = data["consultation_summary"]
        if "attachments" in data:
            attachments = data["attachments"]
            booking.attachments = list(attachments) if attachments is not None else None
        if "meet_link" in data:
            meet_link = data["meet_link"]
            booking.meet_link = (meet_link or "").strip() or None
        db.add(booking)
        await db.flush()
        return await self.get_consultation_manage_detail(
            db, employee=employee, partner=partner, consultation_id=consultation_id
        )

    async def mark_consultation_done_by_id(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
    ) -> dict[str, Any]:
        booking, participant, engagement, user = await self._load_assigned_consultation_context(
            db, employee=employee, partner=partner, consultation_id=consultation_id
        )
        if booking.done:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="Consultation is already marked done",
            )
        self._ensure_within_engagement_window(engagement)
        from modules.reports.report_timestamps import mark_consultation_done

        mark_consultation_done(booking)
        db.add(booking)
        await db.flush()
        return {
            "message": "Consultation marked as done",
            "consultation_id": booking.consultation_id,
            "user_id": user.user_id,
            "engagement_id": engagement.engagement_id,
            "expert_type": booking.expert_type,
            "expert_id": booking.expert_id,
            "done": True,
        }

    async def _resolve_report_url_for_consultation(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
        kind: str,
    ) -> str:
        booking, participant, engagement, user = await self._load_assigned_consultation_context(
            db, employee=employee, partner=partner, consultation_id=consultation_id
        )
        consent = normalize_consent(booking.consent)
        if kind == "bio_ai":
            if not consent.get("bio_ai"):
                raise AppError(
                    status_code=403,
                    error_code="FORBIDDEN",
                    message="Patient has not consented to share BioAI report",
                )
        elif kind == "blood_report":
            if not consent.get("blood_report"):
                raise AppError(
                    status_code=403,
                    error_code="FORBIDDEN",
                    message="Patient has not consented to share blood report",
                )
        else:
            raise AppError(status_code=400, error_code="INVALID_INPUT", message="Unknown report kind")

        from modules.reports.blood_booking_reports import get_current_report_root
        from modules.reports.blood_report_archival import is_persistable_blood_report_url
        from modules.reports.models import IndividualHealthReport

        url = None
        if kind == "bio_ai":
            result = await db.execute(
                select(IndividualHealthReport)
                .where(IndividualHealthReport.user_id == user.user_id)
                .where(IndividualHealthReport.engagement_id == engagement.engagement_id)
                .order_by(IndividualHealthReport.report_id.desc())
            )
            for report in result.scalars().all():
                candidate = report.report_url
                if isinstance(candidate, str) and candidate.strip():
                    url = candidate.strip()
                    break
        else:
            blood_root = await get_current_report_root(
                db,
                user_id=user.user_id,
                engagement_id=engagement.engagement_id,
            )
            candidate = blood_root.diagnostic_report_url if blood_root else None
            if isinstance(candidate, str) and candidate.strip():
                if is_persistable_blood_report_url(candidate.strip()):
                    url = candidate.strip()
        if not url:
            raise AppError(
                status_code=404,
                error_code="NOT_FOUND",
                message="Report PDF is not available",
            )
        return url

    async def fetch_consultation_pdf_bytes(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
        kind: str,
    ) -> bytes:
        url = await self._resolve_report_url_for_consultation(
            db, employee=employee, partner=partner, consultation_id=consultation_id, kind=kind
        )
        return await self._fetch_pdf_bytes(url)

    async def _fetch_pdf_bytes(self, url: str) -> bytes:
        from pathlib import Path

        import httpx

        from core.config import settings

        media_base = settings.MEDIA_BASE_URL.rstrip("/")
        media_root = Path(settings.MEDIA_ROOT)
        blood_reports_base = (settings.BLOOD_REPORTS_BASE_URL or "").strip().rstrip("/")
        blood_reports_root = Path(settings.BLOOD_REPORTS_ROOT)

        if blood_reports_base and url.startswith(blood_reports_base + "/"):
            filename = url[len(blood_reports_base) + 1 :]
            file_path = blood_reports_root / filename
            if not file_path.is_file():
                raise AppError(status_code=404, error_code="NOT_FOUND", message="Report PDF is not available")
            payload = file_path.read_bytes()
            if not payload.startswith(b"%PDF"):
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Stored file is not a PDF")
            return payload

        if url.startswith(media_base + "/") or url.startswith("/media/"):
            relative = url
            if relative.startswith(media_base + "/"):
                relative = relative[len(media_base) + 1 :]
            elif relative.startswith("/media/"):
                relative = relative[len("/media/") :]
            file_path = media_root / relative
            if not file_path.is_file():
                raise AppError(status_code=404, error_code="NOT_FOUND", message="Report PDF is not available")
            payload = file_path.read_bytes()
            if not payload.startswith(b"%PDF"):
                raise AppError(status_code=422, error_code="INVALID_STATE", message="Stored file is not a PDF")
            return payload

        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                response = await client.get(url)
                response.raise_for_status()
                payload = response.content
        except httpx.HTTPError as exc:
            raise AppError(
                status_code=502,
                error_code="UPSTREAM_ERROR",
                message="Failed to fetch report PDF",
            ) from exc

        if not payload.startswith(b"%PDF"):
            raise AppError(status_code=422, error_code="INVALID_STATE", message="Upstream file is not a PDF")
        return payload

    async def get_consultation_questionnaire(
        self,
        db,
        *,
        employee: EmployeeContext | None = None,
        partner: Partner | None = None,
        consultation_id: int,
    ) -> dict[str, Any]:
        booking, participant, engagement, user = await self._load_assigned_consultation_context(
            db, employee=employee, partner=partner, consultation_id=consultation_id
        )
        consent = normalize_consent(booking.consent)
        if not consent.get("questionnaire"):
            raise AppError(
                status_code=403,
                error_code="FORBIDDEN",
                message="Patient has not consented to share questionnaire",
            )

        from modules.assessments.repository import AssessmentsRepository
        from modules.questionnaire.models import QuestionnaireResponse
        from modules.questionnaire.repository import QuestionnaireRepository
        from modules.questionnaire.service import QuestionnaireService
        from modules.users.repository import UsersRepository

        assessments_repo = AssessmentsRepository()
        q_repo = QuestionnaireRepository()
        q_service = QuestionnaireService(repository=q_repo, users_repository=UsersRepository())

        instances = await assessments_repo.list_instances_for_user_engagement(
            db, user_id=user.user_id, engagement_id=engagement.engagement_id
        )
        assessments_out: list[dict[str, Any]] = []
        for instance in instances:
            responses = await q_repo.list_responses_for_instance(
                db, assessment_instance_id=instance.assessment_instance_id, category_id=None
            )
            resp_by_qid: dict[int, QuestionnaireResponse] = {}
            for r in responses:
                resp_by_qid[int(r.question_id)] = r

            progress_rows = await assessments_repo.list_category_progress_for_instance(
                db, assessment_instance_id=instance.assessment_instance_id
            )
            cat_progress_map = {int(p.category_id): p for p in progress_rows}

            ordered_category_ids = await assessments_repo.get_assigned_category_ids_for_package_ordered(
                db, package_id=instance.package_id
            )
            categories_out: list[dict[str, Any]] = []
            for category_id in ordered_category_ids:
                cat = await q_repo.get_category_by_id(db, category_id)
                if cat is None:
                    continue
                cat_of = (getattr(cat, "category_of", None) or "supershyft").strip().lower()
                if cat_of != "supershyft":
                    continue
                cat_pr = cat_progress_map.get(category_id)
                cat_is_submitted = bool(cat_pr.is_submitted) if cat_pr else False
                questions = await q_service.list_category_questions_for_user(db, category_id=category_id)
                questions_out: list[dict[str, Any]] = []
                for q in questions:
                    qid = int(q["question_id"])
                    resp_obj = resp_by_qid.get(qid)
                    if resp_obj is None:
                        answer_state = "empty"
                        answer = None
                    else:
                        answer = resp_obj.answer
                        answer_state = "submitted" if cat_is_submitted else "draft"
                    questions_out.append(
                        {
                            **q,
                            "answer": answer,
                            "answer_state": answer_state,
                        }
                    )
                categories_out.append(
                    {
                        "category_id": category_id,
                        "display_name": getattr(cat, "display_name", None),
                        "category_key": getattr(cat, "category_key", None),
                        "category_of": cat_of,
                        "questions": questions_out,
                    }
                )
            assessments_out.append(
                {
                    "assessment_instance_id": instance.assessment_instance_id,
                    "package_id": instance.package_id,
                    "status": instance.status,
                    "categories": categories_out,
                }
            )

        return {
            "consultation_id": booking.consultation_id,
            "user_id": user.user_id,
            "engagement_id": engagement.engagement_id,
            "assessments": assessments_out,
        }
