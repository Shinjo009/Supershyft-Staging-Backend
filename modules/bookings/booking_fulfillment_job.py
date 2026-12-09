"""Background provider booking after B2C payment verify."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from modules.bookings import draft_post_setup
from modules.bookings.background_schedule import schedule_booking_background
from modules.bookings.booking_fulfillment import (
    BOOKING_FULFILLMENT_FAILED,
    BOOKING_FULFILLMENT_SUCCEEDED,
    set_fulfillment_outcome,
    try_claim_fulfillment_in_progress,
)
from modules.engagements.blood_bookings_access import current_booking_id
from modules.engagements.models import EngagementParticipant
from modules.engagements.participant_eligibility import ensure_participant_paid
from modules.engagements.service import EngagementsService
from modules.notifications.emergency import emit_auto_booking_failed, raise_emergency

logger = logging.getLogger(__name__)


async def schedule_auto_booking_fulfillment(
    *,
    db: AsyncSession,
    members: list[dict[str, Any]],
    caller_user_id: int,
    engagements_service: EngagementsService | None = None,
    engagement_type_code: str | None = None,
    payment_emit_ctx: dict[str, Any] | None = None,
) -> None:
    """Schedule provider booking in background; optionally emit payments.completed after."""

    async def _work(session: AsyncSession) -> None:
        await run_post_payment_booking_fulfillment(
            session,
            members=members,
            caller_user_id=caller_user_id,
            engagement_type_code=engagement_type_code,
            engagements_service=engagements_service,
        )
        if payment_emit_ctx:
            from modules.notifications.payment_emit_context import try_emit_payments_completed_after_verify

            await try_emit_payments_completed_after_verify(
                session,
                razorpay_order_id=payment_emit_ctx["razorpay_order_id"],
                payer_user_id=payment_emit_ctx["payer_user_id"],
                bookings=payment_emit_ctx.get("bookings") or [],
                razorpay_payment_id=payment_emit_ctx["razorpay_payment_id"],
            )

    await schedule_booking_background(work=_work, db=db)


async def schedule_post_payment_booking_fulfillment(
    *,
    db: AsyncSession,
    members: list[dict[str, Any]],
    caller_user_id: int,
    engagement_type_code: str | None,
    engagements_service: EngagementsService | None,
    razorpay_order_id: str,
    payer_user_id: int,
    razorpay_payment_id: str,
    bookings: list[Any],
) -> None:
    await schedule_auto_booking_fulfillment(
        db=db,
        members=members,
        caller_user_id=caller_user_id,
        engagements_service=engagements_service,
        engagement_type_code=engagement_type_code,
        payment_emit_ctx={
            "razorpay_order_id": razorpay_order_id,
            "payer_user_id": payer_user_id,
            "razorpay_payment_id": razorpay_payment_id,
            "bookings": bookings,
        },
    )


async def schedule_draft_package_notification_setup(
    *,
    db: AsyncSession,
    engagement_id: int,
    engagements_service: EngagementsService | None,
) -> None:
    async def _work(session: AsyncSession) -> None:
        await draft_post_setup.apply_draft_b2c_package_and_notification_defaults(
            session,
            engagement_id=engagement_id,
            engagements_service=engagements_service,
        )

    await schedule_booking_background(work=_work, db=db)


async def run_post_payment_booking_fulfillment(
    db: AsyncSession,
    *,
    members: list[dict[str, Any]],
    caller_user_id: int,
    engagement_type_code: str | None,
    engagements_service: EngagementsService | None,
) -> None:
    from modules.bookings import service as booking_service

    for member in members:
        engagement_id = int(member["engagement_id"])
        user_id = int(member["user_id"])
        participant_result = await db.execute(
            select(EngagementParticipant)
            .where(EngagementParticipant.engagement_id == engagement_id)
            .where(EngagementParticipant.user_id == user_id)
            .order_by(EngagementParticipant.engagement_participant_id.desc())
            .limit(1)
        )
        participant = participant_result.scalar_one_or_none()
        if participant is None:
            logger.warning(
                "fulfillment job: no participant engagement_id=%s user_id=%s",
                engagement_id,
                user_id,
            )
            continue

        existing_bid = await current_booking_id(db, participant)
        if existing_bid:
            await set_fulfillment_outcome(
                db,
                participant=participant,
                status=BOOKING_FULFILLMENT_SUCCEEDED,
            )
            await db.commit()
            continue

        claimed = await try_claim_fulfillment_in_progress(
            db, engagement_participant_id=int(participant.engagement_participant_id)
        )
        if not claimed:
            logger.info(
                "fulfillment job: skip claim engagement_id=%s user_id=%s",
                engagement_id,
                user_id,
            )
            continue
        await db.commit()

        await db.refresh(participant)
        try:
            ensure_participant_paid(participant)
        except Exception:
            await set_fulfillment_outcome(
                db,
                participant=participant,
                status=BOOKING_FULFILLMENT_FAILED,
                error="Participant not paid",
                increment_attempts=True,
            )
            await db.commit()
            continue

        logger.info(
            "fulfillment job: start engagement_id=%s user_id=%s",
            engagement_id,
            user_id,
        )
        try:
            results = await booking_service.create_healthians_booking_after_payment(
                db,
                members=[member],
                caller_user_id=caller_user_id,
                engagement_type_code=engagement_type_code,
                engagements_service=engagements_service,
                allow_active_engagement_status=True,
                preserve_engagement_status=True,
                payment_already_finalized=True,
            )
            result = results[0] if results else {}
        except Exception as exc:
            logger.exception(
                "fulfillment job: unexpected error engagement_id=%s user_id=%s",
                engagement_id,
                user_id,
            )
            message = str(exc) or "Provider booking failed"
            await set_fulfillment_outcome(
                db,
                participant=participant,
                status=BOOKING_FULFILLMENT_FAILED,
                error=message,
                increment_attempts=True,
            )
            await db.commit()
            provider_name = str(member.get("provider") or "").strip() or None
            await emit_auto_booking_failed(
                db,
                engagement_id=engagement_id,
                user_id=user_id,
                provider=provider_name,
                exc_or_message=exc,
                attempt_number=participant.booking_fulfillment_attempts,
            )
            await raise_emergency(
                title="Provider booking failed after payment",
                source="bookings.post_payment_fulfillment",
                summary=message,
                severity="critical",
                engagement_id=engagement_id,
                participant_user_id=user_id,
                provider=provider_name,
                action_needed="Verify provider booking and participant payment; rebook if needed",
                db=db,
                exc=exc,
            )
            continue

        status = (result.get("status") or "").lower()
        await db.refresh(participant)

        if status == "success":
            await set_fulfillment_outcome(
                db,
                participant=participant,
                status=BOOKING_FULFILLMENT_SUCCEEDED,
            )
            await db.commit()
            logger.info(
                "fulfillment job: succeeded engagement_id=%s user_id=%s",
                engagement_id,
                user_id,
            )
            continue

        message = str(result.get("message") or "Provider booking failed")
        await set_fulfillment_outcome(
            db,
            participant=participant,
            status=BOOKING_FULFILLMENT_FAILED,
            error=message,
            increment_attempts=True,
        )
        await db.commit()
        logger.warning(
            "fulfillment job: failed engagement_id=%s user_id=%s: %s",
            engagement_id,
            user_id,
            message,
        )
        provider_name = str(result.get("provider") or member.get("provider") or "").strip() or None
        await emit_auto_booking_failed(
            db,
            engagement_id=engagement_id,
            user_id=user_id,
            provider=provider_name,
            exc_or_message=message,
            attempt_number=participant.booking_fulfillment_attempts,
        )
        await raise_emergency(
            title="Provider booking failed after payment",
            source="bookings.post_payment_fulfillment",
            summary=message,
            severity="critical",
            engagement_id=engagement_id,
            participant_user_id=user_id,
            provider=provider_name,
            action_needed="Verify provider booking and participant payment; rebook if needed",
            db=db,
        )