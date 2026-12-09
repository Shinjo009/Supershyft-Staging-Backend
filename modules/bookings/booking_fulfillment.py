"""B2C home-collection provider booking fulfillment state."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.models import EngagementParticipant

BOOKING_FULFILLMENT_PENDING = "pending"
BOOKING_FULFILLMENT_IN_PROGRESS = "in_progress"
BOOKING_FULFILLMENT_SUCCEEDED = "succeeded"
BOOKING_FULFILLMENT_FAILED = "failed"

_FULFILLMENT_ERROR_MAX = 2000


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