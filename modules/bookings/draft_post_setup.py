"""Idempotent B2C draft setup: package defaults and notification bindings (no instances/messages)."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.models import Engagement
from modules.engagements.service import EngagementsService

logger = logging.getLogger(__name__)


async def apply_draft_b2c_package_and_notification_defaults(
    db: AsyncSession,
    *,
    engagement_id: int,
    engagements_service: EngagementsService | None = None,
) -> None:
    """Safe to run at draft creation (background) and after provider booking (finalize)."""
    from sqlalchemy import select

    result = await db.execute(select(Engagement).where(Engagement.engagement_id == engagement_id))
    engagement = result.scalar_one_or_none()
    if engagement is None:
        logger.warning("draft_post_setup: engagement_id=%s not found", engagement_id)
        return

    if engagements_service is None:
        from modules.engagements.dependencies import get_engagements_service

        engagements_service = get_engagements_service()

    try:
        await engagements_service._apply_book_finalize_b2c_package_defaults(db, engagement=engagement)
        db.add(engagement)
        await db.flush()
    except Exception as exc:
        logger.exception(
            "draft_post_setup: package defaults failed engagement_id=%s: %s",
            engagement_id,
            exc,
        )
        from modules.notifications.emergency import raise_emergency

        await raise_emergency(
            title="Draft B2C package setup failed",
            source="bookings.draft_post_setup",
            summary=str(exc),
            severity="high",
            exc=exc,
            engagement_id=engagement_id,
        )

    if engagement.engagement_type is None:
        return

    try:
        from modules.engagement_notifications.repository import EngagementNotificationsRepository

        en_repo = EngagementNotificationsRepository()
        await en_repo.populate_from_defaults(
            db,
            engagement_id=engagement.engagement_id,
            engagement_type_id=int(engagement.engagement_type),
        )
    except Exception as exc:
        logger.exception(
            "draft_post_setup: notification defaults failed engagement_id=%s: %s",
            engagement_id,
            exc,
        )
        from modules.notifications.emergency import raise_emergency

        await raise_emergency(
            title="Draft notification defaults setup failed",
            source="bookings.draft_post_setup",
            summary=str(exc),
            severity="high",
            exc=exc,
            engagement_id=engagement_id,
        )