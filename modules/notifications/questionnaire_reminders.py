"""Dispatch questionnaire reminder notifications for participants with engagement_date tomorrow or yesterday."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from modules.assessments.models import AssessmentInstance, AssessmentPackage
from modules.assessments.package_questions_service import AssessmentPackageCategoriesService
from modules.engagements.repository import EngagementsRepository
from modules.metsights.service import MetsightsService
from modules.notifications.dedup import should_skip_notification_on_date
from modules.engagement_notifications.service_config import extract_service_keys
from modules.notifications.reminder_dispatch import (
    dispatch_reminder,
    reminder_context,
    resolve_reminder_bindings,
)
from modules.notifications.service import NotificationsService

logger = logging.getLogger(__name__)

_METSIGHTS_PRO_BASIC_TYPE_CODES = {"1", "2"}
_FITPRINT_TYPE_CODES = {"7"}

_PRIMARY_RESOURCES = ("diet-lifestyle-parameters", "physical-measurement")
_FITNESS_RESOURCE = "fitness-parameters"
_OPTIONAL_INTERNAL_CATEGORY_KEYS = frozenset({"health_vitals"})


def _resolve_today(*, as_of: date | None = None) -> date:
    if as_of is not None:
        return as_of
    return date.today()


async def _get_assessment_instances(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> tuple[AssessmentInstance | None, AssessmentInstance | None]:
    """Return (primary_instance, fitprint_instance) for the user+engagement.

    *primary_instance*: package with assessment_type_code in ('1','2') — MetSights Basic/Pro.
    *fitprint_instance*: package with assessment_type_code '7' — FitPrint.
    """
    query = (
        select(AssessmentInstance, AssessmentPackage)
        .outerjoin(AssessmentPackage, AssessmentPackage.package_id == AssessmentInstance.package_id)
        .where(AssessmentInstance.user_id == user_id)
        .where(AssessmentInstance.engagement_id == engagement_id)
        .order_by(AssessmentInstance.assessment_instance_id.asc())
    )
    result = await db.execute(query)
    rows = result.all()

    primary: AssessmentInstance | None = None
    fitprint: AssessmentInstance | None = None

    for instance, package in rows:
        type_code = (package.assessment_type_code or "").strip() if package else ""
        if type_code in _METSIGHTS_PRO_BASIC_TYPE_CODES and primary is None:
            primary = instance
        elif type_code in _FITPRINT_TYPE_CODES and fitprint is None:
            fitprint = instance

    return primary, fitprint


async def _check_metsights_complete(
    metsights_service: MetsightsService,
    *,
    primary_record_id: str | None,
    fitprint_record_id: str | None,
) -> bool:
    """Return True if ALL metsights sub-resources report is_complete=True."""
    if not primary_record_id:
        return False

    for resource in _PRIMARY_RESOURCES:
        data = await metsights_service.get_record_subresource_or_none(
            record_id=primary_record_id, resource=resource
        )
        if data is None or not data.get("is_complete", False):
            return False

    if fitprint_record_id:
        data = await metsights_service.get_record_subresource_or_none(
            record_id=fitprint_record_id, resource=_FITNESS_RESOURCE
        )
        if data is None or not data.get("is_complete", False):
            return False

    return True


async def _check_internal_complete(
    db: AsyncSession,
    categories_service: AssessmentPackageCategoriesService,
    *,
    user_id: int,
    primary_instance: AssessmentInstance | None,
) -> bool:
    """Return True if all internal questionnaire categories are complete for the primary assessment."""
    if primary_instance is None:
        return False

    try:
        categories = await categories_service.list_category_completion_for_assessment_instance(
            db,
            user_id=user_id,
            assessment_instance_id=int(primary_instance.assessment_instance_id),
        )
    except Exception:
        logger.warning(
            "Internal completion check failed for user_id=%s instance=%s",
            user_id,
            primary_instance.assessment_instance_id,
            exc_info=True,
        )
        return False

    if not categories:
        return False

    required = [
        cat
        for cat in categories
        if (cat.get("category_key") or "").strip() not in _OPTIONAL_INTERNAL_CATEGORY_KEYS
    ]
    if not required:
        return True

    return all(cat.get("status") == "complete" for cat in required)


async def dispatch_questionnaire_reminders(
    db: AsyncSession,
    *,
    notifications_service: NotificationsService,
    engagements_repository: EngagementsRepository,
    metsights_service: MetsightsService,
    categories_service: AssessmentPackageCategoriesService,
    as_of: date | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Find participants with engagement_date = tomorrow or yesterday and dispatch reminders for incomplete questionnaires."""
    today = _resolve_today(as_of=as_of)
    tomorrow = today + timedelta(days=1)
    yesterday = today - timedelta(days=1)

    participants = await engagements_repository.list_participants_for_questionnaire_reminder(
        db, target_dates=[tomorrow, yesterday]
    )

    matched = len(participants)
    sent = 0
    skipped = 0
    failed = 0
    details: list[dict[str, Any]] = []

    if dry_run:
        for user_id, engagement_id, engagement_date, qr_before_services, qr_after_services in participants:
            reminder_type = "reminder_before" if engagement_date == tomorrow else "reminder_after"
            dry_bindings = await resolve_reminder_bindings(
                db,
                event_code=(
                    "reminders.questionnaire_before"
                    if reminder_type == "reminder_before"
                    else "reminders.questionnaire_after"
                ),
                engagement_id=engagement_id,
                context=reminder_context(user_id=user_id, engagement_id=engagement_id),
            )
            service_keys = [k for b in dry_bindings for k in extract_service_keys(b.notification_services)]
            details.append({
                "user_id": user_id,
                "engagement_id": engagement_id,
                "engagement_date": engagement_date.isoformat(),
                "reminder_type": reminder_type,
                "service_key": ",".join(service_keys) if service_keys else None,
                "action": "dry_run",
                "reason": "no service key configured" if not service_keys else "would check and dispatch",
            })
        return {
            "as_of": today.isoformat(),
            "tomorrow": tomorrow.isoformat(),
            "yesterday": yesterday.isoformat(),
            "matched": matched,
            "sent": 0,
            "skipped": matched,
            "failed": 0,
            "dry_run": True,
            "details": details,
        }

    for user_id, engagement_id, engagement_date, qr_before_services, qr_after_services in participants:
        reminder_type = "reminder_before" if engagement_date == tomorrow else "reminder_after"

        if engagement_date == tomorrow:
            service_configs = list(qr_before_services or [])
        elif engagement_date == yesterday:
            service_configs = list(qr_after_services or [])
        else:
            skipped += 1
            details.append({
                "user_id": user_id, "engagement_id": engagement_id,
                "engagement_date": engagement_date.isoformat(),
                "reminder_type": reminder_type, "action": "skipped",
                "reason": f"engagement_date {engagement_date} is neither tomorrow nor yesterday",
            })
            continue
        _ = service_configs  # slot rows only; bindings below include platform defaults
        questionnaire_event = (
            "reminders.questionnaire_before"
            if reminder_type == "reminder_before"
            else "reminders.questionnaire_after"
        )
        reminder_ctx = reminder_context(user_id=user_id, engagement_id=engagement_id)
        # NOT-3: resolve bindings (engagement slots, else platform defaults) with their
        # recipient type and emit condition instead of sending slot services to the participant.
        bindings = await resolve_reminder_bindings(
            db,
            event_code=questionnaire_event,
            engagement_id=engagement_id,
            context=reminder_ctx,
        )
        service_keys = [k for b in bindings for k in extract_service_keys(b.notification_services)]
        if not service_keys:
            skipped += 1
            details.append({
                "user_id": user_id, "engagement_id": engagement_id,
                "engagement_date": engagement_date.isoformat(),
                "reminder_type": reminder_type, "action": "skipped",
                "reason": f"no service key configured for {reminder_type}",
            })
            continue

        try:
            primary_instance, fitprint_instance = await _get_assessment_instances(
                db, user_id=user_id, engagement_id=engagement_id
            )

            primary_record_id = (
                (primary_instance.metsights_record_id or "").strip()
                if primary_instance else None
            ) or None
            fitprint_record_id = (
                (fitprint_instance.metsights_record_id or "").strip()
                if fitprint_instance else None
            ) or None

            metsights_complete = await _check_metsights_complete(
                metsights_service,
                primary_record_id=primary_record_id,
                fitprint_record_id=fitprint_record_id,
            )

            if metsights_complete:
                skipped += 1
                details.append({
                    "user_id": user_id, "engagement_id": engagement_id,
                    "engagement_date": engagement_date.isoformat(),
                    "reminder_type": reminder_type, "service_key": ",".join(service_keys),
                    "action": "skipped",
                    "reason": "questionnaire complete on Metsights",
                })
                continue

            internal_complete = await _check_internal_complete(
                db,
                categories_service,
                user_id=user_id,
                primary_instance=primary_instance,
            )

            if internal_complete:
                skipped += 1
                details.append({
                    "user_id": user_id, "engagement_id": engagement_id,
                    "engagement_date": engagement_date.isoformat(),
                    "reminder_type": reminder_type, "service_key": ",".join(service_keys),
                    "action": "skipped",
                    "reason": "questionnaire complete in internal DB",
                })
                continue

            dispatched_any = False
            skipped_all = True
            skip_reason = await should_skip_notification_on_date(
                db,
                event_code=questionnaire_event,
                user_id=user_id,
                engagement_id=engagement_id,
                reference_date=today,
            )
            if skip_reason:
                skipped += 1
                details.append({
                    "user_id": user_id,
                    "engagement_id": engagement_id,
                    "engagement_date": engagement_date.isoformat(),
                    "reminder_type": reminder_type,
                    "service_key": ",".join(service_keys),
                    "action": "skipped",
                    "reason": f"notification '{questionnaire_event}' {skip_reason}",
                })
                continue

            outcomes = await dispatch_reminder(
                db,
                notifications_service=notifications_service,
                event_code=questionnaire_event,
                engagement_id=engagement_id,
                context=reminder_ctx,
                bindings=bindings,
            )
            failed_reasons = [o.reason for o in outcomes if o.action == "failed"]
            for outcome in outcomes:
                if outcome.action == "sent":
                    dispatched_any = True
                if outcome.action != "skipped":
                    skipped_all = False
                details.append({
                    "user_id": user_id,
                    "engagement_id": engagement_id,
                    "engagement_date": engagement_date.isoformat(),
                    "reminder_type": reminder_type,
                    "service_key": outcome.service_key,
                    "recipient_type": outcome.recipient_type,
                    "action": outcome.action,
                    "reason": outcome.reason,
                })
            if failed_reasons and not dispatched_any:
                failed += 1
                continue

            if dispatched_any:
                sent += 1
            elif skipped_all:
                skipped += 1

        except Exception as exc:
            failed += 1
            details.append({
                "user_id": user_id, "engagement_id": engagement_id,
                "engagement_date": engagement_date.isoformat(),
                "reminder_type": reminder_type, "service_key": ",".join(service_keys),
                "action": "failed",
                "reason": str(exc),
            })
            logger.warning(
                "Questionnaire reminder dispatch failed: user_id=%s engagement_id=%s: %s",
                user_id, engagement_id, str(exc),
                exc_info=True,
            )

    return {
        "as_of": today.isoformat(),
        "tomorrow": tomorrow.isoformat(),
        "yesterday": yesterday.isoformat(),
        "matched": matched,
        "sent": sent,
        "skipped": skipped,
        "failed": failed,
        "dry_run": False,
        "details": details,
    }
