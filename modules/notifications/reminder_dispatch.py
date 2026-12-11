"""Dispatch a scheduled reminder for one participant through the normal binding pipeline.

Reminder crons used to read engagement slots directly and always send to the participant,
ignoring each binding's recipient type and emit condition, and sending nothing for engagements
without their own slots (where the resolver would fall back to platform defaults). This helper
resolves bindings with ``BindingResolver`` and recipients with ``RecipientResolver`` (as
``NotificationEngine.emit`` does) while reporting a per-service outcome for the cron summary.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagement_notifications.service_config import (
    extract_service_keys,
    get_external_link_for_service,
)
from modules.notifications.binding_resolver import BindingResolver, ResolvedBinding
from modules.notifications.recipient_resolver import RecipientResolver
from modules.notifications.schemas import DispatchRequest, SessionDetails
from modules.notifications.service import NotificationsService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReminderOutcome:
    service_key: str
    recipient_type: str
    action: str  # "sent" | "failed" | "skipped"
    reason: str


def _exc_message(exc: BaseException) -> str:
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message.strip():
        return message
    return str(exc).strip() or type(exc).__name__


def reminder_context(
    *,
    user_id: int,
    engagement_id: int,
    booked_by_user_id: int | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {"user_id": user_id, "engagement_id": engagement_id}
    if booked_by_user_id is not None:
        ctx["booker_user_id"] = booked_by_user_id
    if extra:
        ctx.update(extra)
    return ctx


async def resolve_reminder_bindings(
    db: AsyncSession,
    *,
    event_code: str,
    engagement_id: int,
    context: dict[str, Any],
    binding_resolver: BindingResolver | None = None,
) -> list[ResolvedBinding]:
    resolver = binding_resolver or BindingResolver()
    return await resolver.resolve(db, event_code=event_code, engagement_id=engagement_id, context=context)


async def dispatch_reminder(
    db: AsyncSession,
    *,
    notifications_service: NotificationsService,
    event_code: str,
    engagement_id: int,
    context: dict[str, Any],
    session_details: SessionDetails | None = None,
    binding_resolver: BindingResolver | None = None,
    recipient_resolver: RecipientResolver | None = None,
    bindings: list[ResolvedBinding] | None = None,
) -> list[ReminderOutcome]:
    """Send ``event_code`` for one participant; empty list when no binding applies.

    Pass ``bindings`` when the caller already resolved them (to skip early without lab calls).
    """
    if bindings is None:
        bindings = await resolve_reminder_bindings(
            db,
            event_code=event_code,
            engagement_id=engagement_id,
            context=context,
            binding_resolver=binding_resolver,
        )
    recipients = recipient_resolver or RecipientResolver()
    outcomes: list[ReminderOutcome] = []
    for binding in bindings:
        emit_context = dict(context)
        if binding.recipient_type == "custom" and isinstance(binding.recipient_config, dict):
            contacts: list[dict] = []
            for phone in binding.recipient_config.get("phones") or []:
                if str(phone).strip():
                    contacts.append({"phone": str(phone).strip()})
            for email in binding.recipient_config.get("emails") or []:
                if str(email).strip():
                    contacts.append({"email": str(email).strip()})
            emit_context["custom_contacts"] = contacts
        target = await recipients.resolve(
            db,
            recipient_type=binding.recipient_type,
            context=emit_context,
            engagement_id=engagement_id,
            recipient_config=binding.recipient_config,
        )
        service_keys = extract_service_keys(binding.notification_services)
        if not target.user_ids and not target.contacts:
            for sk in service_keys:
                outcomes.append(
                    ReminderOutcome(sk, binding.recipient_type, "skipped", f"no recipients for '{binding.recipient_type}'")
                )
            continue
        contacts_only = binding.recipient_type == "payload"
        for sk in service_keys:
            external_link = get_external_link_for_service(binding.notification_services, sk)
            try:
                if target.user_ids and not contacts_only:
                    # One user per dispatch: each participant gets their own log row and dedup key.
                    for uid in target.user_ids:
                        await notifications_service.dispatch(
                            db,
                            payload=DispatchRequest(
                                service_key=sk,
                                event_code=event_code,
                                user_ids=[uid],
                                engagement_id=engagement_id,
                                session_details=session_details,
                                external_link=external_link,
                            ),
                            triggered_by_user_id=None,
                        )
                else:
                    await notifications_service.dispatch_to_contacts(
                        db,
                        service_key=sk,
                        contacts=target.contacts,
                        engagement_id=engagement_id,
                        event_code=event_code,
                        session_details=session_details,
                    )
                outcomes.append(ReminderOutcome(sk, binding.recipient_type, "sent", f"dispatched '{sk}'"))
            except Exception as exc:  # noqa: BLE001 - one failed service must not stop the cron
                reason = _exc_message(exc)
                logger.warning(
                    "Reminder dispatch failed: event=%s service_key=%s engagement_id=%s: %s",
                    event_code,
                    sk,
                    engagement_id,
                    reason,
                )
                outcomes.append(ReminderOutcome(sk, binding.recipient_type, "failed", reason))
    return outcomes
