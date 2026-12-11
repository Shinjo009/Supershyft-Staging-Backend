"""Tests for pretest blood-collection reminder dispatch."""

from __future__ import annotations

import json
from datetime import date, time

import pytest
from sqlalchemy import text

from modules.engagements.repository import EngagementsRepository
from modules.notifications.pretest_reminders import (
    dispatch_pretest_reminders,
    format_blood_collection_slot,
)
from modules.notifications.repository import NotificationsRepository
from modules.notifications.service import NotificationsService
from modules.users.models import User

from tests.modules.notifications.dispatch_mocks import patch_service_direct_deliver
from tests.modules.notifications.sql_helpers import (
    engagement_status_code,
    insert_participant_blood_slot,
)

PRETEST_WHATSAPP_KEY = "pretest-whatsapp-1-1-v1"
PRETEST_EMAIL_KEY = "pretest-email-1-1-v1"
DEFAULT_PRETEST_KEYS = f"{PRETEST_WHATSAPP_KEY},{PRETEST_EMAIL_KEY}"


async def _seed_dependencies(test_db_session) -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO assessment_packages (package_id, package_code, display_name, status) "
            "VALUES (1, 'PKG1', 'Test Package', 1) ON CONFLICT (package_id) DO NOTHING"
        )
    )
    await test_db_session.execute(
        text(
            "INSERT INTO diagnostic_package (diagnostic_package_id, package_name, diagnostic_provider, status) "
            "VALUES (1, 'Test Diagnostic', 'healthians', 1) ON CONFLICT (diagnostic_package_id) DO NOTHING"
        )
    )
    for service_key, channel, template_label in (
        (PRETEST_WHATSAPP_KEY, "whatsapp", "pretest-whatsapp-1+1-v1"),
        (PRETEST_EMAIL_KEY, "email", "pretest-email-1+1-v1"),
        ("custom-pretest-only", "email", "custom-pretest-only"),
    ):
        await test_db_session.execute(
            text(
                "INSERT INTO notification_services "
                "(service_key, display_name, channel, template_name, email_subject, email_body, is_active, require_blood_report_url, "
                "require_bio_ai_report_url, require_participant_detail, require_session_details) "
                "VALUES (:sk, :dn, :ch, :template_name, :email_subject, :email_body, true, false, false, false, true) "
                "ON CONFLICT (service_key) DO UPDATE SET is_active = true, require_session_details = true"
            ),
            {"sk": service_key, "dn": service_key, "ch": channel, "template_name": template_label, "email_subject": "Test", "email_body": "Test"},
        )
    await test_db_session.execute(
        text(
            "INSERT INTO engagement_types (code, display_name, is_active) "
            "VALUES ('bio_ai', 'BioAI', true) "
            "ON CONFLICT (code) DO UPDATE SET is_active = true"
        )
    )
    type_row = (
        await test_db_session.execute(
            text("SELECT id FROM engagement_types WHERE code = 'bio_ai'")
        )
    ).one()
    type_id = int(type_row[0])
    await test_db_session.commit()


async def _bind_pretest_services(
    test_db_session,
    *,
    engagement_id: int,
    service_keys: str = DEFAULT_PRETEST_KEYS,
) -> None:
    from tests.modules.notifications.notification_event_seed import upsert_engagement_notification

    await upsert_engagement_notification(
        test_db_session,
        engagement_id=engagement_id,
        event_code="reminders.pretest",
        service_keys=service_keys,
    )


async def _insert_engagement(
    test_db_session,
    *,
    engagement_id: int,
    engagement_code: str,
    status: str,
    bind_services: bool = True,
    service_keys: str = DEFAULT_PRETEST_KEYS,
) -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO engagements "
            "(engagement_id, engagement_name, engagement_code, engagement_type, assessment_package_id, "
            "diagnostic_package_id, city, slot_duration, start_date, end_date, status, organization_id) "
            f"VALUES ({engagement_id}, 'Camp {engagement_id}', '{engagement_code}', "
            "(SELECT id FROM engagement_types WHERE code = 'bio_ai'), 1, 1, 'BLR', 20, "
            f"'2026-06-01', '2026-06-30', {engagement_status_code(status)}, NULL)"
        )
    )
    if bind_services:
        await _bind_pretest_services(
            test_db_session, engagement_id=engagement_id, service_keys=service_keys
        )


async def _insert_participant(
    test_db_session,
    *,
    engagement_id: int,
    user_id: int,
    engagement_date: str,
    slot_start_time: str | None,
) -> None:
    test_db_session.add(
        User(user_id=user_id, age=30, phone=f"{user_id}000000000", status="active")
    )
    await test_db_session.flush()
    await insert_participant_blood_slot(
        test_db_session,
        engagement_id=engagement_id,
        user_id=user_id,
        collection_date=engagement_date,
        slot_start_time=slot_start_time,
    )



def _services():
    notifications_repository = NotificationsRepository()
    return (
        NotificationsService(notifications_repository),
        EngagementsRepository(),
    )


def test_format_blood_collection_slot():
    assert format_blood_collection_slot(time(8, 30)) == "8:30 AM"
    assert format_blood_collection_slot(time(14, 0)) == "2:00 PM"
    assert format_blood_collection_slot(None) == ""


@pytest.mark.asyncio
async def test_pretest_reminders_all_participants(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9601, engagement_code="ENG9601", status="running"
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9601,
        user_id=96011,
        engagement_date=collection_date,
        slot_start_time="08:30:00",
    )
    await _insert_participant(
        test_db_session,
        engagement_id=9601,
        user_id=96012,
        engagement_date=collection_date,
        slot_start_time="09:00:00",
    )
    await _insert_participant(
        test_db_session,
        engagement_id=9601,
        user_id=96013,
        engagement_date=collection_date,
        slot_start_time="10:00:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["matched"] == 3
    assert result["sent"] == 3
    assert result["skipped"] == 0
    assert result["failed"] == 0
    assert len(deliver_calls) == 6

    for call in deliver_calls:
        member = call["members"][0]
        assert "session_details" in member
        assert member["session_details"]["date"] == collection_date
        assert member["session_details"]["slot"]
        assert member["session_details"]["expert_type"] == "blood_collection"

    notification_count = (
        await test_db_session.execute(text("SELECT COUNT(*) FROM notifications"))
    ).scalar_one()
    assert notification_count == 6


@pytest.mark.asyncio
async def test_pretest_reminders_excludes_completed_engagements(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9603, engagement_code="ENG9603", status="completed"
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9603,
        user_id=96031,
        engagement_date=collection_date,
        slot_start_time="08:00:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_pretest_reminders_includes_scheduled_engagements(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9605, engagement_code="ENG9605", status="scheduled"
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9605,
        user_id=96051,
        engagement_date=collection_date,
        slot_start_time="08:00:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert result["skipped"] == 0
    assert result["failed"] == 0
    assert len(deliver_calls) == 2
    assert deliver_calls[0]["members"][0]["session_details"]["slot"] == "8:00 AM"


@pytest.mark.asyncio
async def test_pretest_reminders_dry_run_does_not_dispatch(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9604, engagement_code="ENG9604", status="running"
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9604,
        user_id=96041,
        engagement_date=collection_date,
        slot_start_time="08:00:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=True,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["dry_run"] is True
    assert len(deliver_calls) == 0

    notification_count = (
        await test_db_session.execute(text("SELECT COUNT(*) FROM notifications"))
    ).scalar_one()
    assert notification_count == 0


async def _bind_pretest_multichannel_slots(
    test_db_session,
    *,
    engagement_id: int,
) -> None:
    await test_db_session.execute(
        text(
            """
            INSERT INTO engagement_notifications (
                engagement_id, event_code, event_name, recipient_type, delivery_channel,
                notification_services
            )
            VALUES
            (
                :eid, 'reminders.pretest', 'Pretest', 'user', 'whatsapp',
                CAST(:wa AS jsonb)
            ),
            (
                :eid, 'reminders.pretest', 'Pretest', 'user', 'email',
                CAST(:em AS jsonb)
            )
            ON CONFLICT ON CONSTRAINT uq_engagement_notification_slot
            DO UPDATE SET notification_services = EXCLUDED.notification_services
            """
        ),
        {
            "eid": engagement_id,
            "wa": json.dumps([{"service_key": PRETEST_WHATSAPP_KEY}]),
            "em": json.dumps([{"service_key": PRETEST_EMAIL_KEY}]),
        },
    )


@pytest.mark.asyncio
async def test_pretest_reminder_list_excludes_unpaid_participant(test_db_session):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9612,
        engagement_code="ENG9612",
        status="running",
    )
    collection_date = "2026-06-02"
    await _insert_participant(
        test_db_session,
        engagement_id=9612,
        user_id=96121,
        engagement_date=collection_date,
        slot_start_time="08:00:00",
    )
    await test_db_session.execute(
        text(
            "UPDATE engagement_participants SET paid = false "
            "WHERE engagement_id = 9612 AND user_id = 96121"
        )
    )
    await test_db_session.commit()

    listed = await EngagementsRepository().list_participants_for_pretest_reminder(
        test_db_session,
        collection_date=date.fromisoformat(collection_date),
    )
    assert not any(p.user_id == 96121 and p.engagement_id == 9612 for p in listed)


@pytest.mark.asyncio
async def test_pretest_reminders_merges_multichannel_binding_slots(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9605,
        engagement_code="ENG9605",
        status="running",
        bind_services=False,
    )
    await _bind_pretest_multichannel_slots(test_db_session, engagement_id=9605)
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9605,
        user_id=96051,
        engagement_date=collection_date,
        slot_start_time="07:30:00",
    )
    await test_db_session.commit()

    repository = EngagementsRepository()
    participants = await repository.list_participants_for_pretest_reminder(
        test_db_session,
        collection_date=date.fromisoformat(collection_date),
    )
    assert len(participants) == 1
    assert len(participants[0].service_configs) == 2

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert result["notifications_sent"] == 2
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_pretest_reminders_one_user_id_per_dispatch(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9606, engagement_code="ENG9606", status="running"
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9606,
        user_id=96061,
        engagement_date=collection_date,
        slot_start_time="07:00:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert len(deliver_calls) == 2
    for call in deliver_calls:
        assert call["members"][0]["session_details"]["slot"] == "7:00 AM"
        assert len(call["members"]) == 1


@pytest.mark.asyncio
async def test_pretest_reminders_skips_when_no_keys_configured(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9607,
        engagement_code="ENG9607",
        status="running",
        bind_services=False,
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9607,
        user_id=96071,
        engagement_date=collection_date,
        slot_start_time="08:00:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    # NOT-3: engagements without their own slot are listed (platform defaults may apply);
    # with no binding anywhere the participant is skipped and nothing is sent.
    assert result["matched"] == 1
    assert result["sent"] == 0
    assert result["skipped"] == 1
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_pretest_reminders_single_custom_key(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9608,
        engagement_code="ENG9608",
        status="running",
        service_keys="custom-pretest-only",
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9608,
        user_id=96081,
        engagement_date=collection_date,
        slot_start_time="09:15:00",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 1
    assert deliver_calls[0]["members"][0]["session_details"]["slot"] == "9:15 AM"

    rows = (
        await test_db_session.execute(text("SELECT service_key FROM notifications"))
    ).all()
    assert len(rows) == 1
    assert rows[0].service_key == "custom-pretest-only"


@pytest.mark.asyncio
async def test_pretest_reminders_skips_missing_slot(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9609, engagement_code="ENG9609", status="running"
    )
    collection_date = "2026-06-02"
    as_of = date(2026, 6, 1)
    await _insert_participant(
        test_db_session,
        engagement_id=9609,
        user_id=96091,
        engagement_date=collection_date,
        slot_start_time=None,
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=as_of,
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 0
    assert result["skipped"] == 1
    assert len(deliver_calls) == 0
    assert result["details"][0]["reason"] == "missing slot_start_time for session_details"


async def _non_strict_platform_settings(test_db_session) -> None:
    await test_db_session.execute(text("DELETE FROM platform_settings"))
    await test_db_session.execute(
        text(
            "INSERT INTO platform_settings (settings_id, b2c_default_assessment_package_id, "
            "b2c_default_diagnostic_package_id, strict_engagement_notification_bindings) "
            "VALUES (1, 1, 1, false)"
        )
    )


@pytest.mark.asyncio
async def test_pretest_reminders_fall_back_to_platform_default_binding(test_db_session, monkeypatch):
    """NOT-3: an engagement without its own pretest slot gets the platform default reminder."""
    await _seed_dependencies(test_db_session)
    await _non_strict_platform_settings(test_db_session)
    await test_db_session.execute(text("DELETE FROM notification_events WHERE event_code = 'reminders.pretest'"))
    await test_db_session.execute(
        text(
            "INSERT INTO notification_events (event_code, event_name, recipient_type, delivery_channel, "
            "notification_services, engagement_type_id, condition_key) "
            "VALUES ('reminders.pretest', 'Pretest', 'user', 'whatsapp', CAST(:svc AS jsonb), NULL, 'default')"
        ),
        {"svc": json.dumps([{"service_key": PRETEST_WHATSAPP_KEY}])},
    )
    await _insert_engagement(
        test_db_session, engagement_id=9620, engagement_code="ENG9620", status="running", bind_services=False
    )
    await _insert_participant(
        test_db_session, engagement_id=9620, user_id=96201, engagement_date="2026-06-02", slot_start_time="08:00:00"
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)
    notifications_service, engagements_repository = _services()
    try:
        result = await dispatch_pretest_reminders(
            test_db_session,
            notifications_service=notifications_service,
            engagements_repository=engagements_repository,
            as_of=date(2026, 6, 1),
            dry_run=False,
        )
        await test_db_session.commit()
    finally:
        await test_db_session.execute(
            text("DELETE FROM notification_events WHERE event_code = 'reminders.pretest'")
        )
        await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 1


@pytest.mark.asyncio
async def test_pretest_reminders_respect_binding_recipient_type(test_db_session, monkeypatch):
    """NOT-3: a slot bound to custom contacts must not be sent to the participant."""
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session, engagement_id=9621, engagement_code="ENG9621", status="running", bind_services=False
    )
    await test_db_session.execute(
        text(
            "INSERT INTO engagement_notifications (engagement_id, event_code, event_name, recipient_type, "
            "delivery_channel, notification_services, recipient_config) "
            "VALUES (9621, 'reminders.pretest', 'Pretest', 'custom', 'whatsapp', CAST(:svc AS jsonb), "
            "CAST(:cfg AS jsonb))"
        ),
        {
            "svc": json.dumps([{"service_key": PRETEST_WHATSAPP_KEY}]),
            "cfg": json.dumps({"phones": ["9000011111"]}),
        },
    )
    await _insert_participant(
        test_db_session, engagement_id=9621, user_id=96211, engagement_date="2026-06-02", slot_start_time="08:00:00"
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)
    notifications_service, engagements_repository = _services()
    result = await dispatch_pretest_reminders(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        as_of=date(2026, 6, 1),
        dry_run=False,
    )
    await test_db_session.commit()

    assert result["sent"] == 1
    assert len(deliver_calls) == 1
    members = deliver_calls[0]["members"]
    assert [m.get("phone") for m in members] == ["9000011111"]
    assert all(m.get("user_id") != 96211 for m in members)
