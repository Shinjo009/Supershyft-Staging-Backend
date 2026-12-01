"""Dispatch consultation readiness notifications for home-collection consultation engagements."""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.repository import EngagementsRepository
from modules.notifications.dedup import should_skip_notification
from modules.notifications.schemas import DispatchRequest
from modules.notifications.service import NotificationsService

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_CONSULTATION_READY_EVENT = "reminders.consultation_ready_to_book"


async def dispatch_consultation_notifications(
    db: AsyncSession,
    *,
    notifications_service: NotificationsService,
    engagements_repository: EngagementsRepository,
    as_of: date | None = None,
    dry_run: bool = False,
    engagement_id: int | None = None,
) -> dict[str, int | str | bool | list[dict[str, Any]]]:
    """Notify participants ready to book consultation (running engagements only).

    Eligibility (blood ready on PBB; no paid/IHR/BioAI gates; offline needs
    enabled consultation slots) is enforced by the engagements repository query.
    """
    participants = await engagements_repository.list_participants_for_consultation_notification(
        db,
        engagement_id=engagement_id,
    )

    matched = len(participants)
    sent = 0
    skipped = 0
    failed = 0
    details: list[dict[str, Any]] = []
    reference_date = (as_of or datetime.now(_IST).date()).isoformat()

    if dry_run:
        for user_id, engagement_id, service_configs in participants:
            service_keys = [cfg.service_key for cfg in service_configs]
            details.append({
                "user_id": user_id,
                "engagement_id": engagement_id,
                "service_key": ",".join(service_keys) if service_keys else None,
                "action": "dry_run",
                "reason": "no notification keys configured" if not service_keys else "would dispatch",
            })
        return {
            "as_of": reference_date,
            "matched": matched,
            "sent": 0,
            "skipped": matched,
            "failed": 0,
            "dry_run": True,
            "details": details,
        }

    for user_id, engagement_id, service_configs in participants:
        service_keys = [cfg.service_key for cfg in service_configs]
        if not service_configs:
            skipped += 1
            details.append({
                "user_id": user_id,
                "engagement_id": engagement_id,
                "action": "skipped",
                "reason": "no notification keys configured",
            })
            continue

        try:
            dispatched_any = False
            skipped_all = True
            skip_reason = await should_skip_notification(
                db,
                event_code=_CONSULTATION_READY_EVENT,
                user_id=user_id,
                engagement_id=engagement_id,
            )
            if skip_reason:
                skipped += 1
                details.append({
                    "user_id": user_id,
                    "engagement_id": engagement_id,
                    "action": "skipped",
                    "reason": f"notification '{_CONSULTATION_READY_EVENT}' {skip_reason}",
                })
                continue

            for cfg in service_configs:
                sk = cfg.service_key
                skipped_all = False
                await notifications_service.dispatch(
                    db,
                    payload=DispatchRequest(
                        service_key=sk,
                        event_code=_CONSULTATION_READY_EVENT,
                        user_ids=[user_id],
                        engagement_id=engagement_id,
                        external_link=cfg.external_link,
                    ),
                    triggered_by_user_id=None,
                )
                dispatched_any = True
                details.append({
                    "user_id": user_id,
                    "engagement_id": engagement_id,
                    "service_key": sk,
                    "action": "sent",
                    "reason": f"dispatched '{sk}'",
                })

            if dispatched_any:
                sent += 1
            elif skipped_all:
                skipped += 1
        except Exception as exc:
            failed += 1
            details.append({
                "user_id": user_id,
                "engagement_id": engagement_id,
                "service_key": ",".join(service_keys),
                "action": "failed",
                "reason": str(exc),
            })
            logger.warning(
                "Consultation notification dispatch failed: service_keys=%s user_id=%s engagement_id=%s: %s",
                ",".join(service_keys),
                user_id,
                engagement_id,
                str(exc),
            )

    return {
        "as_of": reference_date,
        "matched": matched,
        "sent": sent,
        "skipped": skipped,
        "failed": failed,
        "dry_run": False,
        "details": details,
    }
