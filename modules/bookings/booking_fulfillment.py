"""B2C home-collection provider booking fulfillment state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.models import EngagementParticipant

BOOKING_FULFILLMENT_PENDING = "pending"
BOOKING_FULFILLMENT_IN_PROGRESS = "in_progress"
BOOKING_FULFILLMENT_SUCCEEDED = "succeeded"
BOOKING_FULFILLMENT_FAILED = "failed"

_FULFILLMENT_ERROR_MAX = 2000

# A pending/in_progress claim older than this is treated as abandoned (worker died mid-call).
FULFILLMENT_IN_FLIGHT_STALE_AFTER = timedelta(minutes=15)


def booking_status_for_api(participant: EngagementParticipant) -> str | None:
    """Map participant fulfillment column to client booking_status."""
    raw = getattr(participant, "booking_fulfillment_status", None)
    if raw is None:
        return None
    val = (raw or "").strip().lower()
    if val in (BOOKING_FULFILLMENT_PENDING, BOOKING_FULFILLMENT_IN_PROGRESS):
        return "processing"
    if val == BOOKING_FULFILLMENT_SUCCEEDED:
        return "confirmed"
    if val == BOOKING_FULFILLMENT_FAILED:
        return "failed"
    return None


def lab_booking_ready_sql_filter():
    """Participants that have a real lab booking for crons (legacy NULL = already booked)."""
    status = EngagementParticipant.booking_fulfillment_status
    return or_(status.is_(None), status == BOOKING_FULFILLMENT_SUCCEEDED)


async def try_claim_fulfillment_in_progress(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
) -> bool:
    """Compare-and-set pending -> in_progress; False if another worker claimed."""
    now = datetime.now(timezone.utc)
    stmt = (
        update(EngagementParticipant)
        .where(
            and_(
                EngagementParticipant.engagement_participant_id == engagement_participant_id,
                EngagementParticipant.booking_fulfillment_status == BOOKING_FULFILLMENT_PENDING,
            )
        )
        .values(
            booking_fulfillment_status=BOOKING_FULFILLMENT_IN_PROGRESS,
            booking_fulfillment_updated_at=now,
        )
        .returning(EngagementParticipant.engagement_participant_id)
    )
    result = await db.execute(stmt)
    row = result.first()
    return row is not None


async def try_claim_manual_booking(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
) -> bool:
    """Claim a participant for a staff-initiated lab booking (camp barcode booking).

    Compare-and-set to ``in_progress`` unless another booking is already in flight (pending or
    in_progress and updated within ``FULFILLMENT_IN_FLIGHT_STALE_AFTER``). The UPDATE takes the
    row lock, so two devices booking the same participant serialize and the second gets False.
    """
    now = datetime.now(timezone.utc)
    status = EngagementParticipant.booking_fulfillment_status
    updated_at = EngagementParticipant.booking_fulfillment_updated_at
    in_flight = status.in_((BOOKING_FULFILLMENT_PENDING, BOOKING_FULFILLMENT_IN_PROGRESS))
    stale = and_(updated_at.is_not(None), updated_at < now - FULFILLMENT_IN_FLIGHT_STALE_AFTER)
    stmt = (
        update(EngagementParticipant)
        .where(
            and_(
                EngagementParticipant.engagement_participant_id == engagement_participant_id,
                or_(status.is_(None), ~in_flight, stale),
            )
        )
        .values(booking_fulfillment_status=BOOKING_FULFILLMENT_IN_PROGRESS, booking_fulfillment_updated_at=now)
        .returning(EngagementParticipant.engagement_participant_id)
        .execution_options(synchronize_session=False)
    )
    return (await db.execute(stmt)).first() is not None


async def release_manual_booking_claim(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
    prior_status: str | None,
) -> None:
    """Undo ``try_claim_manual_booking`` after a definite "not booked" outcome, and commit.

    Only for outcomes where the lab certainly holds no booking; when the outcome is unknown
    (timeout after createBooking was sent) keep the claim so a retry waits out the stale window.
    """
    now = datetime.now(timezone.utc)
    await db.execute(
        update(EngagementParticipant)
        .where(
            and_(
                EngagementParticipant.engagement_participant_id == engagement_participant_id,
                EngagementParticipant.booking_fulfillment_status == BOOKING_FULFILLMENT_IN_PROGRESS,
            )
        )
        .values(booking_fulfillment_status=prior_status, booking_fulfillment_updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def set_fulfillment_outcome(
    db: AsyncSession,
    *,
    participant: EngagementParticipant,
    status: str,
    error: str | None = None,
    increment_attempts: bool = False,
) -> None:
    now = datetime.now(timezone.utc)
    participant.booking_fulfillment_status = status
    participant.booking_fulfillment_updated_at = now
    if increment_attempts:
        attempts = int(getattr(participant, "booking_fulfillment_attempts", 0) or 0)
        participant.booking_fulfillment_attempts = attempts + 1
    if error is not None:
        participant.booking_fulfillment_error = error[:_FULFILLMENT_ERROR_MAX]
    db.add(participant)


def fulfillment_blocks_reschedule(participant: EngagementParticipant) -> bool:
    raw = getattr(participant, "booking_fulfillment_status", None)
    if raw is None:
        return False
    val = (raw or "").strip().lower()
    return val in (BOOKING_FULFILLMENT_PENDING, BOOKING_FULFILLMENT_IN_PROGRESS)


def fulfillment_in_flight(participant: EngagementParticipant) -> bool:
    """Alias for pending/in_progress checks used by cancel/reschedule guards."""
    return fulfillment_blocks_reschedule(participant)


def fulfillment_recently_in_flight(
    participant: EngagementParticipant,
    *,
    now: datetime | None = None,
) -> bool:
    """In flight and claimed recently enough that a worker may still be calling the lab."""
    if not fulfillment_in_flight(participant):
        return False
    updated_at = getattr(participant, "booking_fulfillment_updated_at", None)
    if updated_at is None:
        return True
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    return current - updated_at < FULFILLMENT_IN_FLIGHT_STALE_AFTER


async def mark_fulfillment_succeeded_if_booked(
    db: AsyncSession,
    *,
    participant: EngagementParticipant,
    booking_id: str | None = None,
) -> bool:
    """When a vendor booking id is present, ensure fulfillment is succeeded (idempotent)."""
    from modules.engagements.blood_bookings_access import current_booking_id

    bid = (booking_id or "").strip()
    if not bid:
        bid = (await current_booking_id(db, participant)) or ""
    if not bid:
        return False

    raw = getattr(participant, "booking_fulfillment_status", None)
    val = (raw or "").strip().lower() if raw is not None else ""
    if val == BOOKING_FULFILLMENT_SUCCEEDED:
        return False

    await set_fulfillment_outcome(
        db,
        participant=participant,
        status=BOOKING_FULFILLMENT_SUCCEEDED,
    )
    return True


async def clear_fulfillment_state(
    db: AsyncSession,
    *,
    participant: EngagementParticipant,
    error: str | None = None,
) -> None:
    """Reset fulfillment columns after cancel or abandoning a stuck attempt."""
    now = datetime.now(timezone.utc)
    participant.booking_fulfillment_status = None
    participant.booking_fulfillment_error = (error[:_FULFILLMENT_ERROR_MAX] if error else None)
    participant.booking_fulfillment_updated_at = now
    db.add(participant)