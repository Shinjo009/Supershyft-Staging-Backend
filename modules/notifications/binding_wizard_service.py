"""Transactional save for admin notification binding wizard."""

from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.engagement_notifications.repository import EngagementNotificationsRepository
from modules.engagement_notifications.service_config import (
    NotificationServiceConfigItem,
    merge_notification_service_configs,
    normalize_notification_services,
    serialize_for_db,
)
from modules.notifications.binding_schemas import (
    EngagementNotificationWizardPayload,
    NotificationBindingResponse,
    WizardBindingPayload,
    WizardTemplateHeader,
    WizardTemplateSlot,
)
from modules.notifications.bindings_repository import NotificationBindingsRepository
from modules.notifications.bindings_service import NotificationBindingsService
from modules.notifications.events_catalog import get_event
from modules.notifications.models import NotificationService
from modules.notifications.repository import NotificationsRepository
from modules.notifications.emit_condition import (
    derive_binding_slot_key,
    validate_emit_condition,
)
from modules.notifications.payload_contact_catalog import (
    allows_payload_recipient,
    get_payload_contact_field,
)
from modules.notifications.variable_catalog import KNOWN_RECIPIENT_TYPES


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def derive_service_key(event_code: str, channel: str, *, suffix: int = 0) -> str:
    base = f"{_slug(event_code)}-{channel}"
    return base if suffix == 0 else f"{base}-{suffix}"


def build_template_variables(
    *,
    template_variables: dict | list | None,
    template_slots: list[WizardTemplateSlot] | None,
    template_header: WizardTemplateHeader | None = None,
) -> dict | list | None:
    if template_variables is not None:
        return template_variables
    out: dict = {}
    if template_slots:
        out["slots"] = [
            {
                "index": slot.index,
                "source": slot.source,
                **({"value": slot.value} if slot.value is not None else {}),
            }
            for slot in template_slots
        ]
    if template_header is not None:
        header: dict = {"source": template_header.source}
        if template_header.value is not None:
            header["value"] = template_header.value
        if template_header.filename_source:
            header["filename_source"] = template_header.filename_source
            if template_header.filename_value is not None:
                header["filename_value"] = template_header.filename_value
        out["header"] = header
    return out or None


class NotificationBindingWizardService:
    def __init__(
        self,
        *,
        bindings_repo: NotificationBindingsRepository | None = None,
        notifications_repo: NotificationsRepository | None = None,
        bindings_service: NotificationBindingsService | None = None,
        en_repo: EngagementNotificationsRepository | None = None,
    ) -> None:
        self._bindings_repo = bindings_repo or NotificationBindingsRepository()
        self._notifications_repo = notifications_repo or NotificationsRepository()
        self._bindings_service = bindings_service or NotificationBindingsService(self._bindings_repo)
        self._en_repo = en_repo or EngagementNotificationsRepository()

    def _validate_recipient(self, payload: WizardBindingPayload, ev) -> dict | None:
        rt = payload.recipient_type.strip()
        channel = payload.service.channel.strip().lower()
        if rt not in KNOWN_RECIPIENT_TYPES:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Unknown recipient_type '{rt}'",
            )
        if rt == "custom":
            cfg = payload.recipient_config
            if cfg is None or (not cfg.phones and not cfg.emails):
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Custom recipient requires at least one phone or email",
                )
            return {"phones": list(cfg.phones), "emails": list(cfg.emails)}
        if rt == "payload":
            if not allows_payload_recipient(ev.code):
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Payload recipient is only allowed for HTTP API events",
                )
            cfg = payload.recipient_config
            path = (cfg.payload_path if cfg else None) or ""
            path = path.strip()
            if not path:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Payload recipient requires payload_path in recipient_config",
                )
            field = get_payload_contact_field(ev.code, path)
            if field is None:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message=f"Unknown payload contact path '{path}' for event '{ev.code}'",
                )
            if channel == "whatsapp" and field.value_type != "phone":
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="WhatsApp bindings require a phone payload path",
                )
            if channel == "email" and field.value_type != "email":
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message="Email bindings require an email payload path",
                )
            return {"payload_path": field.path, "value_type": field.value_type}
        if rt not in ev.default_recipients and rt not in (
            "assistants",
            "departments",
            "departments.ops",
            "departments.tech",
            "departments.design",
            "departments.ops_camp_crew",
            "departments.expert_camp_crew",
            "payload",
        ):
            pass
        return None

    def _validate_emit_condition(
        self,
        payload: WizardBindingPayload,
        ev,
        *,
        recipient_config: dict | None,
    ) -> tuple[str, dict | None]:
        raw = None
        if payload.emit_condition is not None:
            raw = payload.emit_condition.model_dump(mode="json", exclude_none=True)
        validated = validate_emit_condition(raw, event_code=ev.code)
        slot_key = derive_binding_slot_key(
            validated,
            recipient_type=payload.recipient_type.strip(),
            recipient_config=recipient_config,
        )
        return slot_key, validated

    async def _ensure_service(
        self,
        db: AsyncSession,
        *,
        event_code: str,
        spec,
    ) -> NotificationService:
        if spec.notification_service_id is not None:
            svc = await self._notifications_repo.get_service_by_id(
                db, notification_service_id=spec.notification_service_id
            )
            if svc is None:
                raise AppError(status_code=404, error_code="NOT_FOUND", message="Service not found")
            svc.display_name = (spec.display_name or svc.display_name).strip()
            svc.channel = spec.channel
            svc.is_active = spec.is_active
            svc.template_name = spec.template_name
            svc.template_variables = build_template_variables(
                template_variables=spec.template_variables,
                template_slots=spec.template_slots,
                template_header=spec.template_header,
            )
            svc.email_subject = spec.email_subject
            svc.email_body = spec.email_body
            svc.email_html = spec.email_html
            await self._notifications_repo.update_service(db, svc)
            return svc

        key = (spec.service_key or "").strip()
        if not key:
            key = derive_service_key(event_code, spec.channel)
        attempt = 0
        while await self._notifications_repo.get_service_by_key(db, service_key=key):
            attempt += 1
            if attempt > 50:
                raise AppError(
                    status_code=409,
                    error_code="CONFLICT",
                    message="Could not allocate unique service_key",
                )
            key = derive_service_key(event_code, spec.channel, suffix=attempt)

        display_name = (spec.display_name or key).strip()
        svc = NotificationService(
            service_key=key,
            display_name=display_name,
            channel=spec.channel,
            is_active=spec.is_active,
            template_name=spec.template_name,
            template_variables=build_template_variables(
                template_variables=spec.template_variables,
                template_slots=spec.template_slots,
                template_header=spec.template_header,
            ),
            email_subject=spec.email_subject,
            email_body=spec.email_body,
            email_html=spec.email_html,
        )
        return await self._notifications_repo.create_service(db, svc)

    async def create_binding_wizard(
        self, db: AsyncSession, payload: WizardBindingPayload
    ) -> NotificationBindingResponse:
        ev = get_event(payload.event_code)
        if ev is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Unknown event_code '{payload.event_code}'",
            )
        recipient_config = self._validate_recipient(payload, ev)
        condition_key, emit_condition = self._validate_emit_condition(
            payload, ev, recipient_config=recipient_config
        )
        recipient_type = payload.recipient_type.strip()
        delivery_channel = payload.service.channel.strip().lower()
        svc = await self._ensure_service(db, event_code=payload.event_code, spec=payload.service)
        new_svc = NotificationServiceConfigItem(service_key=svc.service_key)
        existing = await self._bindings_repo.find_binding_by_slot(
            db,
            event_code=payload.event_code,
            recipient_type=recipient_type,
            engagement_type_id=payload.engagement_type_id,
            delivery_channel=delivery_channel,
            condition_key=condition_key,
        )
        if existing is not None:
            merged = merge_notification_service_configs(
                normalize_notification_services(existing.notification_services),
                [new_svc],
            )
            row = await self._bindings_repo.update(
                db,
                existing,
                notification_services=serialize_for_db(merged),
                delivery_channel=delivery_channel,
                recipient_config=recipient_config if recipient_config is not None else None,
                condition_key=condition_key,
                emit_condition=emit_condition,
            )
            return self._bindings_service._to_response(row)

        row = await self._bindings_repo.create(
            db,
            event_code=payload.event_code,
            event_name=ev.name,
            recipient_type=recipient_type,
            delivery_channel=delivery_channel,
            notification_services=serialize_for_db([new_svc]),
            engagement_type_id=payload.engagement_type_id,
            recipient_config=recipient_config,
            condition_key=condition_key,
            emit_condition=emit_condition,
        )
        return self._bindings_service._to_response(row)

    async def update_binding_wizard(
        self, db: AsyncSession, binding_id: int, payload: WizardBindingPayload
    ) -> NotificationBindingResponse:
        row = await self._bindings_repo.get_by_id(db, binding_id)
        if row is None:
            raise AppError(status_code=404, error_code="NOT_FOUND", message="Binding not found")
        ev = get_event(payload.event_code)
        if ev is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Unknown event_code '{payload.event_code}'",
            )
        recipient_config = self._validate_recipient(payload, ev)
        condition_key, emit_condition = self._validate_emit_condition(
            payload, ev, recipient_config=recipient_config
        )
        delivery_channel = payload.service.channel.strip().lower()
        svc = await self._ensure_service(db, event_code=payload.event_code, spec=payload.service)
        updated = await self._bindings_repo.update(
            db,
            row,
            event_name=ev.name,
            recipient_type=payload.recipient_type.strip(),
            delivery_channel=delivery_channel,
            notification_services=serialize_for_db(
                [NotificationServiceConfigItem(service_key=svc.service_key)]
            ),
            recipient_config=recipient_config,
            condition_key=condition_key,
            emit_condition=emit_condition,
        )
        if payload.engagement_type_id is not None:
            updated.engagement_type_id = payload.engagement_type_id
            await db.flush()
        return self._bindings_service._to_response(updated)

    def _validate_engagement_recipient(
        self, payload: EngagementNotificationWizardPayload, ev
    ) -> dict | None:
        binding = WizardBindingPayload(
            event_code=payload.event_code,
            recipient_type=payload.recipient_type,
            recipient_config=payload.recipient_config,
            engagement_type_id=None,
            emit_condition=payload.emit_condition,
            service=payload.service,
        )
        return self._validate_recipient(binding, ev)

    async def save_engagement_wizard(
        self,
        db: AsyncSession,
        engagement_id: int,
        payload: EngagementNotificationWizardPayload,
    ) -> dict:
        ev = get_event(payload.event_code)
        if ev is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Unknown event_code '{payload.event_code}'",
            )
        recipient_config = self._validate_engagement_recipient(payload, ev)
        binding_payload = WizardBindingPayload(
            event_code=payload.event_code,
            recipient_type=payload.recipient_type,
            recipient_config=payload.recipient_config,
            engagement_type_id=None,
            emit_condition=payload.emit_condition,
            service=payload.service,
        )
        condition_key, emit_condition = self._validate_emit_condition(
            binding_payload, ev, recipient_config=recipient_config
        )
        recipient_type = payload.recipient_type.strip()
        delivery_channel = payload.service.channel.strip().lower()
        svc = await self._ensure_service(db, event_code=payload.event_code, spec=payload.service)
        incoming = [NotificationServiceConfigItem(service_key=svc.service_key)]
        configs = serialize_for_db(incoming)
        if payload.engagement_binding_id:
            from modules.engagement_notifications.service_config import (
                normalize_notification_services,
                replace_or_merge_service_config,
            )

            existing = await self._en_repo.get_slot_by_id(db, payload.engagement_binding_id)
            if existing is not None and existing.engagement_id == engagement_id:
                prior = normalize_notification_services(existing.notification_services)
                merged = replace_or_merge_service_config(prior, incoming)
                configs = serialize_for_db(merged)
        row = await self._en_repo.upsert_binding_slot(
            db,
            engagement_id=engagement_id,
            event_code=payload.event_code,
            recipient_type=recipient_type,
            delivery_channel=delivery_channel,
            notification_services=configs,
            event_name=ev.name,
            recipient_config=recipient_config,
            condition_key=condition_key,
            emit_condition=emit_condition,
            slot_id=payload.engagement_binding_id,
        )
        slots = await self._en_repo.list_for_engagement(db, engagement_id)
        return {
            "engagement_id": engagement_id,
            "binding_id": row.id,
            "notifications": len(slots),
        }
