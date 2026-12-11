"""Engagements repository.

Only database queries live here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
import re
from typing import Any

from sqlalchemy import String, and_, false, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from common.listing import apply_sort, ilike_pattern
from db.column_types import STATUS_ENGAGEMENT
from modules.engagements.blood_booking_enums import BloodBookingRelation, BloodBookingStatus
from modules.engagements.blood_bookings_repository import BloodBookingsRepository, current_blood_booking_subquery
from modules.engagements.models import (
    Engagement,
    EngagementNotification,
    EngagementParticipant,
    EngagementSlotInfo,
    EngagementType,
    OnboardingAssistantAssignment,
    ParticipantBloodBooking,
)
from modules.engagements.participant_list_filters import ParticipantListFilters
from modules.experts.models import ConsultationBooking
from modules.engagements.slot_detail_dates import (
    consultation_dates_include,
    engagement_collection_date_matches,
)
from modules.organizations.models import Organization
from modules.engagement_notifications.service_config import (
    NotificationServiceConfigItem,
    merge_notification_service_configs,
    normalize_notification_services,
)


@dataclass(frozen=True)
class ConsultationRemainderParticipant:
    user_id: int
    engagement_id: int
    service_configs: tuple[NotificationServiceConfigItem, ...]
    want: bool
    consultation_date: date
    consultation_slot: str | None
    consultation_cabin: str | None
    expert_type: str
    slot_detail: dict | None

    @property
    def service_keys(self) -> list[str]:
        return [cfg.service_key for cfg in self.service_configs]


@dataclass(frozen=True)
class PretestReminderParticipant:
    user_id: int
    engagement_id: int
    service_configs: tuple[NotificationServiceConfigItem, ...]
    engagement_date: date
    slot_start_time: time | None
    blood_collection_cabin: str | None = None
    booked_by_user_id: int | None = None

    @property
    def service_keys(self) -> list[str]:
        return [cfg.service_key for cfg in self.service_configs]


class EngagementsRepository:
    def __init__(self) -> None:
        self._blood_bookings = BloodBookingsRepository()

    """Engagement database queries."""

    _ENGAGEMENT_SORT_COLUMNS = {
        "engagement_id": Engagement.engagement_id,
        "engagement_name": Engagement.engagement_name,
        "engagement_code": Engagement.engagement_code,
        "engagement_type": Engagement.engagement_type,
        "city": Engagement.city,
        "status": Engagement.status,
        "start_date": Engagement.start_date,
        "end_date": Engagement.end_date,
    }

    def _apply_engagement_list_filters(
        self,
        query,
        *,
        organization_id: int | None = None,
        camp_no: int | None = None,
        statuses: list[str] | None = None,
        city: str | None = None,
        on_date=None,
        search: str | None = None,
        engagement_type: str | None = None,
        audience: str | None = None,
    ):
        if organization_id is not None:
            query = query.where(Engagement.organization_id == organization_id)
        if audience == "b2b":
            query = query.where(Engagement.organization_id.isnot(None))
        elif audience == "b2c":
            query = query.where(Engagement.organization_id.is_(None))
        if camp_no is not None:
            query = query.where(Engagement.camp_no == camp_no)
        if statuses:
            query = query.where(Engagement.status.in_(statuses))
        if city is not None and city.strip():
            query = query.where(func.lower(func.trim(Engagement.city)) == city.strip().lower())
        if on_date is not None:
            query = query.where(Engagement.start_date <= on_date).where(Engagement.end_date >= on_date)
        if engagement_type is not None and engagement_type.strip():
            et_val = engagement_type.strip()
            if et_val.isdigit():
                query = query.where(Engagement.engagement_type == int(et_val))
            else:
                query = query.where(
                    Engagement.engagement_type.in_(
                        select(EngagementType.id).where(
                            func.lower(EngagementType.code) == et_val.lower()
                        )
                    )
                )
        if search is not None and search.strip():
            pattern = ilike_pattern(search)
            query = query.where(
                or_(
                    Engagement.engagement_name.ilike(pattern),
                    Engagement.engagement_code.ilike(pattern),
                    Engagement.city.ilike(pattern),
                )
            )
        return query

    async def get_engagement_by_code(self, db: AsyncSession, engagement_code: str) -> Engagement | None:
        result = await db.execute(select(Engagement).where(Engagement.engagement_code == engagement_code))
        return result.scalar_one_or_none()

    async def list_occupied_slots_by_engagement_id(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[tuple]:
        """Return occupied slots for one engagement.

        Each row is (engagement_date, slot_start_time).
        """

        curr_pbb = current_blood_booking_subquery()
        query = (
            select(curr_pbb.c.collection_date, curr_pbb.c.collection_time)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == curr_pbb.c.engagement_participant_id,
            )
            .where(EngagementParticipant.engagement_id == engagement_id)
            .where(curr_pbb.c.collection_date.isnot(None))
            .order_by(curr_pbb.c.collection_date.asc(), curr_pbb.c.collection_time.asc())
        )
        result = await db.execute(query)
        return list(result.all())

    async def list_occupied_slots_for_active_b2c_engagements(self, db: AsyncSession) -> list[tuple]:
        """Return occupied slots for all running B2C engagements.

        B2C engagements are engagements that do not belong to an organization.
        Each row is (engagement_date, slot_start_time).
        """

        curr_pbb = current_blood_booking_subquery()
        query = (
            select(curr_pbb.c.collection_date, curr_pbb.c.collection_time)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == curr_pbb.c.engagement_participant_id,
            )
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .where(Engagement.status == "running")
            .where(Engagement.organization_id.is_(None))
            .where(curr_pbb.c.collection_date.isnot(None))
            .order_by(curr_pbb.c.collection_date.asc(), curr_pbb.c.collection_time.asc())
        )
        result = await db.execute(query)
        return list(result.all())

    async def get_engagement_by_id(self, db: AsyncSession, engagement_id: int) -> Engagement | None:
        result = await db.execute(select(Engagement).where(Engagement.engagement_id == engagement_id))
        return result.scalar_one_or_none()

    async def get_engagement_with_org_by_code(self, db: AsyncSession, engagement_code: str):
        query = (
            select(
                Engagement,
                Organization.name.label("organization_name"),
                Organization.logo.label("organization_logo_url"),
                EngagementType.code.label("engagement_type_code"),
            )
            .outerjoin(Organization, Engagement.organization_id == Organization.organization_id)
            .outerjoin(EngagementType, Engagement.engagement_type == EngagementType.id)
            .where(Engagement.engagement_code == engagement_code)
        )
        result = await db.execute(query)
        return result.one_or_none()

    async def count_engagements(
        self,
        db: AsyncSession,
        *,
        organization_id: int | None = None,
        camp_no: int | None = None,
        statuses: list[str] | None = None,
        city: str | None = None,
        on_date=None,
        search: str | None = None,
        engagement_type: str | None = None,
        audience: str | None = None,
    ) -> int:
        query = select(func.count()).select_from(Engagement)
        query = self._apply_engagement_list_filters(
            query,
            organization_id=organization_id,
            camp_no=camp_no,
            statuses=statuses,
            city=city,
            on_date=on_date,
            search=search,
            engagement_type=engagement_type,
            audience=audience,
        )

        result = await db.execute(query)
        return int(result.scalar_one())

    async def count_engagements_with_null_organization(self, db: AsyncSession) -> int:
        query = (
            select(func.count())
            .select_from(Engagement)
            .where(Engagement.organization_id.is_(None))
        )
        result = await db.execute(query)
        return int(result.scalar_one())

    async def list_engagements(
        self,
        db: AsyncSession,
        *,
        page: int,
        limit: int,
        organization_id: int | None = None,
        camp_no: int | None = None,
        statuses: list[str] | None = None,
        city: str | None = None,
        on_date=None,
        search: str | None = None,
        engagement_type: str | None = None,
        audience: str | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> list[Engagement]:
        offset = (page - 1) * limit
        query = select(Engagement)
        query = self._apply_engagement_list_filters(
            query,
            organization_id=organization_id,
            camp_no=camp_no,
            statuses=statuses,
            city=city,
            on_date=on_date,
            search=search,
            engagement_type=engagement_type,
            audience=audience,
        )
        query = apply_sort(
            query,
            sort_by=sort_by,
            sort_dir=sort_dir,
            columns=self._ENGAGEMENT_SORT_COLUMNS,
            default_column=Engagement.engagement_id,
        )
        query = query.offset(offset).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_engagements_for_filters(
        self,
        db: AsyncSession,
        *,
        limit: int,
        organization_id: int | None = None,
        camp_no: int | None = None,
        statuses: list[str] | None = None,
        city: str | None = None,
        on_date=None,
        search: str | None = None,
        engagement_type: str | None = None,
        audience: str | None = None,
        sort_by: str | None = None,
        sort_dir: str | None = None,
    ) -> list[Engagement]:
        """List engagements matching filters without pagination (hard-capped)."""
        query = select(Engagement)
        query = self._apply_engagement_list_filters(
            query,
            organization_id=organization_id,
            camp_no=camp_no,
            statuses=statuses,
            city=city,
            on_date=on_date,
            search=search,
            engagement_type=engagement_type,
            audience=audience,
        )
        query = apply_sort(
            query,
            sort_by=sort_by,
            sort_dir=sort_dir,
            columns=self._ENGAGEMENT_SORT_COLUMNS,
            default_column=Engagement.engagement_id,
        )
        query = query.limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_distinct_engagement_types_and_cities(self, db: AsyncSession) -> tuple[list[str], list[str]]:
        type_result = await db.execute(
            select(func.distinct(EngagementType.code))
            .select_from(Engagement)
            .join(EngagementType, EngagementType.id == Engagement.engagement_type)
            .where(Engagement.engagement_type.isnot(None))
            .order_by(EngagementType.code.asc())
        )
        city_result = await db.execute(
            select(func.distinct(func.trim(Engagement.city)))
            .where(Engagement.city.isnot(None))
            .where(func.trim(Engagement.city) != "")
            .order_by(func.trim(Engagement.city).asc())
        )
        types = [str(v) for v in type_result.scalars().all() if v]
        cities = [str(v) for v in city_result.scalars().all() if v]
        return types, cities

    async def create_engagement(self, db: AsyncSession, engagement: Engagement) -> Engagement:
        db.add(engagement)
        await db.flush()
        return engagement

    async def update_engagement(self, db: AsyncSession, engagement: Engagement) -> Engagement:
        db.add(engagement)
        await db.flush()
        return engagement

    async def create_participant(self, db: AsyncSession, slot: EngagementParticipant) -> EngagementParticipant:
        db.add(slot)
        await db.flush()
        return slot

    async def count_cabin_slot_participants(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        blood_collection_cabin: str,
        engagement_date: date,
        slot_start_time: time,
        slot_detail_id: int | None = None,
        exclude_engagement_participant_id: int | None = None,
    ) -> int:
        return await self._blood_bookings.count_cabin_slot_participants(
            db,
            engagement_id=engagement_id,
            blood_collection_cabin=blood_collection_cabin,
            engagement_date=engagement_date,
            slot_start_time=slot_start_time,
            slot_detail_id=slot_detail_id,
            exclude_engagement_participant_id=exclude_engagement_participant_id,
        )

    async def list_cabin_slot_occupancy(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        slot_detail_id: int | None = None,
    ) -> list[tuple]:
        return await self._blood_bookings.list_cabin_slot_occupancy(
            db,
            engagement_id=engagement_id,
            slot_detail_id=slot_detail_id,
        )

    async def update_participant(self, db: AsyncSession, participant: EngagementParticipant) -> EngagementParticipant:
        db.add(participant)
        await db.flush()
        return participant

    async def has_participant_for_user_engagement(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
    ) -> bool:
        result = await db.execute(
            select(EngagementParticipant.engagement_participant_id)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id == engagement_id)
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def user_has_prior_engagement_participation(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        exclude_engagement_id: int,
    ) -> bool:
        result = await db.execute(
            select(EngagementParticipant.engagement_participant_id)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id != exclude_engagement_id)
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def get_participant_for_user_engagement(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
    ) -> EngagementParticipant | None:
        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id == engagement_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_participant_for_user_camp_no(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        camp_no: int,
        exclude_engagement_id: int | None = None,
    ) -> EngagementParticipant | None:
        query = (
            select(EngagementParticipant)
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .where(EngagementParticipant.user_id == user_id)
            .where(Engagement.camp_no == camp_no)
        )
        if exclude_engagement_id is not None:
            query = query.where(EngagementParticipant.engagement_id != exclude_engagement_id)
        result = await db.execute(
            query.order_by(EngagementParticipant.engagement_participant_id.desc()).limit(1)
        )
        return result.scalar_one_or_none()

    async def get_participant_by_booking_id(
        self,
        db: AsyncSession,
        *,
        booking_id: str,
    ) -> EngagementParticipant | None:
        pbb = await self._blood_bookings.get_by_booking_id(db, booking_id=booking_id)
        if pbb is None:
            return None
        result = await db.execute(
            select(EngagementParticipant).where(
                EngagementParticipant.engagement_participant_id == pbb.engagement_participant_id
            )
        )
        return result.scalar_one_or_none()

    async def update_participant_barcode(
        self,
        db: AsyncSession,
        *,
        engagement_participant_id: int,
        barcode: str,
        redraw: bool = False,
    ) -> ParticipantBloodBooking:
        """Persist tube barcode on the current (or new redraw) collection row."""
        if redraw:
            return await self._blood_bookings.insert_redraw(
                db,
                engagement_participant_id=engagement_participant_id,
                barcode=barcode,
            )
        row = await self._blood_bookings.get_or_create_current_collection(
            db, engagement_participant_id=engagement_participant_id
        )
        row.barcode = barcode
        db.add(row)
        await db.flush()
        return row

    async def update_participant_healthians_booking(
        self,
        db: AsyncSession,
        *,
        engagement_participant_id: int,
        barcode: str,
        booking_id: str,
        engagement_date: date | None = None,
        slot_start_time: time | None = None,
        collected_at: datetime | None = None,
    ) -> None:
        row = await self._blood_bookings.get_or_create_current_collection(
            db, engagement_participant_id=engagement_participant_id
        )
        row.barcode = barcode
        row.booking_id = booking_id
        if engagement_date is not None:
            row.collection_date = engagement_date
        if slot_start_time is not None:
            row.collection_time = slot_start_time
        if collected_at is not None:
            row.collected_at = collected_at
        db.add(row)
        await db.flush()

    async def clear_participant_healthians_booking(
        self,
        db: AsyncSession,
        *,
        engagement_participant_id: int,
    ) -> None:
        current = await self._blood_bookings.get_current_collection(
            db, engagement_participant_id=engagement_participant_id
        )
        if current is None:
            return
        await self._blood_bookings.clear_healthians_booking_on_row(db, row=current)

    async def clear_participant_orange_booking(
        self,
        db: AsyncSession,
        *,
        engagement_participant_id: int,
    ) -> None:
        current = await self._blood_bookings.get_current_collection(
            db, engagement_participant_id=engagement_participant_id
        )
        if current is None:
            return
        await self._blood_bookings.clear_orange_booking_on_row(db, row=current)

    async def clear_participant_redcliffe_booking(
        self,
        db: AsyncSession,
        *,
        engagement_participant_id: int,
    ) -> None:
        current = await self._blood_bookings.get_current_collection(
            db, engagement_participant_id=engagement_participant_id
        )
        if current is None:
            return
        await self._blood_bookings.clear_redcliffe_booking_on_row(db, row=current)

    async def list_enrolled_user_ids_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        user_ids: list[int],
    ) -> set[int]:
        ids = list({int(uid) for uid in user_ids if uid})
        if not ids:
            return set()
        result = await db.execute(
            select(EngagementParticipant.user_id)
            .where(EngagementParticipant.engagement_id == engagement_id)
            .where(EngagementParticipant.user_id.in_(ids))
        )
        return {int(row) for row in result.scalars().all()}

    async def get_participants_map_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        user_ids: list[int],
    ) -> dict[int, EngagementParticipant]:
        ids = list({int(uid) for uid in user_ids if uid})
        if not ids:
            return {}
        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.engagement_id == engagement_id)
            .where(EngagementParticipant.user_id.in_(ids))
            .order_by(EngagementParticipant.engagement_participant_id.desc())
        )
        out: dict[int, EngagementParticipant] = {}
        for row in result.scalars().all():
            uid = int(row.user_id)
            if uid not in out:
                out[uid] = row
        return out

    async def list_unpaid_participants_booked_by(
        self,
        db: AsyncSession,
        *,
        booker_user_id: int,
    ) -> list[EngagementParticipant]:
        result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.booked_by_user_id == booker_user_id)
            .where(EngagementParticipant.paid.is_(False))
            .order_by(EngagementParticipant.engagement_participant_id.asc())
        )
        return list(result.scalars().all())

    async def delete_participants_for_user_engagement(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        engagement_id: int,
    ) -> int:
        from sqlalchemy import delete as sql_delete

        result = await db.execute(
            sql_delete(EngagementParticipant)
            .where(EngagementParticipant.user_id == user_id)
            .where(EngagementParticipant.engagement_id == engagement_id)
        )
        return int(result.rowcount or 0)

    async def count_distinct_participants_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        participant_department_slugs: set[str] | None = None,
        filters: ParticipantListFilters | None = None,
    ) -> int:
        ranked_rows = self._participant_ranked_subquery(
            engagement_id=engagement_id,
            participant_department_slugs=participant_department_slugs,
            filters=filters,
        )
        query = select(func.count()).select_from(ranked_rows).where(ranked_rows.c.rn == 1)
        result = await db.execute(query)
        return int(result.scalar_one() or 0)

    def _participant_ranked_subquery(
        self,
        *,
        engagement_id: int,
        participant_department_slugs: set[str] | None = None,
        filters: ParticipantListFilters | None = None,
    ):
        from modules.users.models import User

        curr_pbb = current_blood_booking_subquery()

        participant_filters = [EngagementParticipant.engagement_id == engagement_id]
        if participant_department_slugs is not None:
            if not participant_department_slugs:
                participant_filters.append(false())
            else:
                participant_filters.append(
                    EngagementParticipant.participant_department.in_(participant_department_slugs)
                )

        if filters is not None:
            if filters.department:
                participant_filters.append(
                    EngagementParticipant.participant_department == filters.department
                )
            if filters.engagement_date is not None:
                participant_filters.append(
                    curr_pbb.c.collection_date == filters.engagement_date
                )
            if filters.booking_date_user_ids is not None:
                if not filters.booking_date_user_ids:
                    participant_filters.append(false())
                else:
                    participant_filters.append(
                        EngagementParticipant.user_id.in_(filters.booking_date_user_ids)
                    )
            if filters.has_booking_id is True:
                participant_filters.append(
                    curr_pbb.c.booking_id.isnot(None),
                    func.trim(curr_pbb.c.booking_id) != "",
                )
            elif filters.has_booking_id is False:
                participant_filters.append(
                    or_(
                        curr_pbb.c.booking_id.is_(None),
                        func.trim(curr_pbb.c.booking_id) == "",
                    )
                )
            if filters.reports_ready is not None:
                from core.config import settings
                from modules.reports.models import IndividualHealthReport

                # Blood and Bio AI URLs may live on different rows for the same user+engagement.
                blood_base = (settings.BLOOD_REPORTS_BASE_URL or "").strip().rstrip("/")
                blood_url_archived = (
                    ParticipantBloodBooking.diagnostic_report_url.isnot(None),
                    func.trim(ParticipantBloodBooking.diagnostic_report_url) != "",
                    ParticipantBloodBooking.diagnostic_report_url.op("~")(
                        f"^{re.escape(blood_base)}/[A-Za-z0-9]{{16}}\\.pdf$"
                    )
                    if blood_base
                    else false(),
                )
                bio_ai_report_ready = (
                    select(IndividualHealthReport.report_id)
                    .where(
                        IndividualHealthReport.user_id == EngagementParticipant.user_id,
                        IndividualHealthReport.engagement_id
                        == EngagementParticipant.engagement_id,
                        IndividualHealthReport.report_url.isnot(None),
                        func.trim(IndividualHealthReport.report_url) != "",
                    )
                    .exists()
                )
                blood_report_ready = (
                    select(ParticipantBloodBooking.id)
                    .where(
                        ParticipantBloodBooking.engagement_participant_id
                        == EngagementParticipant.engagement_participant_id,
                        ParticipantBloodBooking.status == BloodBookingStatus.active.value,
                        *blood_url_archived,
                    )
                    .exists()
                )
                if filters.reports_ready == "bio_ai":
                    participant_filters.append(bio_ai_report_ready)
                elif filters.reports_ready == "blood":
                    participant_filters.append(blood_report_ready)
                elif filters.reports_ready == "both":
                    participant_filters.append(bio_ai_report_ready)
                    participant_filters.append(blood_report_ready)
                elif filters.reports_ready == "missing":
                    # Missing at least one report URL (not both ready).
                    participant_filters.append(
                        or_(~bio_ai_report_ready, ~blood_report_ready)
                    )
            for expert_type, want_filter in filters.consultation_filters.items():
                consultation_exists = (
                    select(ConsultationBooking.consultation_id)
                    .where(
                        ConsultationBooking.engagement_participant_id
                        == EngagementParticipant.engagement_participant_id,
                        ConsultationBooking.expert_type == expert_type,
                        ConsultationBooking.want.is_(want_filter == "yes"),
                    )
                    .exists()
                )
                participant_filters.append(consultation_exists)

        user_filters = []
        if filters is not None and filters.search:
            pattern = ilike_pattern(filters.search)
            user_filters.append(
                or_(
                    User.first_name.ilike(pattern),
                    User.last_name.ilike(pattern),
                    User.email.ilike(pattern),
                    User.phone.ilike(pattern),
                    curr_pbb.c.booking_id.ilike(pattern),
                )
            )

        return (
            select(
                EngagementParticipant.engagement_participant_id,
                EngagementParticipant.engagement_id,
                User.user_id,
                User.first_name,
                User.last_name,
                User.phone,
                User.email,
                User.age,
                User.address,
                User.pin_code,
                User.city,
                User.state,
                User.country,
                User.status,
                curr_pbb.c.collection_time.label("slot_start_time"),
                curr_pbb.c.collection_date.label("engagement_date"),
                curr_pbb.c.collection_cabin.label("blood_collection_cabin"),
                EngagementParticipant.participants_employee_id,
                EngagementParticipant.participant_department,
                EngagementParticipant.participant_blood_group,
                EngagementParticipant.consultation_booking_ids,
                User.metsights_profile_id,
                curr_pbb.c.barcode,
                curr_pbb.c.booking_id,
                curr_pbb.c.collection_time_slot_id.label("blood_collection_time_slot_id"),
                EngagementParticipant.booked_by_user_id,
                EngagementParticipant.paid,
                EngagementParticipant.booker_message,
                EngagementParticipant.booker_relation,
                func.row_number()
                .over(
                    partition_by=EngagementParticipant.user_id,
                    order_by=EngagementParticipant.engagement_participant_id.desc(),
                )
                .label("rn"),
            )
            .select_from(EngagementParticipant)
            .outerjoin(
                curr_pbb,
                curr_pbb.c.engagement_participant_id == EngagementParticipant.engagement_participant_id,
            )
            .join(User, User.user_id == EngagementParticipant.user_id)
            .where(*participant_filters, *user_filters)
        ).subquery()

    async def list_distinct_engagement_dates_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[str]:
        curr_pbb = current_blood_booking_subquery()
        result = await db.execute(
            select(curr_pbb.c.collection_date)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == curr_pbb.c.engagement_participant_id,
            )
            .where(
                EngagementParticipant.engagement_id == engagement_id,
                curr_pbb.c.collection_date.isnot(None),
            )
            .distinct()
            .order_by(curr_pbb.c.collection_date.desc())
        )
        return [row[0].isoformat() for row in result.all() if row[0] is not None]

    async def list_distinct_participant_departments_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[str]:
        result = await db.execute(
            select(func.distinct(EngagementParticipant.participant_department))
            .where(
                EngagementParticipant.engagement_id == engagement_id,
                EngagementParticipant.participant_department.isnot(None),
                func.trim(EngagementParticipant.participant_department) != "",
            )
            .order_by(EngagementParticipant.participant_department.asc())
        )
        return [str(row[0]).strip() for row in result.all() if row[0] is not None and str(row[0]).strip()]

    async def list_all_participants_by_engagement_id(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        filters: ParticipantListFilters | None = None,
    ) -> list[tuple]:
        ranked_rows = self._participant_ranked_subquery(
            engagement_id=engagement_id,
            filters=filters,
        )
        query = (
            select(
                ranked_rows.c.engagement_participant_id,
                ranked_rows.c.engagement_id,
                ranked_rows.c.user_id,
                ranked_rows.c.first_name,
                ranked_rows.c.last_name,
                ranked_rows.c.phone,
                ranked_rows.c.email,
                ranked_rows.c.age,
                ranked_rows.c.address,
                ranked_rows.c.pin_code,
                ranked_rows.c.city,
                ranked_rows.c.state,
                ranked_rows.c.country,
                ranked_rows.c.status,
                ranked_rows.c.slot_start_time,
                ranked_rows.c.engagement_date,
                ranked_rows.c.blood_collection_cabin,
                ranked_rows.c.participants_employee_id,
                ranked_rows.c.participant_department,
                ranked_rows.c.participant_blood_group,
                ranked_rows.c.consultation_booking_ids,
                ranked_rows.c.metsights_profile_id,
                ranked_rows.c.barcode,
                ranked_rows.c.booking_id,
                ranked_rows.c.blood_collection_time_slot_id,
                ranked_rows.c.booked_by_user_id,
                ranked_rows.c.paid,
                ranked_rows.c.booker_message,
                ranked_rows.c.booker_relation,
            )
            .where(ranked_rows.c.rn == 1)
            .order_by(ranked_rows.c.engagement_participant_id.desc())
        )
        result = await db.execute(query)
        return list(result.all())

    async def list_participant_user_ids_by_engagement_id(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        filters: ParticipantListFilters | None = None,
    ) -> list[int]:
        ranked_rows = self._participant_ranked_subquery(
            engagement_id=engagement_id,
            filters=filters,
        )
        query = (
            select(ranked_rows.c.user_id)
            .where(ranked_rows.c.rn == 1)
            .order_by(ranked_rows.c.user_id.asc())
        )
        result = await db.execute(query)
        return [int(user_id) for user_id in result.scalars().all()]

    async def count_distinct_participants_by_engagement_ids(
        self,
        db: AsyncSession,
        *,
        engagement_ids: list[int],
    ) -> dict[int, int]:
        if not engagement_ids:
            return {}

        result = await db.execute(
            select(
                EngagementParticipant.engagement_id,
                func.count(func.distinct(EngagementParticipant.user_id)),
            )
            .where(EngagementParticipant.engagement_id.in_(engagement_ids))
            .group_by(EngagementParticipant.engagement_id)
        )
        counts = {int(row[0]): int(row[1]) for row in result.all()}
        return {eid: counts.get(eid, 0) for eid in engagement_ids}

    async def list_distinct_participant_ids_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[int]:
        """Return distinct user_ids of participants enrolled in an engagement.

        Pulls from ``engagement_participants`` — same source of truth used by
        other participant lookups in this repo.
        """

        result = await db.execute(
            select(EngagementParticipant.user_id)
            .distinct()
            .where(EngagementParticipant.engagement_id == engagement_id)
            .order_by(EngagementParticipant.user_id.asc())
        )
        return [int(v) for v in result.scalars().all()]

    async def add_onboarding_assistant(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        partner_id: int,
    ) -> OnboardingAssistantAssignment:
        """Assign a phlebo partner as onboarding assistant to an engagement.

        The unique constraint prevents duplicate assignments.
        """
        assignment = OnboardingAssistantAssignment(
            engagement_id=engagement_id,
            partner_id=partner_id,
        )
        db.add(assignment)
        await db.flush()
        return assignment

    async def remove_onboarding_assistant(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        partner_id: int,
    ) -> bool:
        """Remove an onboarding assistant partner from an engagement.

        Returns True if an assignment was deleted, False if not found.
        """
        query = select(OnboardingAssistantAssignment).where(
            OnboardingAssistantAssignment.engagement_id == engagement_id,
            OnboardingAssistantAssignment.partner_id == partner_id,
        )
        result = await db.execute(query)
        assignment = result.scalar_one_or_none()

        if assignment is None:
            return False

        await db.delete(assignment)
        await db.flush()
        return True

    async def list_onboarding_assistants(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[OnboardingAssistantAssignment]:
        """Get all onboarding assistants assigned to an engagement."""
        query = select(OnboardingAssistantAssignment).where(
            OnboardingAssistantAssignment.engagement_id == engagement_id
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def get_onboarding_assistant_assignment(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        partner_id: int | None = None,
        employee_id: int | None = None,
    ) -> OnboardingAssistantAssignment | None:
        """Check if a specific partner or employee is assigned to an engagement."""
        if partner_id is None and employee_id is None:
            raise ValueError("partner_id or employee_id is required")
        query = select(OnboardingAssistantAssignment).where(
            OnboardingAssistantAssignment.engagement_id == engagement_id
        )
        if partner_id is not None:
            query = query.where(OnboardingAssistantAssignment.partner_id == partner_id)
        if employee_id is not None:
            query = query.where(OnboardingAssistantAssignment.employee_id == employee_id)
        result = await db.execute(query)
        return result.scalar_one_or_none()

    async def list_running_engagements(self, db: AsyncSession) -> list[Engagement]:
        """List all running engagements."""
        query = (
            select(Engagement)
            .where(Engagement.status == "running")
            .order_by(Engagement.start_date.desc(), Engagement.engagement_id.desc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_scheduled_or_running_engagements(self, db: AsyncSession) -> list[Engagement]:
        """List engagements with status scheduled or running."""
        query = (
            select(Engagement)
            .where(self._scheduled_or_running_engagement_status_filter())
            .order_by(Engagement.start_date.desc(), Engagement.engagement_id.desc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_running_engagements_for_assigned_partner(
        self,
        db: AsyncSession,
        *,
        partner_id: int,
    ) -> list[Engagement]:
        """List running engagements where the partner is assigned as onboarding assistant."""
        query = (
            select(Engagement)
            .join(
                OnboardingAssistantAssignment,
                OnboardingAssistantAssignment.engagement_id == Engagement.engagement_id,
            )
            .where(
                OnboardingAssistantAssignment.partner_id == partner_id,
                Engagement.status == "running",
            )
            .order_by(Engagement.start_date.desc(), Engagement.engagement_id.desc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_running_engagements_for_assigned_employee(
        self,
        db: AsyncSession,
        *,
        employee_id: int,
    ) -> list[Engagement]:
        """List running engagements where the employee is assigned as onboarding assistant."""
        query = (
            select(Engagement)
            .join(
                OnboardingAssistantAssignment,
                OnboardingAssistantAssignment.engagement_id == Engagement.engagement_id,
            )
            .where(
                OnboardingAssistantAssignment.employee_id == employee_id,
                Engagement.status == "running",
            )
            .order_by(Engagement.start_date.desc(), Engagement.engagement_id.desc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_engagements_for_assigned_org_contact_person(
        self,
        db: AsyncSession,
        *,
        contact_id: int | None = None,
        employee_id: int | None = None,
        user_id: int | None = None,
        allowed_cities: list[str] | None = None,
    ) -> list[Engagement]:
        """List engagements for orgs where contact JSON contains contact_id (partner_id)."""
        from modules.organizations.models import Organization
        from modules.organizations.repository import OrganizationsRepository

        _ = user_id  # Legacy alias
        resolved_id = contact_id if contact_id is not None else employee_id
        if resolved_id is None:
            return []
        query = (
            select(Engagement)
            .join(
                Organization,
                Organization.organization_id == Engagement.organization_id,
            )
            .where(
                OrganizationsRepository._contact_person_user_ids_contains_user(resolved_id),
            )
            .order_by(Engagement.start_date.desc(), Engagement.engagement_id.desc())
        )
        if allowed_cities is not None:
            normalized_cities = [city.strip() for city in allowed_cities if city and city.strip()]
            if normalized_cities:
                query = query.where(
                    func.lower(func.trim(Engagement.city)).in_(
                        [city.casefold() for city in normalized_cities]
                    )
                )
            else:
                return []
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_onboarding_assistant_assignments(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[OnboardingAssistantAssignment]:
        """Get all onboarding assistant assignments for an engagement."""
        query = (
            select(OnboardingAssistantAssignment)
            .where(OnboardingAssistantAssignment.engagement_id == engagement_id)
            .order_by(OnboardingAssistantAssignment.onboarding_assistant_id.asc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_onboarding_assistant_partner_contacts(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        roles: frozenset[str] | None = None,
    ) -> list[dict]:
        """Return partner contact dicts for assistants assigned to an engagement.

        When roles is omitted, all assigned partners are returned.
        """
        from modules.partners.models import Partner

        query = (
            select(Partner)
            .join(
                OnboardingAssistantAssignment,
                OnboardingAssistantAssignment.partner_id == Partner.partner_id,
            )
            .where(OnboardingAssistantAssignment.engagement_id == engagement_id)
        )
        if roles is not None:
            query = query.where(Partner.role.in_(roles))
        query = query.order_by(Partner.partner_id.asc())
        result = await db.execute(query)
        contacts: list[dict] = []
        for partner in result.scalars().all():
            name = (partner.name or "").strip()
            parts = name.split(None, 1)
            first_name = parts[0] if parts else ""
            last_name = parts[1] if len(parts) > 1 else ""
            contacts.append(
                {
                    "kind": "partner",
                    "partner_id": int(partner.partner_id),
                    "employee_id": None,
                    "name": name,
                    "first_name": first_name,
                    "last_name": last_name,
                    "phone": partner.phone,
                    "email": partner.email,
                    "role": partner.role,
                    "status": partner.status,
                }
            )
        return contacts

    async def list_onboarding_assistant_employee_contacts(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[dict]:
        """List assigned staff-employee contacts for an engagement."""
        from modules.employee.models import Employee

        query = (
            select(Employee)
            .join(
                OnboardingAssistantAssignment,
                OnboardingAssistantAssignment.employee_id == Employee.employee_id,
            )
            .where(OnboardingAssistantAssignment.engagement_id == engagement_id)
            .order_by(Employee.employee_id.asc())
        )
        result = await db.execute(query)
        contacts: list[dict] = []
        for emp in result.scalars().all():
            name = (emp.name or "").strip()
            parts = name.split(None, 1)
            first_name = parts[0] if parts else ""
            last_name = parts[1] if len(parts) > 1 else ""
            role = emp.role.value if hasattr(emp.role, "value") else str(emp.role)
            contacts.append(
                {
                    "kind": "employee",
                    "partner_id": None,
                    "employee_id": int(emp.employee_id),
                    "name": name,
                    "first_name": first_name,
                    "last_name": last_name,
                    "phone": emp.phone,
                    "email": emp.email,
                    "role": role,
                    "status": emp.status,
                }
            )
        return contacts

    async def list_onboarding_assistant_assignee_rows(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[dict]:
        """Mixed assigned list for admin UI (partners + employees)."""
        partners = await self.list_onboarding_assistant_partner_contacts(
            db, engagement_id=engagement_id
        )
        employees = await self.list_onboarding_assistant_employee_contacts(
            db, engagement_id=engagement_id
        )
        return partners + employees

    async def list_onboarding_assistant_notify_contacts(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        partner_roles: frozenset[str] | None = None,
        include_employees: bool = False,
    ) -> list[dict]:
        """Contacts for notification dispatch."""
        contacts = await self.list_onboarding_assistant_partner_contacts(
            db, engagement_id=engagement_id, roles=partner_roles
        )
        if include_employees:
            contacts = contacts + await self.list_onboarding_assistant_employee_contacts(
                db, engagement_id=engagement_id
            )
        return contacts

    async def list_onboarding_assistant_user_ids(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        roles: frozenset | None = None,
    ) -> list[int]:
        """Deprecated: assistants are partners. Prefer list_onboarding_assistant_partner_contacts."""
        _ = db, engagement_id, roles
        return []

    async def create_onboarding_assistant_assignment(
        self,
        db: AsyncSession,
        assignment: OnboardingAssistantAssignment,
    ) -> OnboardingAssistantAssignment:
        """Create a new onboarding assistant assignment."""
        db.add(assignment)
        await db.flush()
        return assignment

    async def delete_onboarding_assistant_assignment(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        partner_id: int | None = None,
        employee_id: int | None = None,
    ) -> int:
        """Delete an onboarding assistant assignment.

        Returns the number of rows deleted (0 or 1).
        """
        from sqlalchemy import delete as sql_delete

        if partner_id is None and employee_id is None:
            raise ValueError("partner_id or employee_id is required")

        query = sql_delete(OnboardingAssistantAssignment).where(
            OnboardingAssistantAssignment.engagement_id == engagement_id
        )
        if partner_id is not None:
            query = query.where(OnboardingAssistantAssignment.partner_id == partner_id)
        if employee_id is not None:
            query = query.where(OnboardingAssistantAssignment.employee_id == employee_id)
        result = await db.execute(query)
        return int(result.rowcount or 0)

    async def count_participants_by_engagement_code(
        self,
        db: AsyncSession,
        *,
        engagement_code: str,
        engagement_id: int,
    ) -> int:
        """Count distinct users enrolled for a specific engagement."""

        _ = engagement_code
        return await self.count_distinct_participants_for_engagement(db, engagement_id=engagement_id)

    async def list_participants_by_engagement_id(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        page: int,
        limit: int,
        participant_department_slugs: set[str] | None = None,
        filters: ParticipantListFilters | None = None,
    ) -> list[tuple]:
        """Fetch participant enrollment rows for a specific engagement."""
        if participant_department_slugs is not None and not participant_department_slugs:
            return []

        offset = (page - 1) * limit
        ranked_rows = self._participant_ranked_subquery(
            engagement_id=engagement_id,
            participant_department_slugs=participant_department_slugs,
            filters=filters,
        )

        query = (
            select(
                ranked_rows.c.engagement_participant_id,
                ranked_rows.c.engagement_id,
                ranked_rows.c.user_id,
                ranked_rows.c.first_name,
                ranked_rows.c.last_name,
                ranked_rows.c.phone,
                ranked_rows.c.email,
                ranked_rows.c.age,
                ranked_rows.c.address,
                ranked_rows.c.pin_code,
                ranked_rows.c.city,
                ranked_rows.c.state,
                ranked_rows.c.country,
                ranked_rows.c.status,
                ranked_rows.c.slot_start_time,
                ranked_rows.c.engagement_date,
                ranked_rows.c.blood_collection_cabin,
                ranked_rows.c.participants_employee_id,
                ranked_rows.c.participant_department,
                ranked_rows.c.participant_blood_group,
                ranked_rows.c.consultation_booking_ids,
                ranked_rows.c.metsights_profile_id,
                ranked_rows.c.barcode,
                ranked_rows.c.booking_id,
                ranked_rows.c.blood_collection_time_slot_id,
                ranked_rows.c.booked_by_user_id,
                ranked_rows.c.paid,
                ranked_rows.c.booker_message,
                ranked_rows.c.booker_relation,
            )
            .where(ranked_rows.c.rn == 1)
            .order_by(ranked_rows.c.engagement_participant_id.desc())
            .offset(offset)
            .limit(limit)
        )

        result = await db.execute(query)
        return list(result.all())

    async def list_participants_by_engagement_code(
        self,
        db: AsyncSession,
        *,
        engagement_code: str,
        engagement_id: int,
        page: int,
        limit: int,
    ) -> list[tuple]:
        """Fetch participant enrollment rows for a specific engagement by code."""
        _ = engagement_code
        return await self.list_participants_by_engagement_id(
            db,
            engagement_id=engagement_id,
            page=page,
            limit=limit,
        )

    async def count_participants_for_b2c_engagements(
        self,
        db: AsyncSession,
    ) -> int:
        """Count distinct users enrolled in all B2C engagements.
        
        B2C engagements are engagements with no organization_id.
        """
        query = (
            select(func.count(func.distinct(EngagementParticipant.user_id)))
            .select_from(Engagement)
            .join(EngagementParticipant, EngagementParticipant.engagement_id == Engagement.engagement_id)
            .where(Engagement.organization_id.is_(None))
        )

        result = await db.execute(query)
        return int(result.scalar_one())

    async def list_participants_for_b2c_engagements(
        self,
        db: AsyncSession,
        *,
        page: int,
        limit: int,
    ) -> list[tuple]:
        """Fetch participant enrollment rows in all B2C engagements.
        
        B2C engagements are engagements with no organization_id.
        """
        from modules.users.models import User

        offset = (page - 1) * limit
        curr_pbb = current_blood_booking_subquery()

        ranked_rows = (
            select(
                EngagementParticipant.engagement_participant_id,
                EngagementParticipant.engagement_id,
                User.user_id,
                User.first_name,
                User.last_name,
                User.phone,
                User.email,
                User.age,
                User.address,
                User.pin_code,
                User.city,
                User.state,
                User.country,
                User.status,
                curr_pbb.c.collection_time.label("slot_start_time"),
                curr_pbb.c.collection_date.label("engagement_date"),
                curr_pbb.c.collection_cabin.label("blood_collection_cabin"),
                EngagementParticipant.participants_employee_id,
                EngagementParticipant.participant_department,
                EngagementParticipant.participant_blood_group,
                EngagementParticipant.consultation_booking_ids,
                User.metsights_profile_id,
                curr_pbb.c.barcode,
                curr_pbb.c.booking_id,
                curr_pbb.c.collection_time_slot_id.label("blood_collection_time_slot_id"),
                EngagementParticipant.booked_by_user_id,
                EngagementParticipant.paid,
                EngagementParticipant.booker_message,
                EngagementParticipant.booker_relation,
                func.row_number()
                .over(
                    partition_by=EngagementParticipant.user_id,
                    order_by=EngagementParticipant.engagement_participant_id.desc(),
                )
                .label("rn"),
            )
            .select_from(Engagement)
            .join(EngagementParticipant, EngagementParticipant.engagement_id == Engagement.engagement_id)
            .outerjoin(
                curr_pbb,
                curr_pbb.c.engagement_participant_id == EngagementParticipant.engagement_participant_id,
            )
            .join(User, User.user_id == EngagementParticipant.user_id)
            .where(Engagement.organization_id.is_(None))
        ).subquery()

        query = (
            select(
                ranked_rows.c.engagement_participant_id,
                ranked_rows.c.engagement_id,
                ranked_rows.c.user_id,
                ranked_rows.c.first_name,
                ranked_rows.c.last_name,
                ranked_rows.c.phone,
                ranked_rows.c.email,
                ranked_rows.c.age,
                ranked_rows.c.address,
                ranked_rows.c.pin_code,
                ranked_rows.c.city,
                ranked_rows.c.state,
                ranked_rows.c.country,
                ranked_rows.c.status,
                ranked_rows.c.slot_start_time,
                ranked_rows.c.engagement_date,
                ranked_rows.c.blood_collection_cabin,
                ranked_rows.c.participants_employee_id,
                ranked_rows.c.participant_department,
                ranked_rows.c.participant_blood_group,
                ranked_rows.c.consultation_booking_ids,
                ranked_rows.c.metsights_profile_id,
                ranked_rows.c.barcode,
                ranked_rows.c.booking_id,
                ranked_rows.c.blood_collection_time_slot_id,
                ranked_rows.c.booked_by_user_id,
                ranked_rows.c.paid,
                ranked_rows.c.booker_message,
                ranked_rows.c.booker_relation,
            )
            .where(ranked_rows.c.rn == 1)
            .order_by(ranked_rows.c.engagement_participant_id.desc())
            .offset(offset)
            .limit(limit)
        )

        result = await db.execute(query)
        return list(result.all())

    async def delete_all_participants_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> int:
        from sqlalchemy import delete as sql_delete

        result = await db.execute(
            sql_delete(EngagementParticipant).where(EngagementParticipant.engagement_id == engagement_id)
        )
        return int(result.rowcount or 0)

    async def delete_all_onboarding_assignments_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> int:
        from sqlalchemy import delete as sql_delete

        result = await db.execute(
            sql_delete(OnboardingAssistantAssignment).where(
                OnboardingAssistantAssignment.engagement_id == engagement_id
            )
        )
        return int(result.rowcount or 0)

    async def delete_engagement_by_id(self, db: AsyncSession, *, engagement_id: int) -> bool:
        from sqlalchemy import delete as sql_delete

        result = await db.execute(sql_delete(Engagement).where(Engagement.engagement_id == engagement_id))
        return int(result.rowcount or 0) > 0

    @staticmethod
    def _running_engagement_status_filter():
        # Stored as smallint. ILIKE / lower(trim()) has no smallint operator.
        return Engagement.status == "running"

    @staticmethod
    def _scheduled_or_running_engagement_status_filter():
        return Engagement.status.in_(("scheduled", "running"))

    async def count_running_engagements_past_end_date(
        self,
        db: AsyncSession,
        *,
        as_of: date,
    ) -> int:
        query = (
            select(func.count())
            .select_from(Engagement)
            .where(self._running_engagement_status_filter())
            .where(Engagement.end_date < as_of)
        )
        result = await db.execute(query)
        return int(result.scalar_one())

    async def bulk_complete_expired_engagements(
        self,
        db: AsyncSession,
        *,
        as_of: date,
    ) -> int:
        stmt = (
            update(Engagement)
            .where(self._running_engagement_status_filter())
            .where(Engagement.end_date < as_of)
            .values(status="completed")
        )
        result = await db.execute(stmt)
        return int(result.rowcount or 0)

    @staticmethod
    def _scheduled_engagement_status_filter():
        return Engagement.status == "scheduled"

    async def count_scheduled_engagements_past_start_date(
        self,
        db: AsyncSession,
        *,
        as_of: date,
    ) -> int:
        query = (
            select(func.count())
            .select_from(Engagement)
            .where(self._scheduled_engagement_status_filter())
            .where(Engagement.start_date <= as_of)
        )
        result = await db.execute(query)
        return int(result.scalar_one())

    async def bulk_activate_scheduled_engagements(
        self,
        db: AsyncSession,
        *,
        as_of: date,
    ) -> int:
        stmt = (
            update(Engagement)
            .where(self._scheduled_engagement_status_filter())
            .where(Engagement.start_date <= as_of)
            .values(status="running")
        )
        result = await db.execute(stmt)
        return int(result.rowcount or 0)

    async def list_participants_for_pretest_reminder(
        self,
        db: AsyncSession,
        *,
        collection_date: date,
    ) -> list[PretestReminderParticipant]:
        """Return paid participants with confirmed lab bookings for scheduled/running engagements on collection_date."""
        from modules.bookings.booking_fulfillment import lab_booking_ready_sql_filter
        from modules.engagements.participant_eligibility import paid_participant_sql_filter

        curr_pbb = current_blood_booking_subquery()
        query = (
            select(
                EngagementParticipant.user_id,
                EngagementParticipant.engagement_id,
                curr_pbb.c.collection_date.label("engagement_date"),
                curr_pbb.c.collection_time.label("slot_start_time"),
                curr_pbb.c.collection_cabin.label("blood_collection_cabin"),
                EngagementParticipant.booked_by_user_id,
                EngagementNotification.notification_services,
            )
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .join(
                curr_pbb,
                curr_pbb.c.engagement_participant_id == EngagementParticipant.engagement_participant_id,
            )
            # Outer join: engagements without their own pretest slot still get the reminder from
            # platform default bindings (the dispatcher resolves bindings per participant).
            .outerjoin(
                EngagementNotification,
                and_(
                    EngagementNotification.engagement_id == Engagement.engagement_id,
                    EngagementNotification.event_code == "reminders.pretest",
                ),
            )
            .where(self._scheduled_or_running_engagement_status_filter())
            .where(paid_participant_sql_filter())
            .where(lab_booking_ready_sql_filter())
            .where(curr_pbb.c.collection_date == collection_date)
            .distinct()
            .order_by(
                EngagementParticipant.engagement_id.asc(),
                EngagementParticipant.user_id.asc(),
            )
        )
        from modules.engagement_notifications.service_config import merge_notification_service_configs

        result = await db.execute(query)
        merged: dict[tuple[int, int], PretestReminderParticipant] = {}
        for row in result.all():
            if row.engagement_date is None:
                continue
            user_id = int(row.user_id)
            engagement_id = int(row.engagement_id)
            key = (user_id, engagement_id)
            slot_configs = normalize_notification_services(row.notification_services or [])
            existing = merged.get(key)
            if existing is None:
                merged[key] = PretestReminderParticipant(
                    user_id=user_id,
                    engagement_id=engagement_id,
                    service_configs=tuple(slot_configs),
                    engagement_date=row.engagement_date,
                    slot_start_time=row.slot_start_time,
                    blood_collection_cabin=(row.blood_collection_cabin or None),
                    booked_by_user_id=(
                        int(row.booked_by_user_id) if row.booked_by_user_id is not None else None
                    ),
                )
                continue
            combined = merge_notification_service_configs(
                existing.service_configs,
                slot_configs,
            )
            merged[key] = PretestReminderParticipant(
                user_id=user_id,
                engagement_id=engagement_id,
                service_configs=tuple(combined),
                engagement_date=existing.engagement_date,
                slot_start_time=existing.slot_start_time,
                blood_collection_cabin=existing.blood_collection_cabin,
                booked_by_user_id=existing.booked_by_user_id,
            )
        return sorted(merged.values(), key=lambda p: (p.engagement_id, p.user_id))

    async def list_engagements_for_booking_guide_reminder(
        self,
        db: AsyncSession,
        *,
        collection_date: date,
    ) -> list[int]:
        """Return engagement_ids for scheduled/running camps with collection on collection_date.

        Engagements must have at least one ``reminders.booking_guide`` slot with
        configured notification services. Recipient resolution happens later from
        each slot's recipient_type (phlebo/staff/etc.).
        """
        query = (
            select(
                Engagement.engagement_id,
                Engagement.start_date,
                EngagementSlotInfo.slot_detail,
                EngagementNotification.notification_services,
            )
            .join(
                EngagementNotification,
                EngagementNotification.engagement_id == Engagement.engagement_id,
            )
            .outerjoin(
                EngagementSlotInfo,
                EngagementSlotInfo.slot_detail_id == Engagement.slot_detail_id,
            )
            .where(self._scheduled_or_running_engagement_status_filter())
            .where(EngagementNotification.event_code == "reminders.booking_guide")
            .order_by(Engagement.engagement_id.asc())
        )
        result = await db.execute(query)
        rows = list(result.all())
        if not rows:
            return []

        candidate_ids = sorted({int(row.engagement_id) for row in rows})
        pbb_result = await db.execute(
            select(EngagementParticipant.engagement_id)
            .join(
                ParticipantBloodBooking,
                ParticipantBloodBooking.engagement_participant_id
                == EngagementParticipant.engagement_participant_id,
            )
            .where(
                EngagementParticipant.engagement_id.in_(candidate_ids),
                EngagementParticipant.paid.is_(True),
                ParticipantBloodBooking.collection_date == collection_date,
                ParticipantBloodBooking.status == "active",
            )
            .where(
                or_(
                    EngagementParticipant.booking_fulfillment_status.is_(None),
                    EngagementParticipant.booking_fulfillment_status == "succeeded",
                )
            )
            .distinct()
        )
        engagements_with_booking_on_date = {int(eid) for (eid,) in pbb_result.all()}

        matches: list[int] = []
        seen: set[int] = set()
        for row in rows:
            engagement_id = int(row.engagement_id)
            if engagement_id in seen:
                continue
            if not normalize_notification_services(row.notification_services):
                continue
            if not engagement_collection_date_matches(
                start_date=row.start_date,
                slot_detail=row.slot_detail,
                collection_date=collection_date,
                has_participant_booking_on_date=(
                    engagement_id in engagements_with_booking_on_date
                ),
            ):
                continue
            seen.add(engagement_id)
            matches.append(engagement_id)
        return matches

    async def list_engagements_for_consultation_guide_reminder(
        self,
        db: AsyncSession,
        *,
        consultation_date: date,
    ) -> list[int]:
        """Return engagement_ids for scheduled/running camps with consultation on consultation_date.

        Engagements must have at least one ``reminders.consultation_guide`` slot with
        configured notification services and an enabled ``slot_detail.consultation`` date
        equal to consultation_date. No start_date or booking fallbacks.
        """
        query = (
            select(
                Engagement.engagement_id,
                EngagementSlotInfo.slot_detail,
                EngagementNotification.notification_services,
            )
            .join(
                EngagementNotification,
                EngagementNotification.engagement_id == Engagement.engagement_id,
            )
            .outerjoin(
                EngagementSlotInfo,
                EngagementSlotInfo.slot_detail_id == Engagement.slot_detail_id,
            )
            .where(self._scheduled_or_running_engagement_status_filter())
            .where(EngagementNotification.event_code == "reminders.consultation_guide")
            .order_by(Engagement.engagement_id.asc())
        )
        result = await db.execute(query)
        rows = list(result.all())
        if not rows:
            return []

        matches: list[int] = []
        seen: set[int] = set()
        for row in rows:
            engagement_id = int(row.engagement_id)
            if engagement_id in seen:
                continue
            if not normalize_notification_services(row.notification_services):
                continue
            if not consultation_dates_include(row.slot_detail, consultation_date):
                continue
            seen.add(engagement_id)
            matches.append(engagement_id)
        return matches

    async def list_participants_for_questionnaire_reminder(
        self,
        db: AsyncSession,
        *,
        target_dates: list[date],
    ) -> list[tuple[int, int, date, list[NotificationServiceConfigItem], list[NotificationServiceConfigItem]]]:
        """Return (user_id, engagement_id, engagement_date, reminder_before_services, reminder_after_services)
        for scheduled or running engagements with participants whose engagement_date is in *target_dates*."""
        from modules.engagements.models import EngagementNotification

        en_before = (
            select(
                EngagementNotification.engagement_id,
                EngagementNotification.notification_services,
            )
            .where(EngagementNotification.event_code == "reminders.questionnaire_before")
            .subquery("en_before")
        )

        en_after = (
            select(
                EngagementNotification.engagement_id,
                EngagementNotification.notification_services,
            )
            .where(EngagementNotification.event_code == "reminders.questionnaire_after")
            .subquery("en_after")
        )

        curr_pbb = current_blood_booking_subquery()
        query = (
            select(
                EngagementParticipant.user_id,
                EngagementParticipant.engagement_id,
                curr_pbb.c.collection_date.label("engagement_date"),
                en_before.c.notification_services.label("qr_before_services"),
                en_after.c.notification_services.label("qr_after_services"),
            )
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .join(
                curr_pbb,
                curr_pbb.c.engagement_participant_id == EngagementParticipant.engagement_participant_id,
            )
            .outerjoin(
                en_before,
                en_before.c.engagement_id == Engagement.engagement_id,
            )
            .outerjoin(
                en_after,
                en_after.c.engagement_id == Engagement.engagement_id,
            )
            .where(self._scheduled_or_running_engagement_status_filter())
            .where(EngagementParticipant.paid.is_(True))
            .where(curr_pbb.c.collection_date.in_(target_dates))
            .distinct()
            .order_by(
                EngagementParticipant.engagement_id.asc(),
                EngagementParticipant.user_id.asc(),
            )
        )
        from modules.engagement_notifications.service_config import merge_notification_service_configs

        result = await db.execute(query)
        merged: dict[
            tuple[int, int, date],
            tuple[list[NotificationServiceConfigItem], list[NotificationServiceConfigItem]],
        ] = {}
        for row in result.all():
            user_id = int(row.user_id)
            engagement_id = int(row.engagement_id)
            engagement_date = row.engagement_date
            key = (user_id, engagement_id, engagement_date)
            before = normalize_notification_services(row.qr_before_services)
            after = normalize_notification_services(row.qr_after_services)
            existing = merged.get(key)
            if existing is None:
                merged[key] = (before, after)
                continue
            prev_before, prev_after = existing
            merged[key] = (
                merge_notification_service_configs(prev_before, before),
                merge_notification_service_configs(prev_after, after),
            )
        return [
            (user_id, engagement_id, engagement_date, before, after)
            for (user_id, engagement_id, engagement_date), (before, after) in sorted(
                merged.items(), key=lambda item: (item[0][1], item[0][0], item[0][2])
            )
        ]

    async def list_participants_for_consultation_notification(
        self,
        db: AsyncSession,
        *,
        engagement_id: int | None = None,
    ) -> list[tuple[int, int, list[NotificationServiceConfigItem]]]:
        """Return (user_id, engagement_id, service_configs) for eligible participants.

        Engagement gates first (running only, BioAI/blood+consultation type,
        ready-to-book notification configured, consultations offered, online or
        offline-with-enabled consultation slots). Then participant gates: paid
        participants with confirmed lab booking (fulfillment succeeded or legacy),
        blood report ready on an active non-resample participant_blood_bookings row
        (raw + archived PDF URL; BioAI/IHR not required), and at least one
        offered consultation type still unscheduled.
        Dedup of already-sent notifications happens in the dispatcher.
        """
        from core.config import settings

        blood_base = (settings.BLOOD_REPORTS_BASE_URL or "").strip().rstrip("/")
        blood_url_pattern = (
            f"^{re.escape(blood_base)}/[A-Za-z0-9]{{16}}\\.pdf$" if blood_base else r"a^"
        )
        sql = """
            WITH eligible_engagements AS (
                SELECT
                    e.engagement_id,
                    e.consultations,
                    en.notification_services
                FROM engagements e
                JOIN engagement_types et ON et.id = e.engagement_type
                JOIN engagement_notifications en
                  ON en.engagement_id = e.engagement_id
                 AND en.event_code = 'reminders.consultation_ready_to_book'
                LEFT JOIN engagement_slot_info esi
                  ON esi.slot_detail_id = e.slot_detail_id
                WHERE e.status = CAST(:status_running AS smallint)
                  AND et.code IN ('bio_ai_with_consultation', 'blood_test_with_consultation')
                  AND e.consultations IS NOT NULL
                  AND jsonb_typeof(e.consultations::jsonb) = 'object'
                  AND (
                        COALESCE(
                            e.consultation_mode::text,
                            CASE WHEN e.organization_id IS NULL THEN 'online' ELSE 'offline' END
                        ) = 'online'
                     OR (
                            COALESCE(
                                e.consultation_mode::text,
                                CASE WHEN e.organization_id IS NULL THEN 'online' ELSE 'offline' END
                            ) = 'offline'
                        AND COALESCE(
                                (esi.slot_detail::jsonb)->'consultation'->>'is_enable',
                                'true'
                            ) <> 'false'
                        )
                  )
        """
        if engagement_id is not None:
            sql += "\n                  AND e.engagement_id = :engagement_id"
        sql += """
            )
            SELECT DISTINCT
                ep.user_id,
                ep.engagement_id,
                ee.notification_services
            FROM engagement_participants ep
            JOIN eligible_engagements ee ON ee.engagement_id = ep.engagement_id
            WHERE ep.paid IS TRUE
              AND (
                    ep.booking_fulfillment_status IS NULL
                 OR ep.booking_fulfillment_status = 'succeeded'
              )
              AND EXISTS (
                    SELECT 1
                    FROM participant_blood_bookings pbb
                    WHERE pbb.engagement_participant_id = ep.engagement_participant_id
                      AND pbb.status = 1
                      AND pbb.relation <> 'resample'
                      AND pbb.blood_report_raw IS NOT NULL
                      AND pbb.diagnostic_report_url IS NOT NULL
                      AND pbb.diagnostic_report_url ~ :blood_url_pattern
                  )
              AND EXISTS (
                    SELECT 1
                    FROM jsonb_each(ee.consultations::jsonb) AS kv(key, value)
                    WHERE (
                            (jsonb_typeof(kv.value) = 'boolean' AND kv.value = 'true'::jsonb)
                         OR (
                                jsonb_typeof(kv.value) = 'object'
                                AND COALESCE((kv.value->>'want')::boolean, false) = true
                            )
                    )
                      AND NOT EXISTS (
                            SELECT 1
                            FROM consultation_bookings cb
                            WHERE cb.engagement_participant_id = ep.engagement_participant_id
                              AND cb.expert_type = kv.key
                              AND cb.want IS TRUE
                              AND (
                                    cb.consultation_date IS NOT NULL
                                 OR NULLIF(TRIM(cb.consultation_slot), '') IS NOT NULL
                                 OR NULLIF(TRIM(cb.consultation_cabin), '') IS NOT NULL
                              )
                      )
              )
            ORDER BY ep.engagement_id ASC, ep.user_id ASC
        """
        query = text(sql)
        result = await db.execute(
            query,
            {
                "blood_url_pattern": blood_url_pattern,
                "status_running": STATUS_ENGAGEMENT["running"],
                **(
                    {"engagement_id": int(engagement_id)}
                    if engagement_id is not None
                    else {}
                ),
            },
        )
        # One row per notification channel slot; merge services per participant.
        merged: dict[tuple[int, int], list[NotificationServiceConfigItem]] = {}
        for row in result.all():
            key = (int(row.user_id), int(row.engagement_id))
            configs = normalize_notification_services(row.notification_services)
            existing = merged.get(key)
            if existing is None:
                merged[key] = list(configs)
                continue
            merged[key] = merge_notification_service_configs(existing, configs)
        return [
            (user_id, eng_id, configs)
            for (user_id, eng_id), configs in sorted(
                merged.items(), key=lambda item: (item[0][1], item[0][0])
            )
        ]

    async def list_participants_for_consultation_remainder(
        self,
        db: AsyncSession,
        *,
        consultation_date: date,
    ) -> list[ConsultationRemainderParticipant]:
        """Return participants with consultation bookings for consultation_remainder notifications.

        One row per want=true booking on *consultation_date* (via consultation_booking_ids).
        """
        query = text(
            """
            SELECT
                ep.user_id,
                ep.engagement_id,
                en.notification_services,
                cb.want,
                cb.consultation_date,
                cb.consultation_slot,
                cb.consultation_cabin,
                cb.expert_type,
                esi.slot_detail
            FROM engagement_participants ep
            JOIN engagements e ON e.engagement_id = ep.engagement_id
            JOIN engagement_notifications en ON en.engagement_id = e.engagement_id
            JOIN LATERAL unnest(COALESCE(ep.consultation_booking_ids, ARRAY[]::integer[])) AS u(booking_id) ON true
            JOIN consultation_bookings cb ON cb.consultation_id = u.booking_id
            LEFT JOIN engagement_slot_info esi ON esi.slot_detail_id = e.slot_detail_id
            WHERE e.status IN (CAST(:status_scheduled AS smallint), CAST(:status_running AS smallint))
              AND ep.paid IS TRUE
              AND en.event_code = 'reminders.consultation_reminder'
              AND cb.consultation_date = :consultation_date
              AND cb.want IS TRUE
            ORDER BY ep.engagement_id ASC, ep.user_id ASC, cb.expert_type ASC
            """
        )
        result = await db.execute(
            query,
            {
                "consultation_date": consultation_date,
                "status_scheduled": STATUS_ENGAGEMENT["scheduled"],
                "status_running": STATUS_ENGAGEMENT["running"],
            },
        )
        grouped: dict[
            tuple[int, int, str, date, str | None],
            dict[str, Any],
        ] = {}
        for row in result.all():
            key = (
                int(row.user_id),
                int(row.engagement_id),
                str(row.expert_type),
                row.consultation_date,
                row.consultation_slot,
            )
            bucket = grouped.get(key)
            configs = normalize_notification_services(row.notification_services)
            if bucket is None:
                grouped[key] = {
                    "want": bool(row.want),
                    "consultation_cabin": row.consultation_cabin,
                    "slot_detail": row.slot_detail if isinstance(row.slot_detail, dict) else None,
                    "service_configs": list(configs),
                }
            else:
                bucket["service_configs"] = merge_notification_service_configs(
                    bucket["service_configs"] + list(configs)
                )
        participants: list[ConsultationRemainderParticipant] = []
        for (user_id, engagement_id, expert_type, cdate, cslot), meta in grouped.items():
            participants.append(
                ConsultationRemainderParticipant(
                    user_id=user_id,
                    engagement_id=engagement_id,
                    service_configs=tuple(meta["service_configs"]),
                    want=meta["want"],
                    consultation_date=cdate,
                    consultation_slot=cslot,
                    consultation_cabin=meta["consultation_cabin"],
                    expert_type=expert_type,
                    slot_detail=meta["slot_detail"],
                )
            )
        return participants

    async def list_engagement_codes_and_cities_by_camp_no(
        self,
        db: AsyncSession,
        *,
        camp_no: int,
    ) -> list[tuple[str, str | None]]:
        result = await db.execute(
            select(Engagement.engagement_code, Engagement.city)
            .where(Engagement.camp_no == camp_no)
            .order_by(Engagement.engagement_code.asc())
        )
        rows: list[tuple[str, str | None]] = []
        for code, city in result.all():
            if code is None:
                continue
            rows.append((str(code), city))
        return rows

    async def get_public_camp_onboarding_metadata_by_camp_no(
        self,
        db: AsyncSession,
        *,
        camp_no: int,
    ) -> tuple[str, int]:
        result = await db.execute(
            select(
                Organization.name,
                func.min(Engagement.start_date).label("camp_start_date"),
            )
            .select_from(Engagement)
            .outerjoin(Organization, Organization.organization_id == Engagement.organization_id)
            .where(Engagement.camp_no == camp_no)
            .group_by(Engagement.organization_id, Organization.name)
            .limit(1)
        )
        row = result.one_or_none()
        if row is None:
            return "", 0
        name, start_date = row
        year = int(start_date.year) if start_date is not None else 0
        return (name or ""), year
