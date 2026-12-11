"""NOT-1 (global + type-specific bindings double send) and NOT-8 (seeding overwrote custom slots)."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from modules.engagement_notifications.repository import EngagementNotificationsRepository
from modules.notifications.binding_resolver import BindingResolver


async def _service(session, key: str) -> None:
    await session.execute(
        text(
            """
            INSERT INTO notification_services (
                service_key, display_name, channel, template_name, email_subject, email_body, is_active
            )
            VALUES (:k, :k, 'whatsapp', :k, '', '', true)
            ON CONFLICT (service_key) DO NOTHING
            """
        ),
        {"k": key},
    )


async def _binding(session, *, event_code: str, services: list[str], type_id: int | None) -> None:
    await session.execute(
        text(
            """
            INSERT INTO notification_events (
                event_code, event_name, recipient_type, delivery_channel,
                notification_services, engagement_type_id, condition_key
            )
            VALUES (:ev, 'E', 'user', 'whatsapp', CAST(:svc AS jsonb), :etype, 'default')
            """
        ),
        {
            "ev": event_code,
            "svc": json.dumps([{"service_key": k} for k in services]),
            "etype": type_id,
        },
    )


def _keys(resolved) -> list[str]:
    return [s.get("service_key") for b in resolved for s in b.notification_services if isinstance(s, dict)]


@pytest.mark.asyncio
async def test_resolver_sends_shared_service_once_for_global_and_type_binding(test_db_session):
    from tests.helpers.engagement_types import engagement_type_id

    type_id = await engagement_type_id(test_db_session, "bio_ai")
    await test_db_session.execute(text("DELETE FROM notification_events WHERE event_code = 'users.onboarded'"))
    await _service(test_db_session, "not1-shared-wa")
    await _service(test_db_session, "not1-type-only-wa")
    await _binding(test_db_session, event_code="users.onboarded", services=["not1-shared-wa"], type_id=None)
    await _binding(
        test_db_session,
        event_code="users.onboarded",
        services=["not1-shared-wa", "not1-type-only-wa"],
        type_id=type_id,
    )
    await test_db_session.commit()

    resolved = await BindingResolver().resolve(
        test_db_session, event_code="users.onboarded", engagement_type_id=type_id
    )

    assert len(resolved) == 1
    assert sorted(_keys(resolved)) == ["not1-shared-wa", "not1-type-only-wa"]


@pytest.mark.asyncio
async def test_seed_keeps_customised_slot_and_only_adds_missing_defaults(test_db_session):
    from modules.engagements.models import Engagement
    from modules.notifications.event_applicability import profile_from_engagement
    from tests.helpers.engagement_types import engagement_type_id

    type_id = await engagement_type_id(test_db_session, "blood_test")
    eid = 88011
    await test_db_session.execute(
        text(
            """
            INSERT INTO engagements (
                engagement_id, engagement_name, engagement_code, engagement_type,
                assessment_package_id, diagnostic_package_id, city, slot_duration,
                start_date, end_date, status, blood_collection_type, payment_type, auto_booking
            )
            VALUES (
                :eid, 'Custom Seed', 'E2E88011', :etype, 1, 1, 'BLR', 20,
                '2026-12-01', '2026-12-01', 3, 'home_collection', 'paid_by_patient', true
            )
            ON CONFLICT (engagement_id) DO NOTHING
            """
        ),
        {"eid": eid, "etype": type_id},
    )
    await _service(test_db_session, "not8-custom-wa")
    await _service(test_db_session, "not8-default-wa")
    await test_db_session.execute(
        text("DELETE FROM notification_events WHERE event_code = 'bookings.blood_test.confirmed'")
    )
    await _binding(
        test_db_session,
        event_code="bookings.blood_test.confirmed",
        services=["not8-default-wa"],
        type_id=None,
    )
    custom_condition = {"field": "payment_type", "op": "eq", "value": "paid_by_patient"}
    custom_recipients = {"phones": ["9000000001"]}
    await test_db_session.execute(
        text(
            """
            INSERT INTO engagement_notifications (
                engagement_id, event_code, event_name, recipient_type, delivery_channel,
                notification_services, condition_key, emit_condition, recipient_config
            )
            VALUES (
                :eid, 'bookings.blood_test.confirmed', 'Confirmed', 'user', 'whatsapp',
                CAST(:svc AS jsonb), 'default', CAST(:cond AS jsonb), CAST(:rcfg AS jsonb)
            )
            """
        ),
        {
            "eid": eid,
            "svc": json.dumps([{"service_key": "not8-custom-wa", "external_link": "https://x.test/custom"}]),
            "cond": json.dumps(custom_condition),
            "rcfg": json.dumps(custom_recipients),
        },
    )
    await test_db_session.commit()

    repo = EngagementNotificationsRepository()
    engagement = await test_db_session.get(Engagement, eid)
    profile = await profile_from_engagement(test_db_session, engagement)
    await repo.seed_from_global_defaults(test_db_session, engagement_id=eid, profile=profile)
    await test_db_session.commit()

    slots = await repo.list_slots_for_event(
        test_db_session, engagement_id=eid, event_code="bookings.blood_test.confirmed"
    )
    assert len(slots) == 1
    slot = slots[0]
    services = {s["service_key"]: s for s in slot.notification_services}
    assert set(services) == {"not8-custom-wa", "not8-default-wa"}
    assert services["not8-custom-wa"].get("external_link") == "https://x.test/custom"
    assert slot.emit_condition == custom_condition
    assert slot.recipient_config == custom_recipients
