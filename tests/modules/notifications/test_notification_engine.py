"""NotificationEngine emit tests."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import text

from modules.notifications.binding_resolver import ResolvedBinding
from modules.notifications.engine import NotificationEngine


@pytest.mark.asyncio
async def test_emit_resolves_engagement_override(test_db_session):
    engine = NotificationEngine(
        binding_resolver=MagicMock(),
        recipient_resolver=MagicMock(),
        notifications_service=AsyncMock(),
        notifications_repository=AsyncMock(),
    )
    engine._binding_resolver.resolve = AsyncMock(
        return_value=[
            ResolvedBinding(
                recipient_type="user",
                notification_services=[{"service_key": "pretest-wa"}],
                event_name="Pretest",
            )
        ]
    )
    engine._recipient_resolver.resolve = AsyncMock(
        return_value=MagicMock(user_ids=[1], contacts=[])
    )
    svc = MagicMock()
    svc.is_active = True
    engine._notifications_repository.get_service_by_key = AsyncMock(return_value=svc)
    engine._notifications_service.dispatch = AsyncMock(return_value={"notification_id": 99})

    ids = await engine.emit(
        test_db_session,
        event_code="reminders.pretest",
        engagement_id=10,
        context={"user_id": 1},
    )
    assert ids == [99]
    engine._binding_resolver.resolve.assert_awaited_once()
    dispatch_call = engine._notifications_service.dispatch.await_args
    assert dispatch_call.kwargs["payload"].event_code == "reminders.pretest"


@pytest.mark.asyncio
async def test_emit_forwards_event_template_context_for_auto_booking_failed(test_db_session):
    engine = NotificationEngine(
        binding_resolver=MagicMock(),
        recipient_resolver=MagicMock(),
        notifications_service=AsyncMock(),
        notifications_repository=AsyncMock(),
    )
    engine._binding_resolver.resolve = AsyncMock(
        return_value=[
            ResolvedBinding(
                recipient_type="department",
                notification_services=[{"service_key": "system-auto-booking-failed-whatsapp"}],
                event_name="Auto booking failed",
            )
        ]
    )
    engine._recipient_resolver.resolve = AsyncMock(
        return_value=MagicMock(user_ids=[7], contacts=[])
    )
    svc = MagicMock()
    svc.is_active = True
    engine._notifications_repository.get_service_by_key = AsyncMock(return_value=svc)
    engine._notifications_service.dispatch = AsyncMock(return_value={"notification_id": 94385})

    ids = await engine.emit(
        test_db_session,
        event_code="system.auto_booking_failed",
        engagement_id=10,
        context={
            "user_id": 1,
            "emergency": {"title": "Auto booking failed", "summary": "boom"},
            "error": {"error_message": "401"},
            "provider": {"name": "healthians"},
        },
    )
    assert ids == [94385]
    payload = engine._notifications_service.dispatch.await_args.kwargs["payload"]
    assert payload.event_template_context == {
        "emergency": {"title": "Auto booking failed", "summary": "boom"},
        "error": {"error_message": "401"},
        "provider": {"name": "healthians"},
    }


@pytest.mark.asyncio
async def test_emit_payload_binding_uses_dispatch_to_contacts(test_db_session):
    engine = NotificationEngine(
        binding_resolver=MagicMock(),
        recipient_resolver=MagicMock(),
        notifications_service=AsyncMock(),
        notifications_repository=AsyncMock(),
    )
    engine._binding_resolver.resolve = AsyncMock(
        return_value=[
            ResolvedBinding(
                recipient_type="payload",
                notification_services=[{"service_key": "pay-wa"}],
                event_name="Payment completed",
                recipient_config={"payload_path": "booker.phone", "value_type": "phone"},
            )
        ]
    )
    engine._recipient_resolver.resolve = AsyncMock(
        return_value=MagicMock(user_ids=[], contacts=[{"phone": "9000000001"}])
    )
    svc = MagicMock()
    svc.is_active = True
    engine._notifications_repository.get_service_by_key = AsyncMock(return_value=svc)
    engine._notifications_service.dispatch_to_contacts = AsyncMock(return_value={"notification_id": 42})

    ids = await engine.emit(
        test_db_session,
        event_code="payments.completed",
        context={"booker": {"phone": "9000000001"}},
    )
    assert ids == [42]
    engine._notifications_service.dispatch_to_contacts.assert_awaited_once()
    engine._notifications_service.dispatch.assert_not_called()
    contacts_call = engine._notifications_service.dispatch_to_contacts.await_args
    assert contacts_call.kwargs["event_code"] == "payments.completed"


@pytest.mark.asyncio
async def test_emit_skips_email_otp_when_user_email_not_deliverable():
    engine = NotificationEngine(
        binding_resolver=MagicMock(),
        recipient_resolver=MagicMock(),
        notifications_service=AsyncMock(),
        notifications_repository=AsyncMock(),
    )
    engine._binding_resolver.resolve = AsyncMock(
        return_value=[
            ResolvedBinding(
                recipient_type="user",
                notification_services=[
                    {"service_key": "whatapi-otp"},
                    {"service_key": "email-otp"},
                ],
                event_name="OTP",
            )
        ]
    )
    engine._recipient_resolver.resolve = AsyncMock(
        return_value=MagicMock(user_ids=[1], contacts=[])
    )
    wa_svc = MagicMock()
    wa_svc.is_active = True
    wa_svc.channel = "whatsapp"
    email_svc = MagicMock()
    email_svc.is_active = True
    email_svc.channel = "email"

    async def _get_service(db, service_key):
        if service_key == "whatapi-otp":
            return wa_svc
        if service_key == "email-otp":
            return email_svc
        return None

    engine._notifications_repository.get_service_by_key = AsyncMock(side_effect=_get_service)
    user = MagicMock()
    user.email = "adi.family@example.com"
    engine._notifications_repository.get_users_by_ids = AsyncMock(return_value=[user])
    engine._notifications_service.dispatch = AsyncMock(return_value={"notification_id": 11})

    ids = await engine.emit(
        AsyncMock(),
        event_code="auth.otp_sent",
        context={"user_id": 1, "otp_notify_all_channels": True},
    )
    assert ids == [11]
    assert engine._notifications_service.dispatch.await_count == 1


@pytest.mark.asyncio
async def test_legacy_onboarding_maps_to_users_onboarded(test_db_session):
    from modules.notifications.events_catalog import map_legacy_event_code

    assert map_legacy_event_code("onboarding") == "users.onboarded"


@pytest.mark.asyncio
async def test_emit_returns_empty_when_no_bindings(caplog):
    engine = NotificationEngine(
        binding_resolver=MagicMock(),
        recipient_resolver=MagicMock(),
        notifications_service=AsyncMock(),
        notifications_repository=AsyncMock(),
    )
    engine._binding_resolver.resolve = AsyncMock(return_value=[])
    with caplog.at_level("WARNING"):
        ids = await engine.emit(
            AsyncMock(),
            event_code="system.emergency",
            context={},
        )
    assert ids == []
    assert any("no bindings configured" in record.message for record in caplog.records)
