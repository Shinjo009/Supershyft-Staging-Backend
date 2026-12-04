"""Unit tests for consultation confirmed notifications."""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text

from modules.engagements.enums import ConsultationMode
from modules.engagements.models import Engagement, EngagementParticipant
from modules.experts.models import ConsultationBooking, Expert
from modules.notifications.consultation_confirmed_notify import notify_participant_on_consultation_confirmed
from modules.notifications.context_builder import build_member_context
from modules.notifications.events_catalog import get_event
from modules.partners.models import Partner
from modules.users.models import User
from tests.helpers.engagement_types import engagement_type_id


SERVICE_KEY = "consultation-confirmed-whatsapp"


async def _seed_service(test_db_session) -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO notification_services "
            "(service_key, display_name, channel, template_name, email_subject, email_body, is_active, "
            "require_blood_report_url, require_bio_ai_report_url, require_participant_detail, require_session_details) "
            "VALUES (:sk, :dn, 'whatsapp', 'consultation-confirmed-v1', '', '', true, false, false, false, false) "
            "ON CONFLICT (service_key) DO UPDATE SET is_active = true"
        ),
        {"sk": SERVICE_KEY, "dn": SERVICE_KEY},
    )


async def _seed_global_binding(test_db_session) -> None:
    services = json.dumps([{"service_key": SERVICE_KEY, "external_link": None}])
    await test_db_session.execute(
        text(
            """
            INSERT INTO notification_events (
                event_code, event_name, recipient_type, delivery_channel,
                notification_services, condition_key
            )
            VALUES (
                'bookings.consultation.confirmed', 'Consultation confirmed', 'user', 'whatsapp',
                CAST(:services AS json), 'default'
            )
            ON CONFLICT ON CONSTRAINT uq_notification_events_binding DO NOTHING
            """
        ),
        {"services": services},
    )


@pytest.mark.asyncio
async def test_consultation_confirmed_emit_includes_consultation_block(test_db_session, monkeypatch):
    await _seed_service(test_db_session)
    await _seed_global_binding(test_db_session)
    consult_type_id = await engagement_type_id(test_db_session, "consultation")

    engagement = Engagement(
        engagement_id=99201,
        engagement_name="Confirm Notify Test",
        engagement_code="CNF01",
        engagement_type=consult_type_id,
        city="BLR",
        slot_duration=20,
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 1),
        status="running",
        consultations={"doctor": True},
        consultation_mode=ConsultationMode.online,
    )
    test_db_session.add(engagement)
    await test_db_session.flush()

    participant = User(
        user_id=5201,
        age=30,
        phone="5201000000",
        first_name="Pat",
        last_name="User",
        email="pat@example.com",
        status="active",
    )
    test_db_session.add(participant)

    partner = Partner(
        partner_id=5201,
        name="Dr Accept",
        phone="9995201000",
        email="dr@example.com",
        role="expert",
        status="active",
    )
    test_db_session.add(partner)

    expert = Expert(
        expert_id=5201,
        partner_id=5201,
        expert_type="doctor",
        specialization="General",
        status="active",
    )
    await test_db_session.flush()
    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=5201,
            engagement_id=99201,
            user_id=5201,
            booked_by_user_id=5201,
        )
    )
    await test_db_session.flush()
    test_db_session.add(expert)
    await test_db_session.flush()

    booking = ConsultationBooking(
        consultation_id=5201,
        engagement_participant_id=5201,
        expert_type="doctor",
        want=True,
        consultation_date=date(2026, 3, 15),
        consultation_slot="10:30",
        expert_id=5201,
    )
    test_db_session.add(booking)
    await test_db_session.commit()

    emit_mock = AsyncMock()
    engine_mock = type("Engine", (), {"emit": emit_mock})()
    monkeypatch.setattr(
        "modules.notifications.engine.get_notification_engine",
        lambda: engine_mock,
    )

    await notify_participant_on_consultation_confirmed(
        test_db_session,
        engagement=engagement,
        participant_user=participant,
        participant_user_id=5201,
        booking=booking,
        expert=expert,
    )

    emit_mock.assert_awaited_once()
    assert emit_mock.await_args.kwargs["event_code"] == "bookings.consultation.confirmed"
    ctx = emit_mock.await_args.kwargs["context"]
    assert ctx["participant_user_id"] == 5201
    assert ctx["consultation"]["expert_name"] == "Dr Accept"
    assert ctx["consultation"]["expert_type"] == "doctor"
    assert ctx["consultation"]["date"] == "2026-03-15"
    assert ctx["consultation"]["time"] == "10:30"
    assert ctx["session_details"].date == date(2026, 3, 15)


@pytest.mark.asyncio
async def test_consultation_confirmed_skips_without_expert_id(test_db_session, monkeypatch):
    emit_mock = AsyncMock()
    monkeypatch.setattr(
        "modules.notifications.engine.get_notification_engine",
        lambda: type("Engine", (), {"emit": emit_mock})(),
    )
    booking = ConsultationBooking(
        consultation_id=2,
        engagement_participant_id=1,
        expert_type="doctor",
        want=True,
        consultation_date=date(2026, 3, 15),
        consultation_slot="10:30",
        expert_id=None,
    )
    await notify_participant_on_consultation_confirmed(
        test_db_session,
        engagement=Engagement(engagement_id=1, engagement_name="x", engagement_code="x"),
        participant_user=User(user_id=1, age=20, phone="1", status="active"),
        participant_user_id=1,
        booking=booking,
        expert=Expert(expert_id=1, expert_type="doctor", specialization="x", status="active"),
    )
    emit_mock.assert_not_awaited()


def test_build_member_context_includes_consultation_from_member():
    member = {
        "first_name": "Pat",
        "last_name": "User",
        "phone": "5201000000",
        "email": "pat@example.com",
        "consultation": {
            "expert_type": "doctor",
            "expert_name": "Dr Accept",
            "date": "2026-03-15",
            "time": "10:30",
            "cabin": "",
            "meet_link": "",
        },
        "participant_details": {
            "name": "Pat User",
            "phone": "5201000000",
            "participant_user_id": "5201",
        },
    }
    ctx = build_member_context(member)
    assert ctx["consultation"]["expert_name"] == "Dr Accept"
    assert ctx["consultation"]["time"] == "10:30"


def test_events_catalog_consultation_confirmed_current():
    ev = get_event("bookings.consultation.confirmed")
    assert ev is not None
    assert ev.status == "current"
    assert "engagement" in ev.variable_groups