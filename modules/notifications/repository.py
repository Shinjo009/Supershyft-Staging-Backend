"""Notifications repository.

Only database queries live here.
"""

from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

from sqlalchemy import String, and_, cast, delete, exists, func, or_, select, text, type_coerce, update as sql_update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from common.listing import ilike_pattern
from modules.assessments.models import AssessmentInstance, AssessmentPackage
from modules.employee.models import Employee
from modules.engagements.models import Engagement
from modules.notifications.models import Notification, NotificationService
from modules.partners.models import Partner
from modules.reports.models import IndividualHealthReport
from modules.users.models import User
from modules.notifications.context_builder import normalize_whatsapp_phone


class NotificationsRepository:
    """Notification database queries."""

    # ── NotificationService CRUD ────────────────────────────────────────

    async def get_service_by_key(
        self, db: AsyncSession, *, service_key: str
    ) -> NotificationService | None:
        result = await db.execute(
            select(NotificationService).where(NotificationService.service_key == service_key)
        )
        return result.scalar_one_or_none()

    async def get_service_by_id(
        self, db: AsyncSession, *, notification_service_id: int
    ) -> NotificationService | None:
        result = await db.execute(
            select(NotificationService).where(
                NotificationService.notification_service_id == notification_service_id
            )
        )
        return result.scalar_one_or_none()

    async def count_services(self, db: AsyncSession) -> int:
        result = await db.execute(select(func.count()).select_from(NotificationService))
        return int(result.scalar_one() or 0)

    async def list_services(
        self,
        db: AsyncSession,
        *,
        page: int | None = None,
        limit: int | None = None,
    ) -> list[NotificationService]:
        query = select(NotificationService).order_by(
            NotificationService.notification_service_id.desc()
        )
        if page is not None and limit is not None:
            offset = (page - 1) * limit
            query = query.offset(offset).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def create_service(
        self, db: AsyncSession, service: NotificationService
    ) -> NotificationService:
        db.add(service)
        await db.flush()
        return service

    async def update_service(
        self, db: AsyncSession, service: NotificationService
    ) -> NotificationService:
        db.add(service)
        await db.flush()
        return service

    async def delete_service(self, db: AsyncSession, *, notification_service_id: int) -> int:
        result = await db.execute(
            delete(NotificationService).where(
                NotificationService.notification_service_id == notification_service_id
            )
        )
        await db.flush()
        return int(result.rowcount or 0)

    async def count_notifications_for_service_key(
        self, db: AsyncSession, *, service_key: str
    ) -> int:
        result = await db.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.service_key == service_key)
        )
        return int(result.scalar_one())

    async def delete_notifications_for_service_key(
        self, db: AsyncSession, *, service_key: str
    ) -> int:
        result = await db.execute(
            delete(Notification).where(Notification.service_key == service_key)
        )
        await db.flush()
        return int(result.rowcount or 0)

    async def list_service_keys_with_notification_logs(
        self, db: AsyncSession,
    ) -> set[str]:
        result = await db.execute(select(Notification.service_key).distinct())
        return {str(row) for row in result.scalars().all() if row}

    async def list_service_keys_used_in_event_bindings(
        self, db: AsyncSession,
    ) -> set[str]:
        stmt = text(
            """
            SELECT DISTINCT
                CASE
                    WHEN jsonb_typeof(elem) = 'string' THEN trim(both '"' from elem::text)
                    ELSE elem->>'service_key'
                END AS service_key
            FROM (
                SELECT notification_services::jsonb AS services FROM notification_events
                UNION ALL
                SELECT notification_services::jsonb AS services FROM engagement_notifications
            ) AS bindings,
            LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(bindings.services) = 'array' THEN bindings.services
                    ELSE '[]'::jsonb
                END
            ) AS elem
            WHERE COALESCE(
                CASE
                    WHEN jsonb_typeof(elem) = 'string' THEN trim(both '"' from elem::text)
                    ELSE elem->>'service_key'
                END,
                ''
            ) <> ''
            """
        )
        result = await db.execute(stmt)
        return {str(row) for row in result.scalars().all() if row}

    # ── Notification CRUD ───────────────────────────────────────────────

    async def create_notification(
        self, db: AsyncSession, notification: Notification
    ) -> Notification:
        db.add(notification)
        await db.flush()
        return notification

    async def get_notification_by_id(
        self, db: AsyncSession, *, notification_id: int
    ) -> Notification | None:
        result = await db.execute(
            select(Notification).where(Notification.notification_id == notification_id)
        )
        return result.scalar_one_or_none()

    async def get_notification_by_queue_id(
        self, db: AsyncSession, *, queue_id: str
    ) -> Notification | None:
        result = await db.execute(
            select(Notification).where(Notification.queue_id == queue_id)
        )
        return result.scalar_one_or_none()

    async def get_notification_by_whatsapp_message_id(
        self, db: AsyncSession, *, whatsapp_message_id: str
    ) -> Notification | None:
        wamid = (whatsapp_message_id or "").strip()
        if not wamid:
            return None
        result = await db.execute(
            select(Notification).where(Notification.whatsapp_message_id == wamid)
        )
        return result.scalar_one_or_none()

    async def find_recent_whatsapp_notification_by_recipient(
        self,
        db: AsyncSession,
        *,
        recipient_digits: str,
        dispatched_after: datetime,
    ) -> Notification | None:
        target = "".join(ch for ch in recipient_digits if ch.isdigit())
        if not target:
            return None

        result = await db.execute(
            select(Notification)
            .where(Notification.channel == "whatsapp")
            .where(Notification.status.in_(("pending", "sent")))
            .where(Notification.queue_id.isnot(None))
            .where(Notification.dispatched_at.isnot(None))
            .where(Notification.dispatched_at >= dispatched_after)
            .order_by(Notification.dispatched_at.desc())
            .limit(50)
        )
        candidates = list(result.scalars().all())
        if not candidates:
            return None

        user_ids: set[int] = set()
        for n in candidates:
            raw = n.user if isinstance(n.user, dict) else {}
            for uid in raw.get("user_ids") or []:
                if isinstance(uid, int):
                    user_ids.add(uid)

        users_by_id: dict[int, User] = {}
        if user_ids:
            users = await self.get_users_by_ids(db, user_ids=list(user_ids))
            users_by_id = {u.user_id: u for u in users}

        matches: list[Notification] = []
        for n in candidates:
            raw = n.user if isinstance(n.user, dict) else {}
            phones: list[str] = []
            for uid in raw.get("user_ids") or []:
                if isinstance(uid, int):
                    user = users_by_id.get(uid)
                    if user and user.phone:
                        phones.append(str(user.phone))
            for contact in raw.get("contacts") or []:
                if isinstance(contact, dict) and contact.get("phone"):
                    phones.append(str(contact["phone"]))

            for phone in phones:
                if normalize_whatsapp_phone(phone) == target:
                    matches.append(n)
                    break
                digits = "".join(ch for ch in phone if ch.isdigit())
                if digits == target:
                    matches.append(n)
                    break

        if not matches:
            return None
        if len(matches) > 1:
            logger.warning(
                "Multiple WhatsApp notifications match recipient %s; using most recent",
                target,
            )
        return matches[0]

    async def update_notification(
        self,
        db: AsyncSession,
        *,
        notification_id: int,
        values: dict,
    ) -> None:
        await db.execute(
            sql_update(Notification)
            .where(Notification.notification_id == notification_id)
            .values(**values)
        )
        await db.flush()

    async def list_stale_pending_notification_ids(
        self,
        db: AsyncSession,
        *,
        dispatched_before: datetime,
    ) -> list[int]:
        result = await db.execute(
            select(Notification.notification_id)
            .where(Notification.status == "pending")
            .where(Notification.dispatched_at.isnot(None))
            .where(Notification.dispatched_at < dispatched_before)
            .where(Notification.completed_at.is_(None))
            .order_by(Notification.notification_id.asc())
        )
        return [row[0] for row in result.all()]

    async def list_pending_completed_notification_ids(
        self,
        db: AsyncSession,
        *,
        dispatched_before: datetime,
    ) -> list[int]:
        """Pending rows that already have completed_at (out-of-order webhook downgrade)."""
        result = await db.execute(
            select(Notification.notification_id)
            .where(Notification.status == "pending")
            .where(Notification.dispatched_at.isnot(None))
            .where(Notification.dispatched_at < dispatched_before)
            .where(Notification.completed_at.isnot(None))
            .order_by(Notification.notification_id.asc())
        )
        return [row[0] for row in result.all()]

    async def heal_pending_completed_notifications(
        self,
        db: AsyncSession,
        *,
        dispatched_before: datetime,
        message: str,
    ) -> int:
        result = await db.execute(
            sql_update(Notification)
            .where(Notification.status == "pending")
            .where(Notification.dispatched_at.isnot(None))
            .where(Notification.dispatched_at < dispatched_before)
            .where(Notification.completed_at.isnot(None))
            .values(status="sent", message=message)
        )
        await db.flush()
        return int(result.rowcount or 0)

    async def expire_stale_pending_notifications(
        self,
        db: AsyncSession,
        *,
        dispatched_before: datetime,
        message: str,
    ) -> int:
        result = await db.execute(
            sql_update(Notification)
            .where(Notification.status == "pending")
            .where(Notification.dispatched_at.isnot(None))
            .where(Notification.dispatched_at < dispatched_before)
            .where(Notification.completed_at.is_(None))
            .values(status="failed", message=message)
        )
        await db.flush()
        return int(result.rowcount or 0)

    async def has_in_flight_pending_notification(
        self,
        db: AsyncSession,
        *,
        event_code: str,
        user_id: int,
        engagement_id: int,
        dispatched_after: datetime,
        service_key: str | None = None,
    ) -> bool:
        code = (event_code or "").strip()
        user_filter = cast(Notification.user, JSONB)["user_ids"].contains(
            type_coerce([user_id], JSONB)
        )
        base = [
            Notification.engagement_id == engagement_id,
            Notification.status == "pending",
            Notification.dispatched_at.isnot(None),
            Notification.dispatched_at >= dispatched_after,
            user_filter,
        ]
        if code:
            result = await db.execute(
                select(Notification.notification_id)
                .where(*base)
                .where(Notification.event_code == code)
                .limit(1)
            )
            if result.scalar_one_or_none() is not None:
                return True
        if service_key:
            legacy = await db.execute(
                select(Notification.notification_id)
                .where(*base)
                .where(Notification.service_key == service_key)
                .where(Notification.event_code.is_(None))
                .limit(1)
            )
            return legacy.scalar_one_or_none() is not None
        return False

    async def delete_notification(self, db: AsyncSession, *, notification_id: int) -> int:
        result = await db.execute(
            delete(Notification).where(Notification.notification_id == notification_id)
        )
        await db.flush()
        return int(result.rowcount or 0)

    async def delete_notifications(
        self, db: AsyncSession, *, notification_ids: list[int]
    ) -> list[int]:
        if not notification_ids:
            return []
        result = await db.execute(
            delete(Notification)
            .where(Notification.notification_id.in_(notification_ids))
            .returning(Notification.notification_id)
        )
        await db.flush()
        return list(result.scalars().all())

    def _apply_notification_list_filters(
        self,
        query,
        *,
        statuses: list[str] | None = None,
        service_key: str | None = None,
        event_code: str | None = None,
        channel: str | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        dispatched_from: datetime | None = None,
        dispatched_to: datetime | None = None,
        search: str | None = None,
    ):
        if statuses:
            query = query.where(Notification.status.in_(statuses))
        if service_key:
            query = query.where(Notification.service_key == service_key)
        if event_code:
            query = query.where(Notification.event_code == event_code)
        if channel:
            query = query.where(Notification.channel == channel)
        if user_id is not None:
            query = query.where(
                cast(Notification.user, JSONB)["user_ids"].contains(type_coerce([user_id], JSONB))
            )
        if engagement_id is not None:
            query = query.where(Notification.engagement_id == engagement_id)
        if dispatched_from is not None:
            query = query.where(Notification.dispatched_at >= dispatched_from)
        if dispatched_to is not None:
            query = query.where(Notification.dispatched_at <= dispatched_to)
        if search is not None and search.strip():
            pattern = ilike_pattern(search)
            full_name = func.trim(
                func.concat(
                    func.coalesce(User.first_name, ""),
                    " ",
                    func.coalesce(User.last_name, ""),
                )
            )
            user_match = exists(
                select(1).where(
                    and_(
                        cast(Notification.user, JSONB)["user_ids"].contains(
                            func.jsonb_build_array(User.user_id)
                        ),
                        or_(
                            User.first_name.ilike(pattern),
                            User.last_name.ilike(pattern),
                            full_name.ilike(pattern),
                            User.phone.ilike(pattern),
                        ),
                    )
                )
            )
            contacts_text = cast(cast(Notification.user, JSONB)["contacts"], String)
            query = query.where(
                or_(
                    Notification.message.ilike(pattern),
                    user_match,
                    contacts_text.ilike(pattern),
                )
            )
        return query

    async def list_notifications(
        self,
        db: AsyncSession,
        *,
        page: int,
        limit: int,
        statuses: list[str] | None = None,
        service_key: str | None = None,
        event_code: str | None = None,
        channel: str | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        dispatched_from: datetime | None = None,
        dispatched_to: datetime | None = None,
        search: str | None = None,
    ) -> list[Notification]:
        offset = (page - 1) * limit
        query = (
            select(Notification)
            .order_by(Notification.notification_id.desc())
            .offset(offset)
            .limit(limit)
        )
        query = self._apply_notification_list_filters(
            query,
            statuses=statuses,
            service_key=service_key,
            event_code=event_code,
            channel=channel,
            user_id=user_id,
            engagement_id=engagement_id,
            dispatched_from=dispatched_from,
            dispatched_to=dispatched_to,
            search=search,
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def count_notifications(
        self,
        db: AsyncSession,
        *,
        statuses: list[str] | None = None,
        service_key: str | None = None,
        event_code: str | None = None,
        channel: str | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        dispatched_from: datetime | None = None,
        dispatched_to: datetime | None = None,
        search: str | None = None,
    ) -> int:
        query = select(func.count()).select_from(Notification)
        query = self._apply_notification_list_filters(
            query,
            statuses=statuses,
            service_key=service_key,
            event_code=event_code,
            channel=channel,
            user_id=user_id,
            engagement_id=engagement_id,
            dispatched_from=dispatched_from,
            dispatched_to=dispatched_to,
            search=search,
        )
        result = await db.execute(query)
        return int(result.scalar_one())

    async def get_services_by_keys(
        self, db: AsyncSession, *, service_keys: list[str]
    ) -> list[NotificationService]:
        if not service_keys:
            return []
        result = await db.execute(
            select(NotificationService).where(NotificationService.service_key.in_(service_keys))
        )
        return list(result.scalars().all())

    async def get_engagements_by_ids(
        self, db: AsyncSession, *, engagement_ids: list[int]
    ) -> list[Engagement]:
        if not engagement_ids:
            return []
        result = await db.execute(
            select(Engagement).where(Engagement.engagement_id.in_(engagement_ids))
        )
        return list(result.scalars().all())

    # ── User & Assessment helpers ───────────────────────────────────────

    async def get_user_by_id(self, db: AsyncSession, *, user_id: int) -> User | None:
        result = await db.execute(select(User).where(User.user_id == user_id))
        return result.scalar_one_or_none()

    async def get_users_by_ids(self, db: AsyncSession, *, user_ids: list[int]) -> list[User]:
        if not user_ids:
            return []
        result = await db.execute(select(User).where(User.user_id.in_(user_ids)))
        return list(result.scalars().all())

    async def get_partners_by_phones(
        self, db: AsyncSession, *, phones: list[str]
    ) -> list[Partner]:
        cleaned = [p.strip() for p in phones if isinstance(p, str) and p.strip()]
        if not cleaned:
            return []
        result = await db.execute(select(Partner).where(Partner.phone.in_(cleaned)))
        return list(result.scalars().all())

    async def get_employees_by_phones(
        self, db: AsyncSession, *, phones: list[str]
    ) -> list[Employee]:
        cleaned = [p.strip() for p in phones if isinstance(p, str) and p.strip()]
        if not cleaned:
            return []
        result = await db.execute(select(Employee).where(Employee.phone.in_(cleaned)))
        return list(result.scalars().all())

    async def get_health_report_for_instance(
        self, db: AsyncSession, *, assessment_instance_id: int
    ) -> IndividualHealthReport | None:
        result = await db.execute(
            select(IndividualHealthReport)
            .where(IndividualHealthReport.assessment_instance_id == assessment_instance_id)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_health_reports_for_instances(
        self, db: AsyncSession, *, assessment_instance_ids: list[int]
    ) -> dict[int, IndividualHealthReport]:
        if not assessment_instance_ids:
            return {}
        result = await db.execute(
            select(IndividualHealthReport).where(
                IndividualHealthReport.assessment_instance_id.in_(assessment_instance_ids)
            )
        )
        reports = list(result.scalars().all())
        return {r.assessment_instance_id: r for r in reports if r.assessment_instance_id is not None}

    async def get_instance_for_user(
        self, db: AsyncSession, *, user_id: int, assessment_instance_id: int
    ) -> AssessmentInstance | None:
        result = await db.execute(
            select(AssessmentInstance)
            .where(AssessmentInstance.assessment_instance_id == assessment_instance_id)
            .where(AssessmentInstance.user_id == user_id)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_assessment_type_code_for_instance(
        self, db: AsyncSession, *, assessment_instance_id: int
    ) -> str | None:
        result = await db.execute(
            select(AssessmentPackage.assessment_type_code)
            .join(
                AssessmentInstance,
                AssessmentInstance.package_id == AssessmentPackage.package_id,
            )
            .where(AssessmentInstance.assessment_instance_id == assessment_instance_id)
            .limit(1)
        )
        code = result.scalar_one_or_none()
        return (str(code).strip() if code is not None else None) or None

    async def get_assessment_instance_by_record_id(
        self, db: AsyncSession, *, metsights_record_id: str
    ) -> AssessmentInstance | None:
        rid = (metsights_record_id or "").strip()
        if not rid:
            return None
        result = await db.execute(
            select(AssessmentInstance)
            .where(AssessmentInstance.metsights_record_id == rid)
            .limit(1)
        )
        return result.scalar_one_or_none()

    def _metsights_instance_base_query(self, *, user_id: int, engagement_id: int | None = None):
        """Shared filter for assessment instances for a user (optionally scoped to engagement)."""
        metsights_type_codes = ("1", "2")
        query = (
            select(AssessmentInstance)
            .join(AssessmentPackage, AssessmentPackage.package_id == AssessmentInstance.package_id)
            .where(AssessmentInstance.user_id == user_id)
        )
        if engagement_id is not None:
            query = query.where(AssessmentInstance.engagement_id == engagement_id)
        return query, metsights_type_codes

    async def get_metsights_instance_for_user_engagement(
        self, db: AsyncSession, *, user_id: int, engagement_id: int
    ) -> AssessmentInstance | None:
        """Pick the latest Metsights Basic/Pro instance for user + engagement."""
        base, metsights_type_codes = self._metsights_instance_base_query(
            user_id=user_id, engagement_id=engagement_id
        )
        result = await db.execute(
            base.where(AssessmentPackage.assessment_type_code.in_(metsights_type_codes))
            .order_by(AssessmentInstance.assessment_instance_id.desc())
            .limit(1)
        )
        instance = result.scalar_one_or_none()
        if instance is not None:
            return instance
        result = await db.execute(
            base.where(func.coalesce(AssessmentPackage.assessment_type_code, "") != "7")
            .order_by(AssessmentInstance.assessment_instance_id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest_metsights_instance_for_user(
        self, db: AsyncSession, *, user_id: int
    ) -> AssessmentInstance | None:
        """Pick the latest Metsights Basic/Pro instance for the user."""
        base, metsights_type_codes = self._metsights_instance_base_query(user_id=user_id)
        result = await db.execute(
            base.where(AssessmentPackage.assessment_type_code.in_(metsights_type_codes))
            .order_by(AssessmentInstance.assessment_instance_id.desc())
            .limit(1)
        )
        instance = result.scalar_one_or_none()
        if instance is not None:
            return instance
        result = await db.execute(
            base.where(func.coalesce(AssessmentPackage.assessment_type_code, "") != "7")
            .order_by(AssessmentInstance.assessment_instance_id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()
