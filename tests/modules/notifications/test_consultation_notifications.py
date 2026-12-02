"""Tests for consultation readiness notification dispatch."""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import text

from modules.engagements.repository import EngagementsRepository
from modules.notifications.consultation_notifications import dispatch_consultation_notifications
from modules.notifications.repository import NotificationsRepository
from modules.notifications.service import NotificationsService
from modules.reports.models import IndividualHealthReport
from modules.users.models import User
from tests.helpers.archived_blood_report import default_archived_blood_report_url
from tests.modules.notifications.dispatch_mocks import patch_service_direct_deliver
from tests.modules.notifications.sql_helpers import engagement_status_code, insert_participant_blood_slot

CONSULT_WHATSAPP_KEY = "consult-whatsapp"
CONSULT_EMAIL_KEY = "consult-email"
DEFAULT_CONSULT_KEYS = f"{CONSULT_WHATSAPP_KEY},{CONSULT_EMAIL_KEY}"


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
        (CONSULT_WHATSAPP_KEY, "whatsapp", "consult-whatsapp"),
        (CONSULT_EMAIL_KEY, "email", "consult-email"),
    ):
        await test_db_session.execute(
            text(
                "INSERT INTO notification_services "
                "(service_key, display_name, channel, template_name, email_subject, email_body, is_active, require_blood_report_url, "
                "require_bio_ai_report_url, require_participant_detail) "
                "VALUES (:sk, :dn, :ch, :template_name, :email_subject, :email_body, true, false, false, false) "
                "ON CONFLICT (service_key) DO UPDATE SET is_active = true"
            ),
            {"sk": service_key, "dn": service_key, "ch": channel, "template_name": template_label, "email_subject": "Test", "email_body": "Test"},
        )
    for code, display_name in (
        ("bio_ai_with_consultation", "BioAI with Consultation"),
        ("blood_test_with_consultation", "Blood Test with Consultation"),
        ("bio_ai", "BioAI"),
        ("consultation", "Consultation"),
    ):
        await test_db_session.execute(
            text(
                "INSERT INTO engagement_types (code, display_name, is_active) "
                "VALUES (:code, :display_name, true) "
                "ON CONFLICT (code) DO UPDATE SET display_name = EXCLUDED.display_name, is_active = true"
            ),
            {"code": code, "display_name": display_name},
        )
    await test_db_session.commit()


async def _type_id(test_db_session, type_code: str) -> int:
    row = (
        await test_db_session.execute(
            text("SELECT id FROM engagement_types WHERE code = :code"),
            {"code": type_code},
        )
    ).one()
    return int(row[0])


async def _insert_slot_detail(
    test_db_session,
    *,
    slot_detail_id: int,
    slot_detail: dict,
) -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO engagement_slot_info (slot_detail_id, slot_detail) "
            "VALUES (:sid, CAST(:detail AS jsonb))"
        ),
        {"sid": slot_detail_id, "detail": json.dumps(slot_detail)},
    )


async def _insert_engagement(
    test_db_session,
    *,
    engagement_id: int,
    engagement_code: str,
    status: str,
    engagement_type: str = "bio_ai_with_consultation",
    blood_collection_type: str = "home_collection",
    consultations: dict | None = None,
    service_keys: str | None = DEFAULT_CONSULT_KEYS,
    consultation_mode: str | None = None,
    organization_id: int | None = None,
    slot_detail_id: int | None = None,
) -> None:
    type_id = await _type_id(test_db_session, engagement_type)
    await test_db_session.execute(
        text(
            "INSERT INTO engagements "
            "(engagement_id, engagement_name, engagement_code, engagement_type, assessment_package_id, "
            "diagnostic_package_id, city, slot_duration, start_date, end_date, status, "
            "organization_id, blood_collection_type, consultations, consultation_mode, slot_detail_id) "
            "VALUES (:eid, :name, :code, :type_id, 1, 1, 'BLR', 20, "
            "'2026-06-01', '2026-06-30', :status, :org_id, :collection_type, "
            "CAST(:consultations AS jsonb), CAST(:consultation_mode AS consultation_mode_enum), :slot_detail_id)"
        ),
        {
            "eid": engagement_id,
            "name": f"Camp {engagement_id}",
            "code": engagement_code,
            "type_id": type_id,
            "status": engagement_status_code(status),
            "org_id": organization_id,
            "collection_type": blood_collection_type,
            "consultations": json.dumps(consultations) if consultations is not None else None,
            "consultation_mode": consultation_mode,
            "slot_detail_id": slot_detail_id,
        },
    )
    if service_keys:
        from tests.modules.notifications.notification_event_seed import upsert_engagement_notification

        await upsert_engagement_notification(
            test_db_session,
            engagement_id=engagement_id,
            event_code="reminders.consultation_ready_to_book",
            service_keys=service_keys,
        )


async def _mark_blood_ready(
    test_db_session,
    *,
    participant_id: int,
    ready: bool = True,
) -> None:
    if ready:
        await test_db_session.execute(
            text(
                "UPDATE participant_blood_bookings "
                "SET blood_report_raw = CAST(:raw AS jsonb), "
                "    diagnostic_report_url = :url "
                "WHERE engagement_participant_id = :pid"
            ),
            {
                "pid": participant_id,
                "raw": json.dumps({"hemoglobin": 14}),
                "url": default_archived_blood_report_url(),
            },
        )
        return
    await test_db_session.execute(
        text(
            "UPDATE participant_blood_bookings "
            "SET blood_report_raw = NULL, diagnostic_report_url = NULL "
            "WHERE engagement_participant_id = :pid"
        ),
        {"pid": participant_id},
    )


async def _insert_participant(
    test_db_session,
    *,
    engagement_id: int,
    user_id: int,
    engagement_date: str = "2026-06-02",
    blood_ready: bool = False,
    paid: bool = True,
) -> int:
    test_db_session.add(
        User(user_id=user_id, age=30, phone=f"{user_id}000000000", status="active")
    )
    await test_db_session.flush()
    participant_id = await insert_participant_blood_slot(
        test_db_session,
        engagement_id=engagement_id,
        user_id=user_id,
        collection_date=engagement_date,
        slot_start_time="08:30:00",
    )
    await test_db_session.execute(
        text(
            "UPDATE engagement_participants SET paid = :paid "
            "WHERE engagement_participant_id = :pid"
        ),
        {"paid": paid, "pid": participant_id},
    )
    if blood_ready:
        await _mark_blood_ready(test_db_session, participant_id=participant_id, ready=True)
    return participant_id


async def _insert_consultation_booking(
    test_db_session,
    *,
    consultation_id: int,
    participant_id: int,
    expert_type: str,
    want: bool,
    consultation_date: str | None = None,
    consultation_slot: str | None = None,
    consultation_cabin: str | None = None,
) -> None:
    await test_db_session.execute(
        text(
            "INSERT INTO consultation_bookings "
            "(consultation_id, engagement_participant_id, expert_type, want, "
            "consultation_date, consultation_slot, consultation_cabin) "
            "VALUES (:cid, :pid, :etype, :want, :cdate, :cslot, :ccabin)"
        ),
        {
            "cid": consultation_id,
            "pid": participant_id,
            "etype": expert_type,
            "want": want,
            "cdate": date.fromisoformat(consultation_date) if consultation_date else None,
            "cslot": consultation_slot,
            "ccabin": consultation_cabin,
        },
    )
    await test_db_session.execute(
        text(
            "UPDATE engagement_participants "
            "SET consultation_booking_ids = array_append(COALESCE(consultation_booking_ids, ARRAY[]::integer[]), :cid) "
            "WHERE engagement_participant_id = :pid"
        ),
        {"cid": consultation_id, "pid": participant_id},
    )


async def _insert_bioai_ihr(
    test_db_session,
    *,
    report_id: int,
    user_id: int,
    engagement_id: int,
    ready: bool = True,
) -> None:
    test_db_session.add(
        IndividualHealthReport(
            report_id=report_id,
            user_id=user_id,
            engagement_id=engagement_id,
            reports={"summary": "ok"} if ready else None,
            report_url="https://example.com/bioai.pdf" if ready else None,
        )
    )


def _services():
    return NotificationsService(NotificationsRepository()), EngagementsRepository()


@pytest.mark.asyncio
async def test_consultation_notifications_blood_ready_with_no_bookings(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9701,
        engagement_code="ENG9701",
        status="running",
        engagement_type="bio_ai_with_consultation",
        consultations={"doctor": True, "nutritionist": True},
    )
    await _insert_participant(test_db_session, engagement_id=9701, user_id=97011, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9701,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert result["skipped"] == 0
    assert result["failed"] == 0
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_engagement_id_filter(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    for engagement_id, user_id in ((9720, 97201), (9721, 97211)):
        await _insert_engagement(
            test_db_session,
            engagement_id=engagement_id,
            engagement_code=f"ENG{engagement_id}",
            status="running",
            engagement_type="bio_ai_with_consultation",
            consultations={"doctor": True},
        )
        await _insert_participant(
            test_db_session, engagement_id=engagement_id, user_id=user_id, blood_ready=True
        )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9720,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert result["failed"] == 0
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_blood_ready_for_camp_collection(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9702,
        engagement_code="ENG9702",
        status="running",
        engagement_type="blood_test_with_consultation",
        blood_collection_type="camp_collection",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9702, user_id=97021, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9702,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_skips_scheduled_engagement(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9730,
        engagement_code="ENG9730",
        status="scheduled",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9730, user_id=97301, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9730,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_skips_when_unpaid(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9731,
        engagement_code="ENG9731",
        status="running",
        consultations={"doctor": True},
    )
    await _insert_participant(
        test_db_session, engagement_id=9731, user_id=97311, blood_ready=True, paid=False
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9731,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert result["sent"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_online_does_not_require_slot_detail(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9732,
        engagement_code="ENG9732",
        status="running",
        consultation_mode="online",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9732, user_id=97321, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9732,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_offline_requires_consultation_enabled(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_slot_detail(
        test_db_session,
        slot_detail_id=9733,
        slot_detail={"consultation": {"is_enable": False}},
    )
    await _insert_engagement(
        test_db_session,
        engagement_id=9733,
        engagement_code="ENG9733",
        status="running",
        consultation_mode="offline",
        slot_detail_id=9733,
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9733, user_id=97331, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9733,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_offline_sends_when_consultation_enabled(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_slot_detail(
        test_db_session,
        slot_detail_id=9734,
        slot_detail={"consultation": {"is_enable": True}},
    )
    await _insert_engagement(
        test_db_session,
        engagement_id=9734,
        engagement_code="ENG9734",
        status="running",
        consultation_mode="offline",
        slot_detail_id=9734,
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9734, user_id=97341, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9734,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_skips_when_all_offered_types_are_booked(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9703,
        engagement_code="ENG9703",
        status="running",
        consultations={"doctor": True, "nutritionist": True},
    )
    participant_id = await _insert_participant(
        test_db_session, engagement_id=9703, user_id=97031, blood_ready=True
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97031,
        participant_id=participant_id,
        expert_type="doctor",
        want=True,
        consultation_date="2026-06-10",
        consultation_slot="10:00:00",
        consultation_cabin="cabin-a",
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97032,
        participant_id=participant_id,
        expert_type="nutritionist",
        want=True,
        consultation_date="2026-06-11",
        consultation_slot="11:00:00",
        consultation_cabin="cabin-b",
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9703,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_sends_when_want_true_but_slot_cabin_date_null(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9710,
        engagement_code="ENG9710",
        status="running",
        consultations={"doctor": True, "nutritionist": True},
    )
    participant_id = await _insert_participant(
        test_db_session, engagement_id=9710, user_id=97101, blood_ready=True
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97101,
        participant_id=participant_id,
        expert_type="doctor",
        want=True,
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97102,
        participant_id=participant_id,
        expert_type="nutritionist",
        want=True,
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9710,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert result["skipped"] == 0
    assert result["failed"] == 0
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_sends_when_one_offered_type_is_still_unscheduled(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9711,
        engagement_code="ENG9711",
        status="running",
        consultations={"doctor": True, "nutritionist": True},
    )
    participant_id = await _insert_participant(
        test_db_session, engagement_id=9711, user_id=97111, blood_ready=True
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97111,
        participant_id=participant_id,
        expert_type="doctor",
        want=True,
        consultation_date="2026-06-10",
        consultation_slot="10:00:00",
        consultation_cabin="cabin-a",
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97112,
        participant_id=participant_id,
        expert_type="nutritionist",
        want=True,
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9711,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_sends_when_any_offered_type_has_want_false(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9704,
        engagement_code="ENG9704",
        status="running",
        consultations={"doctor": True, "nutritionist": True},
    )
    participant_id = await _insert_participant(
        test_db_session, engagement_id=9704, user_id=97041, blood_ready=True
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97041,
        participant_id=participant_id,
        expert_type="doctor",
        want=True,
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97042,
        participant_id=participant_id,
        expert_type="nutritionist",
        want=False,
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9704,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_ignores_non_offered_false_booking(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9705,
        engagement_code="ENG9705",
        status="running",
        consultations={"doctor": True},
    )
    participant_id = await _insert_participant(
        test_db_session, engagement_id=9705, user_id=97051, blood_ready=True
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97051,
        participant_id=participant_id,
        expert_type="doctor",
        want=True,
        consultation_date="2026-06-10",
        consultation_slot="10:00:00",
        consultation_cabin="cabin-a",
    )
    await _insert_consultation_booking(
        test_db_session,
        consultation_id=97052,
        participant_id=participant_id,
        expert_type="nutritionist",
        want=False,
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9705,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_skips_when_report_not_ready(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9706,
        engagement_code="ENG9706",
        status="running",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9706, user_id=97061, blood_ready=False)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9706,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_dry_run_does_not_dispatch(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9707,
        engagement_code="ENG9707",
        status="running",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9707, user_id=97071, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=True,
        engagement_id=9707,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 0
    assert result["dry_run"] is True
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_skips_already_sent(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9708,
        engagement_code="ENG9708",
        status="running",
        consultations={"doctor": True},
        service_keys=CONSULT_WHATSAPP_KEY,
    )
    await _insert_participant(test_db_session, engagement_id=9708, user_id=97081, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    first = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9708,
    )
    await test_db_session.commit()
    assert first["sent"] == 1
    assert len(deliver_calls) == 1

    await test_db_session.execute(
        text("UPDATE notifications SET status = 2 WHERE engagement_id = 9708")
    )
    await test_db_session.commit()

    deliver_calls.clear()
    second = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9708,
    )
    await test_db_session.commit()

    assert second["matched"] == 1
    assert second["sent"] == 0
    assert second["skipped"] == 1
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_skips_wrong_engagement_type(test_db_session, monkeypatch):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9709,
        engagement_code="ENG9709",
        status="running",
        engagement_type="bio_ai",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9709, user_id=97091, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9709,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0


@pytest.mark.asyncio
async def test_consultation_notifications_sends_when_blood_ready_but_bioai_not_ready(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9712,
        engagement_code="ENG9712",
        status="running",
        engagement_type="bio_ai_with_consultation",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9712, user_id=97121, blood_ready=True)
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9712,
    )
    await test_db_session.commit()

    assert result["matched"] == 1
    assert result["sent"] == 1
    assert len(deliver_calls) == 2


@pytest.mark.asyncio
async def test_consultation_notifications_skips_when_bioai_ready_but_blood_not_ready(
    test_db_session, monkeypatch
):
    await _seed_dependencies(test_db_session)
    await _insert_engagement(
        test_db_session,
        engagement_id=9713,
        engagement_code="ENG9713",
        status="running",
        engagement_type="bio_ai_with_consultation",
        consultations={"doctor": True},
    )
    await _insert_participant(test_db_session, engagement_id=9713, user_id=97131, blood_ready=False)
    await _insert_bioai_ihr(
        test_db_session, report_id=9713, user_id=97131, engagement_id=9713, ready=True
    )
    await test_db_session.commit()

    deliver_calls: list[dict] = []
    patch_service_direct_deliver(monkeypatch, deliver_calls)

    notifications_service, engagements_repository = _services()
    result = await dispatch_consultation_notifications(
        test_db_session,
        notifications_service=notifications_service,
        engagements_repository=engagements_repository,
        dry_run=False,
        engagement_id=9713,
    )
    await test_db_session.commit()

    assert result["matched"] == 0
    assert len(deliver_calls) == 0
