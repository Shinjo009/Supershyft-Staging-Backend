"""Engagement notifications repository."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagement_notifications.service_config import (
    NotificationServiceConfigItem,
    extract_service_keys,
    normalize_notification_services,
    prepare_notification_items_for_storage,
    serialize_for_db,
)
from modules.engagements.models import Engagement, EngagementNotification
from modules.notifications.bindings_repository import NotificationBindingsRepository
from modules.notifications.event_applicability import (
    EngagementNotificationProfile,
    list_applicable_event_codes,
    profile_from_engagement,
)
from modules.notifications.events_catalog import get_event, map_legacy_event_code
from modules.notifications.models import NotificationEventBinding, NotificationService

# Events crons and report loaders read service keys from engagement notification slots.
_ENGAGEMENT_SCOPED_EVENT_CODES = frozenset(
    {
        "reminders.pretest",
        "reminders.questionnaire_before",
        "reminders.questionnaire_after",
        "reminders.booking_guide",
        "reminders.consultation_guide",
        "reminders.consultation_ready_to_book",
        "reminders.consultation_reminder",
        "reports.blood_ready",
        "reports.bioai_ready",
        "reports.face_scan_ready",
        "users.onboarded",
    }
)


class EngagementNotificationsRepository:
    """Database queries for engagement notification binding slots."""

    def __init__(self) -> None:
        self._bindings_repo = NotificationBindingsRepository()

    async def list_for_engagement(
        self,
        db: AsyncSession,
        engagement_id: int,
    ) -> list[EngagementNotification]:
        query = (
            select(EngagementNotification)
            .where(EngagementNotification.engagement_id == engagement_id)
            .order_by(
                EngagementNotification.event_code.asc(),
                EngagementNotification.recipient_type.asc(),
                EngagementNotification.delivery_channel.asc(),
            )
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_slots_for_event(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        event_code: str,
    ) -> list[EngagementNotification]:
        normalized = map_legacy_event_code(event_code)
        query = (
            select(EngagementNotification)
            .where(EngagementNotification.engagement_id == engagement_id)
            .where(EngagementNotification.event_code == normalized)
            .order_by(EngagementNotification.id.asc())
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def get_slot_by_id(
        self, db: AsyncSession, slot_id: int
    ) -> EngagementNotification | None:
        return await db.get(EngagementNotification, slot_id)

    async def has_any_slots(self, db: AsyncSession, engagement_id: int) -> bool:
        result = await db.execute(
            select(EngagementNotification.id)
            .where(EngagementNotification.engagement_id == engagement_id)
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def get_for_engagement_and_event_code(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        event_code: str,
    ) -> EngagementNotification | None:
        slots = await self.list_slots_for_event(
            db, engagement_id=engagement_id, event_code=event_code
        )
        return slots[0] if slots else None

    async def get_services_for_engagement_event(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        event_code: str,
    ) -> list[str]:
        slots = await self.list_slots_for_event(
            db, engagement_id=engagement_id, event_code=event_code
        )
        keys: list[str] = []
        seen: set[str] = set()
        for slot in slots:
            for key in extract_service_keys(slot.notification_services):
                if key and key not in seen:
                    seen.add(key)
                    keys.append(key)
        return keys

    async def delete_slot(self, db: AsyncSession, slot_id: int) -> None:
        await db.execute(delete(EngagementNotification).where(EngagementNotification.id == slot_id))

    async def remove_service_from_slot(
        self,
        db: AsyncSession,
        slot_id: int,
        service_key: str,
    ) -> bool:
        """Remove one service_key from a slot; delete the slot if it was the last service."""
        slot = await self.get_slot_by_id(db, slot_id)
        if slot is None:
            return False
        key = (service_key or "").strip()
        if not key:
            return False
        prior = normalize_notification_services(slot.notification_services)
        remaining = [cfg for cfg in prior if cfg.service_key != key]
        if len(remaining) == len(prior):
            return False
        if not remaining:
            await self.delete_slot(db, slot_id)
            return True
        slot.notification_services = serialize_for_db(remaining)
        await db.flush()
        return True

    async def delete_slots_for_event(
        self, db: AsyncSession, *, engagement_id: int, event_code: str
    ) -> None:
        normalized = map_legacy_event_code(event_code)
        await db.execute(
            delete(EngagementNotification).where(
                EngagementNotification.engagement_id == engagement_id,
                EngagementNotification.event_code == normalized,
            )
        )

    async def upsert_binding_slot(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        event_code: str,
        recipient_type: str,
        delivery_channel: str,
        notification_services: list,
        event_name: str | None = None,
        recipient_config: dict | None = None,
        condition_key: str = "default",
        emit_condition: dict | None = None,
        source_binding_id: int | None = None,
        slot_id: int | None = None,
    ) -> EngagementNotification:
        normalized = map_legacy_event_code(event_code)
        ev = get_event(normalized)
        name = event_name or (ev.name if ev else normalized)
        channel = delivery_channel.strip().lower()
        ck = (condition_key or "default").strip() or "default"
        rt = recipient_type.strip()

        existing: EngagementNotification | None = None
        if slot_id is not None:
            existing = await self.get_slot_by_id(db, slot_id)
        if existing is None:
            result = await db.execute(
                select(EngagementNotification).where(
                    EngagementNotification.engagement_id == engagement_id,
                    EngagementNotification.event_code == normalized,
                    EngagementNotification.recipient_type == rt,
                    EngagementNotification.delivery_channel == channel,
                    EngagementNotification.condition_key == ck,
                )
            )
            existing = result.scalar_one_or_none()
        if existing is None:
            legacy = await db.execute(
                select(EngagementNotification)
                .where(
                    EngagementNotification.engagement_id == engagement_id,
                    EngagementNotification.event_code == normalized,
                    EngagementNotification.recipient_type == rt,
                )
                .limit(1)
            )
            legacy_row = legacy.scalar_one_or_none()
            if legacy_row is not None:
                legacy_ch = (legacy_row.delivery_channel or "whatsapp").strip().lower()
                legacy_ck = (legacy_row.condition_key or "default").strip() or "default"
                if legacy_ch == channel and legacy_ck == ck:
                    existing = legacy_row

        if existing is not None:
            existing.event_name = name
            existing.delivery_channel = channel
            existing.condition_key = ck
            if slot_id is None:
                from modules.engagement_notifications.service_config import (
                    merge_notification_service_configs,
                    normalize_notification_services,
                    serialize_for_db,
                )

                incoming = normalize_notification_services(notification_services)
                prior = normalize_notification_services(existing.notification_services)
                if existing.source_binding_id is None and source_binding_id is not None:
                    existing.notification_services = serialize_for_db(incoming)
                else:
                    existing.notification_services = serialize_for_db(
                        merge_notification_service_configs(prior, incoming)
                    )
            else:
                existing.notification_services = notification_services
            existing.recipient_config = recipient_config
            existing.emit_condition = emit_condition
            if source_binding_id is not None:
                existing.source_binding_id = source_binding_id
            await db.flush()
            return existing

        obj = EngagementNotification(
            engagement_id=engagement_id,
            event_code=normalized,
            event_name=name,
            recipient_type=rt,
            delivery_channel=channel,
            notification_services=notification_services,
            recipient_config=recipient_config,
            condition_key=ck,
            emit_condition=emit_condition,
            source_binding_id=source_binding_id,
        )
        db.add(obj)
        await db.flush()
        return obj

    async def upsert_for_engagement(
        self,
        db: AsyncSession,
        engagement_id: int,
        notifications: list[dict],
    ) -> list[EngagementNotification]:
        """Legacy bulk replace: one default slot per event (admin PUT)."""
        prepared = await prepare_notification_items_for_storage(db, notifications)
        await db.execute(
            delete(EngagementNotification).where(
                EngagementNotification.engagement_id == engagement_id
            )
        )
        result: list[EngagementNotification] = []
        for item in prepared:
            ev = get_event(item["event_code"])
            event_name = ev.name if ev else item["event_code"]
            recipient_type = (
                ev.default_recipients[0] if ev and ev.default_recipients else "user"
            )
            channel = "whatsapp"
            keys = extract_service_keys(item["notification_services"])
            if keys:
                svc_row = await db.execute(
                    select(NotificationService).where(NotificationService.service_key == keys[0])
                )
                svc = svc_row.scalar_one_or_none()
                if svc and svc.channel:
                    channel = str(svc.channel).lower()
            obj = EngagementNotification(
                engagement_id=engagement_id,
                event_code=item["event_code"],
                event_name=event_name,
                recipient_type=recipient_type,
                delivery_channel=channel,
                notification_services=item["notification_services"],
                condition_key="default",
            )
            db.add(obj)
            result.append(obj)
        await db.flush()
        return result

    async def _clone_global_row(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        row: NotificationEventBinding,
    ) -> EngagementNotification | None:
        configs = normalize_notification_services(row.notification_services)
        if not configs:
            return None
        keys = [c.service_key for c in configs if c.service_key]
        if not keys:
            return None
        svc_rows = await db.execute(
            select(NotificationService).where(NotificationService.service_key.in_(keys))
        )
        services_by_key = {s.service_key: s for s in svc_rows.scalars().all()}
        filtered: list[NotificationServiceConfigItem] = []
        for cfg in configs:
            sk = cfg.service_key
            svc = services_by_key.get(sk or "")
            if svc is None:
                continue
            link = cfg.external_link
            if svc.require_external_link and not (link and str(link).strip()):
                link = "https://app.supershyft.com"
            filtered.append(
                NotificationServiceConfigItem(
                    service_key=sk,
                    external_link=str(link).strip() if link else None,
                )
            )
        if not filtered:
            return None
        emit_cond = row.emit_condition if isinstance(row.emit_condition, dict) else None
        recipient_cfg = row.recipient_config if isinstance(row.recipient_config, dict) else None
        return await self.upsert_binding_slot(
            db,
            engagement_id=engagement_id,
            event_code=row.event_code,
            recipient_type=row.recipient_type,
            delivery_channel=row.delivery_channel,
            notification_services=serialize_for_db(filtered),
            event_name=row.event_name,
            recipient_config=recipient_cfg,
            condition_key=row.condition_key or "default",
            emit_condition=emit_cond,
            source_binding_id=row.id,
        )

    async def _add_missing_default_services(
        self,
        db: AsyncSession,
        *,
        slot: EngagementNotification,
        row: NotificationEventBinding,
    ) -> None:
        incoming = normalize_notification_services(row.notification_services)
        prior = normalize_notification_services(slot.notification_services)
        all_keys = {c.service_key for c in [*prior, *incoming] if c.service_key}
        if not all_keys:
            return
        known = await db.execute(
            select(NotificationService.service_key).where(NotificationService.service_key.in_(all_keys))
        )
        known_keys = set(known.scalars().all())
        # Keep every prior service that still exists (dangling keys from deleted services are
        # dropped); append default services the slot lacks.
        kept = [c for c in prior if c.service_key in known_keys]
        have = {c.service_key for c in kept}
        additions = [c for c in incoming if c.service_key in known_keys and c.service_key not in have]
        if len(kept) == len(prior) and not additions:
            return
        slot.notification_services = serialize_for_db([*kept, *additions])
        await db.flush()

    async def seed_from_global_defaults(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        profile: EngagementNotificationProfile,
        extra_event_codes: frozenset[str] | None = None,
    ) -> list[EngagementNotification]:
        """Clone global default bindings for each applicable event (idempotent per slot)."""
        codes = set(list_applicable_event_codes(profile))
        if extra_event_codes:
            codes |= set(extra_event_codes)

        existing_slots = await self.list_for_engagement(db, engagement_id)
        def _slot_key(s: EngagementNotification) -> tuple[str, str, str, str]:
            return (
                map_legacy_event_code(s.event_code),
                s.recipient_type,
                (s.delivery_channel or "whatsapp").strip().lower(),
                s.condition_key or "default",
            )

        existing_keys = {_slot_key(s) for s in existing_slots}
        existing_legacy = {(s.event_code, s.recipient_type) for s in existing_slots}

        engagement = await db.get(Engagement, engagement_id)
        type_id: int | None = None
        if engagement is not None and engagement.engagement_type is not None:
            type_id = int(engagement.engagement_type)

        created: list[EngagementNotification] = []
        for event_code in sorted(codes):
            # One query returns global (+ type-specific when typed) rows; the old code fetched
            # globals twice. Rows for the same slot are merged by upsert (services unioned).
            candidate_rows = await self._bindings_repo.list_for_event(
                db, event_code=event_code, engagement_type_id=type_id
            )
            for row in candidate_rows:
                normalized_code = map_legacy_event_code(row.event_code)
                slot_key = (
                    normalized_code,
                    row.recipient_type,
                    (row.delivery_channel or "whatsapp").strip().lower(),
                    row.condition_key or "default",
                )
                if slot_key in existing_keys:
                    already = next((s for s in existing_slots if _slot_key(s) == slot_key), None)
                    if already is not None:
                        # The engagement already has this slot (often customised by staff):
                        # only add default services it lacks; never replace its services,
                        # links, recipients or conditions.
                        await self._add_missing_default_services(db, slot=already, row=row)
                        continue
                obj = await self._clone_global_row(db, engagement_id=engagement_id, row=row)
                if obj is not None:
                    existing_keys.add(slot_key)
                    existing_legacy.add((normalized_code, row.recipient_type))
                    created.append(obj)
        return created

    async def populate_from_defaults(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
        engagement_type_id: int | None = None,
    ) -> list[EngagementNotification]:
        _ = engagement_type_id
        engagement = await db.get(Engagement, engagement_id)
        if engagement is None:
            return []
        profile = await profile_from_engagement(db, engagement)
        return await self.seed_from_global_defaults(db, engagement_id=engagement_id, profile=profile)

    async def list_defaults_for_type(
        self,
        db: AsyncSession,
        engagement_type_id: int,
    ) -> list[NotificationEventBinding]:
        return await self._bindings_repo.list_all(db, engagement_type_id=engagement_type_id)

    async def upsert_defaults(
        self,
        db: AsyncSession,
        engagement_type_id: int,
        defaults: list[dict],
    ) -> list[NotificationEventBinding]:
        prepared = await prepare_notification_items_for_storage(db, defaults)

        existing = await self._bindings_repo.list_all(db, engagement_type_id=engagement_type_id)
        for row in existing:
            await self._bindings_repo.delete(db, row.id)

        result: list[NotificationEventBinding] = []
        for item in prepared:
            ev = get_event(item["event_code"])
            event_name = ev.name if ev else item["event_code"]
            recipient = item.get("recipient_type") or (
                ev.default_recipients[0] if ev and ev.default_recipients else "user"
            )
            obj = await self._bindings_repo.create(
                db,
                event_code=item["event_code"],
                event_name=event_name,
                recipient_type=str(recipient),
                notification_services=item["notification_services"],
                engagement_type_id=engagement_type_id,
            )
            result.append(obj)
        return result
