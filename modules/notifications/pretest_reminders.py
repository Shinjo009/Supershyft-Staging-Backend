"""Dispatch pretest blood-collection reminders for participants with collection tomorrow."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.repository import EngagementsRepository, PretestReminderParticipant
from modules.engagement_notifications.service_config import extract_service_keys
from modules.notifications.dedup import should_skip_notification
from modules.notifications.reminder_dispatch import (
    dispatch_reminder,
    reminder_context,
    resolve_reminder_bindings,
)
from modules.notifications.schemas import SessionDetails
from modules.notifications.service import NotificationsService

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_PRETEST_EVENT = "reminders.pretest"


def _exc_message(exc: BaseException) -> str:
    """Prefer AppError.message; dataclasses leave Exception.args empty so str(exc) is ''."""
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message.strip():
        return message
    text = str(exc).strip()
    return text or type(exc).__name__


def tomorrow_in_ist(*, as_of: date | None = None) -> date:
    """Return the calendar day after as_of (or today in IST when as_of is omitted)."""
    if as_of is not None:
        return as_of + timedelta(days=1)
    today_ist = datetime.now(_IST).date()
    return today_ist + timedelta(days=1)


def format_blood_collection_slot(slot_start_time: time | None) -> str:
    """Format participant slot_start_time for session_details / message templates."""
    if slot_start_time is None:
        return ""
    return (
        datetime.combine(date(2000, 1, 1), slot_start_time)
        .strftime("%I:%M %p")
        .lstrip("0")
    )


def session_details_from_pretest_participant(
    participant: PretestReminderParticipant,
) -> SessionDetails | None:
    slot = format_blood_collection_slot(participant.slot_start_time)
    if not slot:
        return None
    cabin = (participant.blood_collection_cabin or "").strip() or None
    return SessionDetails(
        want=True,
        date=participant.engagement_date,
        slot=slot,
        expert_type="blood_collection",
        cabin=cabin,
    )


def _participant_context(participant: PretestReminderParticipant) -> dict[str, Any]:
    return reminder_context(
        user_id=participant.user_id,
        engagement_id=participant.engagement_id,
        booked_by_user_id=participant.booked_by_user_id,
    )


async def dispatch_pretest_reminders(
    db: AsyncSession,
    *,
    notifications_service: NotificationsService,
    engagements_repository: EngagementsRepository,
    as_of: date | None = None,
    dry_run: bool = False,
) -> dict[str, int | str | bool | list[dict[str, Any]]]:
    """Find participants with collection tomorrow and dispatch pretest guideline notifications."""
    collection_date = tomorrow_in_ist(as_of=as_of)
    participants = await engagements_repository.list_participants_for_pretest_reminder(
        db,
        collection_date=collection_date,
    )

    matched = len(participants)
    sent = 0
    notifications_sent = 0
    skipped = 0
    failed = 0
    details: list[dict[str, Any]] = []

    if dry_run:
        for participant in participants:
            bindings = await resolve_reminder_bindings(
                db,
                event_code=_PRETEST_EVENT,
                engagement_id=participant.engagement_id,
                context=_participant_context(participant),
            )
            service_keys = [k for b in bindings for k in extract_service_keys(b.notification_services)]
            details.append({
                "user_id": participant.user_id,
                "engagement_id": participant.engagement_id,
                "service_key": ",".join(service_keys) if service_keys else None,
                "action": "dry_run",
                "reason": "no notification keys configured" if not service_keys else "would dispatch",
            })
        return {
            "as_of": (as_of or datetime.now(_IST).date()).isoformat(),
            "collection_date": collection_date.isoformat(),
            "matched": matched,
            "sent": 0,
            "notifications_sent": 0,
            "skipped": matched,
            "failed": 0,
            "dry_run": True,
            "details": details,
        }

    for participant in participants:
        session_details = session_details_from_pretest_participant(participant)
        if session_details is None:
            skipped += 1
            details.append({
                "user_id": participant.user_id,
                "engagement_id": participant.engagement_id,
                "action": "skipped",
                "reason": "missing slot_start_time for session_details",
            })
            continue

        skip_reason = await should_skip_notification(
            db,
            event_code=_PRETEST_EVENT,
            user_id=participant.user_id,
            engagement_id=participant.engagement_id,
        )
        if skip_reason:
            skipped += 1
            details.append({
                "user_id": participant.user_id,
                "engagement_id": participant.engagement_id,
                "action": "skipped",
                "reason": f"notification '{_PRETEST_EVENT}' {skip_reason}",
            })
            continue

        # Resolve bindings (engagement slots, else platform defaults) and their recipients
        # instead of sending every slot service to the participant.
        outcomes = await dispatch_reminder(
            db,
            notifications_service=notifications_service,
            event_code=_PRETEST_EVENT,
            engagement_id=participant.engagement_id,
            context=_participant_context(participant),
            session_details=session_details,
        )
        if not outcomes:
            skipped += 1
            details.append({
                "user_id": participant.user_id,
                "engagement_id": participant.engagement_id,
                "action": "skipped",
                "reason": "no notification keys configured",
            })
            continue

        dispatched_any = False
        failed_any = False
        skipped_all = True
        for outcome in outcomes:
            if outcome.action == "sent":
                dispatched_any = True
                skipped_all = False
                notifications_sent += 1
            elif outcome.action == "failed":
                failed_any = True
                skipped_all = False
            details.append({
                "user_id": participant.user_id,
                "engagement_id": participant.engagement_id,
                "service_key": outcome.service_key,
                "recipient_type": outcome.recipient_type,
                "action": outcome.action,
                "reason": outcome.reason,
            })

        if dispatched_any:
            sent += 1
        elif failed_any:
            failed += 1
        elif skipped_all:
            skipped += 1

    return {
        "as_of": (as_of or datetime.now(_IST).date()).isoformat(),
        "collection_date": collection_date.isoformat(),
        "matched": matched,
        "sent": sent,
        "notifications_sent": notifications_sent,
        "skipped": skipped,
        "failed": failed,
        "dry_run": False,
        "details": details,
    }
