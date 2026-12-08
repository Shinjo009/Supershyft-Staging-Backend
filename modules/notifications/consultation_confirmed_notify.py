"""Dispatch notifications when an expert confirms a consultation request."""

from __future__ import annotations

import logging
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.slot_availability import resolve_consultation_cabin_display_name
from modules.experts.models import ConsultationBooking, Expert
from modules.notifications.onboarding_notify import (
    _with_participant_user_id,
    participant_details_from_user,
)
from modules.notifications.schemas import SessionDetails
from modules.partners.repository import PartnersRepository

logger = logging.getLogger(__name__)


async def _expert_display_name(
    db: AsyncSession,
    *,
    expert: Expert,
    partners_repository: PartnersRepository | None = None,
) -> str:
    partner_id = expert.partner_id
    if partner_id is None:
        return ""
    repo = partners_repository or PartnersRepository()
    partner = await repo.get_by_id(db, int(partner_id))
    if partner is None:
        return ""
    return (partner.name or "").strip()


def _consultation_template_block(
    *,
    expert_type: str,
    expert_name: str,
    consultation_date: date,
    consultation_slot: str,
    cabin: str | None,
    meet_link: str | None,
) -> dict[str, str]:
    return {
        "expert_type": expert_type,
        "expert_name": expert_name,
        "meet_link": (meet_link or "").strip(),
        "date": consultation_date.isoformat(),
        "time": consultation_slot,
        "cabin": (cabin or "").strip(),
    }


async def notify_participant_on_consultation_confirmed(
    db: AsyncSession,
    *,
    engagement,
    participant_user,
    participant_user_id: int,
    booking: ConsultationBooking,
    expert: Expert,
    partners_repository: PartnersRepository | None = None,
) -> None:
    """Emit ``bookings.consultation.confirmed`` for configured user (and other) bindings."""
    if booking.consultation_date is None or not (booking.consultation_slot or "").strip():
        return
    if booking.expert_id is None:
        return

    expert_type = str(booking.expert_type)
    consultation_date = booking.consultation_date
    consultation_slot = (booking.consultation_slot or "").strip()
    expert_name = await _expert_display_name(db, expert=expert, partners_repository=partners_repository)

    participant_details = participant_details_from_user(
        participant_user,
        source="consultation_confirmed",
        participant_user_id=participant_user_id,
        engagement_name=getattr(engagement, "engagement_name", None),
        engagement_code=getattr(engagement, "engagement_code", None),
    )
    details = _with_participant_user_id(participant_details, participant_user_id)

    slot_detail = None
    if getattr(engagement, "slot_detail_id", None) is not None:
        from modules.engagements.slot_info_repository import EngagementSlotInfoRepository

        slot_detail = await EngagementSlotInfoRepository().get_by_id(db, int(engagement.slot_detail_id))
    cabin = resolve_consultation_cabin_display_name(
        slot_detail,
        consultation_date=consultation_date,
        cabin_key=booking.consultation_cabin,
    )

    session_details = SessionDetails(
        want=True,
        date=consultation_date,
        slot=consultation_slot,
        expert_type=expert_type,
        cabin=cabin,
    )
    consultation_block = _consultation_template_block(
        expert_type=expert_type,
        expert_name=expert_name,
        consultation_date=consultation_date,
        consultation_slot=consultation_slot,
        cabin=cabin,
        meet_link=booking.meet_link,
    )

    engagement_id = int(engagement.engagement_id)
    from modules.notifications.engine import get_notification_engine

    try:
        await get_notification_engine().emit(
            db,
            event_code="bookings.consultation.confirmed",
            engagement_id=engagement_id,
            context={
                "participant_user_id": participant_user_id,
                "participant_details": details,
                "session_details": session_details,
                "consultation": consultation_block,
            },
        )
    except Exception as exc:
        logger.warning(
            "Consultation confirmed notification failed for engagement_id=%s user_id=%s: %s",
            engagement_id,
            participant_user_id,
            str(exc),
        )