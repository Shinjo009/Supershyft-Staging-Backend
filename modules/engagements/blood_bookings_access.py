"""Helpers to read/write collection fields via participant_blood_bookings."""

from __future__ import annotations

from datetime import date, time

from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.blood_bookings_repository import BloodBookingsRepository
from modules.engagements.models import EngagementParticipant, ParticipantBloodBooking

_repo = BloodBookingsRepository()


async def get_current_row(
    db: AsyncSession,
    participant: EngagementParticipant,
) -> ParticipantBloodBooking | None:
    return await _repo.get_current_collection(
        db,
        engagement_participant_id=participant.engagement_participant_id,
    )


async def get_or_create_current(
    db: AsyncSession,
    participant: EngagementParticipant,
) -> ParticipantBloodBooking:
    return await _repo.get_or_create_current_collection(
        db,
        engagement_participant_id=participant.engagement_participant_id,
    )


async def current_booking_id(db: AsyncSession, participant: EngagementParticipant) -> str | None:
    row = await get_current_row(db, participant)
    if row is None:
        return None
    bid = (row.booking_id or "").strip()
    return bid or None


async def has_active_booking(db: AsyncSession, participant: EngagementParticipant) -> bool:
    return await _repo.has_active_booking_id(
        db,
        engagement_participant_id=participant.engagement_participant_id,
    )


async def apply_schedule(
    db: AsyncSession,
    participant: EngagementParticipant,
    *,
    engagement_date: date | None = None,
    slot_start_time: time | None = None,
    blood_collection_cabin: str | None = None,
    blood_collection_time_slot_id: str | None = None,
) -> ParticipantBloodBooking:
    row = await get_or_create_current(db, participant)
    if engagement_date is not None:
        row.collection_date = engagement_date
    if slot_start_time is not None:
        row.collection_time = slot_start_time
    if blood_collection_cabin is not None:
        row.collection_cabin = blood_collection_cabin
    if blood_collection_time_slot_id is not None:
        row.collection_time_slot_id = blood_collection_time_slot_id
    db.add(row)
    await db.flush()
    return row


async def apply_slot_lock(
    db: AsyncSession,
    participant: EngagementParticipant,
    *,
    engagement_date: date,
    slot_start_time: time,
    blood_collection_time_slot_id: str,
) -> ParticipantBloodBooking:
    """Persist a slot the lab just locked.

    Before a booking exists this is the schedule the booking will use. Once the row is booked
    the lock is for a reschedule: keep it in ``pending_*`` so the booked slot stays what the lab
    has until the reschedule call succeeds (``record_reschedule`` promotes it).
    """
    row = await get_or_create_current(db, participant)
    if (row.booking_id or "").strip():
        row.pending_collection_date = engagement_date
        row.pending_collection_time = slot_start_time
        row.pending_collection_time_slot_id = blood_collection_time_slot_id
        db.add(row)
        await db.flush()
        return row
    return await apply_schedule(
        db,
        participant,
        engagement_date=engagement_date,
        slot_start_time=slot_start_time,
        blood_collection_time_slot_id=blood_collection_time_slot_id,
    )


def locked_reschedule_slot_id(row: ParticipantBloodBooking) -> str:
    """Slot locked for a reschedule; falls back to the live slot for locks made before pending_* existed."""
    pending = (getattr(row, "pending_collection_time_slot_id", None) or "").strip()
    if pending:
        return pending
    return (row.collection_time_slot_id or "").strip()


async def remember_unconfirmed_booking(
    db: AsyncSession,
    participant: EngagementParticipant,
    *,
    provider_booking_id: str,
    diagnostic_provider: str,
) -> None:
    """Commit a provider booking that exists at the lab but is not confirmed yet.

    Committed right away (the request transaction was already released for the HTTP call) so a
    failed confirm can be retried against the same lab booking instead of creating another one.
    """
    row = await get_or_create_current(db, participant)
    row.unconfirmed_booking_id = provider_booking_id
    row.diagnostic_provider = diagnostic_provider
    db.add(row)
    await db.commit()


def unconfirmed_booking_id(row: ParticipantBloodBooking | None) -> str | None:
    if row is None or (row.booking_id or "").strip():
        return None
    return (getattr(row, "unconfirmed_booking_id", None) or "").strip() or None


def read_schedule_from_row(row: ParticipantBloodBooking | None) -> dict:
    if row is None:
        return {
            "engagement_date": None,
            "slot_start_time": None,
            "blood_collection_cabin": None,
            "blood_collection_time_slot_id": None,
            "barcode": None,
            "booking_id": None,
        }
    return {
        "engagement_date": row.collection_date,
        "slot_start_time": row.collection_time,
        "blood_collection_cabin": row.collection_cabin,
        "blood_collection_time_slot_id": row.collection_time_slot_id,
        "barcode": row.barcode,
        "booking_id": row.booking_id,
    }
