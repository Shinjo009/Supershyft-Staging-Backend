"""User Journey page (Users -> Journey): config, engine rules and the API end to end.

The API tests seed one user, enrol them in an engagement, then insert the database rows one
step at a time and check that each line turns from pending to done (or failed).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select, text

from core.config import settings
from modules.assessments.models import (
    AssessmentCategoryProgress,
    AssessmentInstance,
    AssessmentPackage,
    AssessmentPackageCategory,
)
from modules.engagements.models import Engagement, EngagementParticipant, ParticipantBloodBooking
from modules.experts.models import ConsultationBooking
from modules.notifications.models import Notification
from modules.organizations.models import Organization
from modules.payments.models import Booking, Order, Payment
from modules.questionnaire.models import QuestionnaireCategory
from modules.reports.models import IndividualHealthReport
from modules.users.models import User
from modules.users.user_journey.config import load_journey_config, validate_journey_config
from modules.users.user_journey.engine import Fact, build_journey, build_steps, journey_status
from tests.helpers.auth import employee_auth_header, seed_employee

EMPLOYEE_ID = 9601
T0 = datetime(2026, 9, 22, 4, 30, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------------------------
# Config: the 30 journeys exactly as in the spec
# ---------------------------------------------------------------------------------------------

EXPECTED_SHAPE = {  # type -> (steps, lines)
    "bio_ai": (9, 18),
    "bio_ai_with_consultation": (10, 21),
    "consultation": (6, 9),
    "blood_test": (9, 15),
    "blood_test_with_consultation": (10, 18),
    "vifc": (7, 12),
}


def test_config_has_all_30_combinations():
    config = load_journey_config()
    validate_journey_config(config)
    keys = set(config["journeys"])
    expected = set()
    for t in ("bio_ai", "bio_ai_with_consultation", "blood_test", "blood_test_with_consultation"):
        for c in ("home_collection", "camp_collection"):
            for p in ("paid_by_patient", "paid_by_group"):
                modes = ("online", "offline") if "consultation" in t else ("-",)
                for m in modes:
                    expected.add(f"{t}|{c}|{p}|{m}")
    for p in ("paid_by_patient", "paid_by_group"):
        for m in ("online", "offline"):
            expected.add(f"consultation|-|{p}|{m}")
        expected.add(f"vifc|-|{p}|-")
    assert keys == expected
    assert len(keys) == 30


@pytest.mark.parametrize("key", sorted(load_journey_config()["journeys"]))
def test_each_journey_follows_the_rules(key):
    config = load_journey_config()
    journey = config["journeys"][key]
    etype, collection, payment, mode = key.split("|")
    steps = [s["step"] for s in journey["steps"]]
    events = {e for s in journey["steps"] for e in s["events"]}
    lines = sum(len(s["events"]) for s in journey["steps"])

    assert (len(steps), lines) == EXPECTED_SHAPE[etype]
    # R1
    for required in ("Account", "Booking", "Setup", "Notifications"):
        assert required in steps
    assert steps[-1] == "Completion"
    assert journey["steps"][-1]["events"] == ["engagement_completed"]
    # R2
    if payment == "paid_by_patient":
        assert "payment_completed" in events and "paid_by_group" not in events
    else:
        assert "paid_by_group" in events and "payment_completed" not in events
    # R3 / R4
    if collection != "-":
        assert {"Assessment", "Data Sync", "Collection", "Reports"} <= set(steps)
        if collection == "home_collection":
            assert {"slot_home", "sample_home"} <= events and not events & {"slot_camp", "sample_camp"}
        else:
            assert {"slot_camp", "sample_camp"} <= events and not events & {"slot_home", "sample_home"}
    # R5
    bio = {"blood_params_pushed", "bioai_json", "bioai_pdf"}
    if etype.startswith("bio_ai"):
        assert bio <= events
    elif etype.startswith("blood_test"):
        assert not bio & events and "blood_report_loaded" in events
    # R6
    if mode != "-":
        assert steps[-2] == "Consultation"
        mode_line = "consult_online" if mode == "online" else "consult_offline"
        assert mode_line in events and "consult_done" in events
    # R7
    if etype == "vifc":
        assert "face_scan_result" in events and "face_scan_link" in events


def test_config_validation_rejects_unknown_event():
    config = load_journey_config()
    broken = {"events": config["events"], "journeys": {"bio_ai|home_collection|paid_by_group|-": {
        "steps": [{"step": "Completion", "events": ["nope"]}]}}}
    with pytest.raises(ValueError):
        validate_journey_config(broken)


# ---------------------------------------------------------------------------------------------
# Engine: step and journey states (spec PART 4.3 / 4.2)
# ---------------------------------------------------------------------------------------------

def _mini_config():
    ev = lambda kind="timestamp", fail=False: {  # noqa: E731
        "text": "X {v}", "pending_text": "X", "kind": kind, "source": "s", "can_fail": fail}
    return {
        "events": {"a": ev(), "b": ev(), "c": ev(fail=True), "d": ev("no_timestamp"), "z": ev("no_timestamp")},
        "journeys": {"k": {"name": "K", "steps": [
            {"step": "One", "events": ["a", "b"]},
            {"step": "Two", "events": ["c"]},
            {"step": "Three", "events": ["d"]},
            {"step": "Completion", "events": ["z"]},
        ]}},
    }


def test_engine_not_started_then_first_step_in_progress():
    j = build_journey(_mini_config(), "k", {})
    assert j["status"] == "not_started"
    assert [s["state"] for s in j["steps"]] == ["in_progress", "pending", "pending", "pending"]


def test_engine_partial_completed_and_next_in_progress():
    facts = {"a": Fact(done=True, at=T0), "b": Fact(done=True, at=T0)}
    j = build_journey(_mini_config(), "k", facts)
    assert [s["state"] for s in j["steps"]] == ["completed", "in_progress", "pending", "pending"]
    assert j["steps"][0]["done"] == 2 and j["steps"][0]["total"] == 2
    assert j["status"] == "in_progress"


def test_engine_failed_line_marks_step_and_journey():
    facts = {"a": Fact(done=True, at=T0), "c": Fact(failed=True, reason="card declined", at=T0)}
    j = build_journey(_mini_config(), "k", facts)
    assert j["steps"][1]["state"] == "failed"
    line = j["steps"][1]["lines"][0]
    assert line["state"] == "failed" and line["reason"] == "card declined"
    assert j["status"] == "needs_attention"


def test_engine_completed_when_completion_step_done():
    facts = {k: Fact(done=True) for k in "abcdz"}
    j = build_journey(_mini_config(), "k", facts)
    assert all(s["state"] == "completed" for s in j["steps"])
    assert j["status"] == "completed"


def test_engine_completion_step_alone_is_not_completed():
    # JRN-1: a closed engagement (Completion done) with earlier steps unfinished is still in progress.
    facts = {"a": Fact(done=True), "b": Fact(done=True), "z": Fact(done=True)}
    j = build_journey(_mini_config(), "k", facts)
    assert j["steps"][-1]["state"] == "completed"
    assert j["status"] == "in_progress"


def test_engine_failed_step_beats_completion():
    # JRN-1: a failed step (e.g. payment) needs attention even after the engagement closed.
    facts = {k: Fact(done=True) for k in "abdz"}
    facts["c"] = Fact(failed=True, reason="payment failed")
    j = build_journey(_mini_config(), "k", facts)
    assert j["steps"][-1]["state"] == "completed"
    assert j["status"] == "needs_attention"


def test_engine_right_side_by_kind():
    cfg = _mini_config()
    steps = build_steps(cfg["journeys"]["k"], cfg["events"], {
        "a": Fact(done=True, at=T0, values={"v": 1}),
        "d": Fact(done=True),
    })
    assert steps[0]["lines"][0]["right"] == {"type": "time", "value": T0.isoformat()}
    assert steps[0]["lines"][0]["text"] == "X 1"
    assert steps[2]["lines"][0]["right"] == {"type": "done"}
    assert steps[0]["lines"][1]["right"] == {"type": "none"}
    assert journey_status(steps) == "in_progress"


# ---------------------------------------------------------------------------------------------
# API end to end: insert rows step by step and watch the ticks appear
# ---------------------------------------------------------------------------------------------

async def _type_id(db, code: str, display: str) -> int:
    row = (await db.execute(text("select id from engagement_types where code = :c"), {"c": code})).first()
    if row:
        return int(row[0])
    new_id = (await db.execute(text("select coalesce(max(id), 0) + 1 from engagement_types"))).scalar_one()
    await db.execute(
        text("insert into engagement_types (id, code, display_name, is_active) values (:i, :c, :d, true)"),
        {"i": new_id, "c": code, "d": display},
    )
    return int(new_id)


async def _category(db, key: str, of: str) -> int:
    row = (await db.execute(select(QuestionnaireCategory).where(QuestionnaireCategory.category_key == key))).scalar_one_or_none()
    if row:
        return int(row.category_id)
    cat = QuestionnaireCategory(category_key=key, display_name=key, category_of=of, status="active")
    db.add(cat)
    await db.flush()
    return int(cat.category_id)


async def _setup(db, *, uid, eid, type_code, type_name, collection=None, payment="paid_by_patient", mode=None,
                 org_name=None, package_id=None, paid=False):
    await seed_employee(db, employee_id=EMPLOYEE_ID, role="admin")
    db.add(User(user_id=uid, first_name="Journey", last_name="Tester", phone=f"9{uid:09d}"[:10], status="active",
                age=33, created_at=T0))
    org_id = None
    if org_name:
        org = Organization(organization_id=eid, name=org_name, status="active")
        db.add(org)
        org_id = eid
    await db.flush()
    db.add(Engagement(
        engagement_id=eid, engagement_name=f"Journey {eid}", engagement_code=f"UJ{eid}",
        engagement_type=await _type_id(db, type_code, type_name), assessment_package_id=package_id,
        city="Mumbai", slot_duration=30, status="running", start_date=date(2026, 9, 22), end_date=date(2026, 10, 2),
        blood_collection_type=collection, payment_type=payment, consultation_mode=mode, organization_id=org_id,
        address="12 Marine Drive", created_at=T0,
    ))
    await db.flush()
    participant = EngagementParticipant(engagement_participant_id=eid, engagement_id=eid, user_id=uid, paid=paid)
    db.add(participant)
    await db.commit()
    return participant


async def _journey(client, uid, eid):
    res = await client.get(f"/users/{uid}/participant-journey/engagements", headers=employee_auth_header(EMPLOYEE_ID))
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    return next(e for e in data["engagements"] if e["engagement_id"] == eid), data


def _line(eng, key):
    for step in eng["journey"]["steps"]:
        for line in step["lines"]:
            if line["key"] == key:
                return line
    raise AssertionError(f"{key} not in journey")


def _step(eng, name):
    return next(s for s in eng["journey"]["steps"] if s["name"] == name)


@pytest.mark.asyncio
async def test_bioai_with_consultation_journey_step_by_step(async_client, test_db_session, monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", True)  # plain https blood report links count as loaded
    db = test_db_session
    uid, eid = 960101, 960101
    pkg = AssessmentPackage(package_id=960101, package_code="UJ_PRIMARY", display_name="UJ Primary", status="active",
                            assessment_type_code="1")
    db.add(pkg)
    await db.flush()
    ss_a = await _category(db, "uj_ss_a", "supershyft")
    ss_b = await _category(db, "uj_ss_b", "supershyft")
    bp = await _category(db, "blood-parameters", "metsights")
    for i, cid in enumerate((ss_a, ss_b, bp), start=1):
        db.add(AssessmentPackageCategory(package_id=960101, category_id=cid, display_order=i))
    participant = await _setup(db, uid=uid, eid=eid, type_code="bio_ai_with_consultation",
                               type_name="BioAI with Consultation", collection="home_collection",
                               payment="paid_by_patient", mode="online", package_id=960101)

    # 0. Only account, setup and onboarding are done.
    eng, data = await _journey(async_client, uid, eid)
    assert data["user"]["first_name"] == "Journey"
    assert eng["engagement_type_name"] == "BioAI with Consultation"
    assert eng["engagement_status"] == "running"
    assert eng["journey"]["name"] == "BioAIWithConsultation_HomeCollection_PaidByPatient_Online"
    assert [s["name"] for s in eng["journey"]["steps"]] == [
        "Account", "Booking", "Setup", "Assessment", "Data Sync", "Notifications",
        "Collection", "Reports", "Consultation", "Completion"]
    assert _line(eng, "account_created")["state"] == "done"
    assert _line(eng, "payment_completed")["state"] == "pending"
    assert _line(eng, "bioai_booking_created")["state"] == "pending"
    assert _step(eng, "Setup")["state"] == "completed"
    assert eng["journey"]["status"] == "in_progress"

    # 1. Blood booking -> booking + slot ticks, summary collection date.
    db.add(ParticipantBloodBooking(
        engagement_participant_id=participant.engagement_participant_id, relation="primary", status="active",
        collection_date=date(2026, 9, 24), collection_time=time(8, 30), diagnostic_provider="healthians",
        created_at=T0 + timedelta(hours=1)))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "bioai_booking_created")["state"] == "done"
    assert _line(eng, "bioai_booking_created")["right"]["type"] == "time"
    assert _line(eng, "slot_home")["text"] == "Home collection slot: 24 Sep 2026 8:30 AM, lab Healthians"
    assert eng["summary"]["collection_date"] == "2026-09-24"
    assert eng["summary"]["booked_at"] is not None

    # 2. Payment success -> green tick with amount and method.
    db.add(Booking(booking_id=960101, user_id=uid, entity_type="diagnostic_package", entity_id=1, entity_name="Pkg",
                   amount_paise=199900, metadata_={"engagement_id": eid}))
    await db.flush()
    db.add(Order(order_id=960101, booking_id=960101, user_id=uid, razorpay_order_id="order_uj_960101",
                 amount_paise=199900))
    await db.flush()
    db.add(Payment(order_id=960101, booking_id=960101, user_id=uid, razorpay_order_id="order_uj_960101",
                   amount_paise=199900, status="success", payment_method="upi", paid_at=T0 + timedelta(hours=2)))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    pay = _line(eng, "payment_completed")
    assert pay["state"] == "done" and pay["text"] == "Payment completed: Rs 1,999 via upi"
    assert _step(eng, "Booking")["state"] == "completed"

    # 3. Primary assessment + questionnaire progress (1 of 2, then 2 of 2).
    db.add(AssessmentInstance(assessment_instance_id=960101, user_id=uid, package_id=960101, engagement_id=eid,
                              status="active", assigned_at=T0 + timedelta(hours=3)))
    await db.flush()
    db.add(AssessmentCategoryProgress(assessment_instance_id=960101, category_id=ss_a, status="complete",
                                      is_submitted=True, completed_at=T0 + timedelta(hours=4)))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "primary_assessment_created")["state"] == "done"
    q = _line(eng, "questionnaire_completed")
    assert q["state"] == "pending"
    assert q["text"] == "Health assessment questionnaire: 1 of 2 SuperShyft categories completed"
    db.add(AssessmentCategoryProgress(assessment_instance_id=960101, category_id=ss_b, status="complete",
                                      is_submitted=True, completed_at=T0 + timedelta(hours=5)))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    q = _line(eng, "questionnaire_completed")
    assert q["state"] == "done" and q["text"] == "Health assessment questionnaire completed"
    assert q["right"]["value"] == (T0 + timedelta(hours=5)).isoformat()
    assert _step(eng, "Assessment")["state"] == "completed"

    # 4. MetSights profile + record id -> Data Sync shows "Done".
    await db.execute(text("update users set metsights_profile_id = 'MS-PROFILE-1' where user_id = :u"), {"u": uid})
    await db.execute(text("update assessment_instances set metsights_record_id = 'REC-9' where assessment_instance_id = 960101"))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "metsights_profile")["text"] == "MetSights profile created: MS-PROFILE-1"
    assert _line(eng, "metsights_profile")["right"] == {"type": "done"}
    assert _step(eng, "Data Sync")["state"] == "completed"

    # 5. Notifications counted per channel, failed counted.
    services = (
        await db.execute(text("select service_key, display_name from notification_services "
                              "order by notification_service_id limit 3"))
    ).all()
    svc = [services[i % len(services)] for i in range(3)]
    sent = (
        (svc[0], "whatsapp", "sent", T0 + timedelta(hours=6)),
        (svc[1], "whatsapp", "sent", T0 + timedelta(hours=30)),
        (svc[2], "email", "failed", None),
    )
    for (service_key, _name), channel, status, completed_at in sent:
        db.add(Notification(service_key=service_key, status=status, channel=channel, engagement_id=eid,
                            user={"user_ids": [uid]}, message="ignored", completed_at=completed_at))
    db.add(Notification(service_key=svc[0][0], status="sent", channel="email", engagement_id=eid,
                        user={"user_ids": [uid + 1]}, message="Someone else"))  # not this user: not counted
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    notif = _line(eng, "notifications")
    assert notif["text"] == "Notifications sent: 3 (WhatsApp 2, Email 1), failed 1"
    assert _step(eng, "Notifications")["state"] == "completed"
    # Notification log: service (display name), channel, completed_at; newest first, not completed last.
    log = [(it["service"], it["service_key"], it["channel"], it["status"], it["completed_at"])
           for it in notif["items"]]
    assert log == [
        (svc[1][1], svc[1][0], "whatsapp", "sent", (T0 + timedelta(hours=30)).isoformat()),
        (svc[0][1], svc[0][0], "whatsapp", "sent", (T0 + timedelta(hours=6)).isoformat()),
        (svc[2][1], svc[2][0], "email", "failed", None),
    ]
    assert all("message" not in it for it in notif["items"])
    assert "items" not in _line(eng, "account_created")

    # 6. Sample collected, 7. report loaded, 8. blood params pushed, 9. Bio-AI JSON + PDF.
    await db.execute(text("update participant_blood_bookings set collected_at = :t where engagement_participant_id = :p"),
                     {"t": T0 + timedelta(days=2), "p": participant.engagement_participant_id})
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "sample_home")["state"] == "done"
    assert _step(eng, "Reports")["state"] == "in_progress"

    await db.execute(text(
        "update participant_blood_bookings set diagnostic_report_url = 'https://reports.example.com/r.pdf', "
        "report_received_at = :t where engagement_participant_id = :p"),
        {"t": T0 + timedelta(days=3), "p": participant.engagement_participant_id})
    db.add(AssessmentCategoryProgress(assessment_instance_id=960101, category_id=bp, status="complete",
                                      is_submitted=True, completed_at=T0 + timedelta(days=3, minutes=2)))
    ihr = IndividualHealthReport(user_id=uid, engagement_id=eid, assessment_instance_id=960101,
                                 reports={"score": 82},
                                 report_url="https://storages.metsights.com/reports/ABC_User_MHR.pdf",
                                 report_received_at=T0 + timedelta(days=4))
    db.add(ihr)
    await db.commit()
    # JRN-2: a temporary MetSights PDF URL is not a ready Bio AI PDF.
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "bioai_json")["state"] == "done"
    assert _line(eng, "bioai_pdf")["state"] == "pending"

    ihr.report_url = "https://reports.example.com/bio.pdf"
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "blood_report_loaded")["text"] == "Blood report loaded from Healthians"
    for key in ("blood_report_loaded", "blood_params_pushed", "bioai_json", "bioai_pdf"):
        assert _line(eng, key)["state"] == "done", key
    assert _step(eng, "Reports")["state"] == "completed"

    # 10. Consultation booked online and completed.
    db.add(ConsultationBooking(engagement_participant_id=participant.engagement_participant_id, expert_type="doctor",
                               want=True, consultation_date=date(2026, 10, 2), consultation_slot="04:30 PM",
                               meet_link="https://meet.example.com/x", done=True,
                               consultation_done_at=T0 + timedelta(days=10)))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "consult_booked")["text"] == "Consultation slot booked: 2 Oct 2026 04:30 PM"
    assert _line(eng, "consult_online")["text"] == "Online consultation, meeting link shared: https://meet.example.com/x"
    assert _step(eng, "Consultation")["state"] == "completed"
    assert eng["summary"]["consultation_date"] == "2026-10-02"
    assert eng["journey"]["status"] == "in_progress"

    # 11. Engagement completed -> Completion step and journey completed.
    await db.execute(text("update engagements set status = 4 where engagement_id = :e"), {"e": eid})
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "engagement_completed")["right"] == {"type": "date", "value": "2026-10-02"}
    assert all(s["state"] == "completed" for s in eng["journey"]["steps"])
    assert eng["journey"]["status"] == "completed"


@pytest.mark.asyncio
async def test_blood_test_with_consultation_camp_group_offline(async_client, test_db_session):
    db = test_db_session
    uid, eid = 960201, 960201
    participant = await _setup(db, uid=uid, eid=eid, type_code="blood_test_with_consultation",
                               type_name="Blood Test with Consultation", collection="camp_collection",
                               payment="paid_by_group", mode="offline", org_name="Acme Corp")
    db.add(ParticipantBloodBooking(engagement_participant_id=participant.engagement_participant_id, relation="primary",
                                   status="active", collection_date=date(2026, 9, 25), collection_time=time(9, 0),
                                   collection_cabin="C3"))
    db.add(ConsultationBooking(engagement_participant_id=participant.engagement_participant_id, expert_type="doctor",
                               want=True, consultation_date=date(2026, 9, 26), consultation_slot="10:00 AM",
                               consultation_cabin="B2"))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert eng["journey"]["name"] == "BloodTestWithConsultation_CampCollection_PaidByGroup_Offline"
    assert _line(eng, "paid_by_group")["text"] == "Paid by organization: Acme Corp"
    assert _line(eng, "paid_by_group")["state"] == "done"
    assert _line(eng, "slot_camp")["text"] == "Camp collection slot: 25 Sep 2026 9:00 AM, cabin C3"
    assert _line(eng, "consult_offline")["text"] == "Offline consultation at cabin B2, 12 Marine Drive"
    assert [ln["key"] for ln in _step(eng, "Reports")["lines"]] == ["blood_report_loaded"]
    assert _line(eng, "sample_camp")["text"] == "Sample collected at camp"
    assert _step(eng, "Booking")["state"] == "completed"


@pytest.mark.asyncio
async def test_failed_payment_and_failed_booking_need_attention(async_client, test_db_session):
    db = test_db_session
    uid, eid = 960301, 960301
    participant = await _setup(db, uid=uid, eid=eid, type_code="bio_ai", type_name="BioAI",
                               collection="home_collection", payment="paid_by_patient")
    db.add(Booking(booking_id=960301, user_id=uid, entity_type="diagnostic_package", entity_id=1, entity_name="Pkg",
                   amount_paise=99900, metadata_={"engagement_id": eid}))
    await db.flush()
    db.add(Order(order_id=960301, booking_id=960301, user_id=uid, razorpay_order_id="order_uj_960301",
                 amount_paise=99900))
    await db.flush()
    db.add(Payment(order_id=960301, booking_id=960301, user_id=uid, razorpay_order_id="order_uj_960301",
                   amount_paise=99900, status="failed", failure_reason="Card declined by bank"))
    participant.booking_fulfillment_status = "failed"
    participant.booking_fulfillment_error = "Healthians slot unavailable"
    db.add(participant)
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    pay = _line(eng, "payment_completed")
    assert pay["state"] == "failed" and pay["reason"] == "Card declined by bank"
    assert pay["text"] == "Payment failed: Rs 999 via --"
    booking = _line(eng, "bioai_booking_created")
    assert booking["state"] == "failed" and booking["reason"] == "Healthians slot unavailable"
    assert booking["text"] == "Bio-AI service booking failed"
    assert _step(eng, "Booking")["state"] == "failed"
    assert eng["journey"]["status"] == "needs_attention"


@pytest.mark.asyncio
async def test_paid_flag_used_when_no_payment_row(async_client, test_db_session):
    """No payments row for the engagement: engagement_participants.paid decides."""
    db = test_db_session
    uid, eid = 960351, 960351
    participant = await _setup(db, uid=uid, eid=eid, type_code="blood_test", type_name="Blood Test",
                               collection="home_collection", payment="paid_by_patient", paid=False)
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "payment_completed")["state"] == "pending"

    participant.paid = True
    db.add(participant)
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    pay = _line(eng, "payment_completed")
    assert pay["state"] == "done"
    assert pay["text"] == "Payment completed"
    assert pay["right"] == {"type": "done"}


@pytest.mark.asyncio
async def test_failed_payment_row_wins_over_paid_flag(async_client, test_db_session):
    """A payments row exists (failed), so the paid flag is not used."""
    db = test_db_session
    uid, eid = 960361, 960361
    await _setup(db, uid=uid, eid=eid, type_code="blood_test", type_name="Blood Test",
                 collection="home_collection", payment="paid_by_patient", paid=True)
    db.add(Booking(booking_id=960361, user_id=uid, entity_type="diagnostic_package", entity_id=1, entity_name="Pkg",
                   amount_paise=50000, metadata_={"engagement_id": eid}))
    await db.flush()
    db.add(Order(order_id=960361, booking_id=960361, user_id=uid, razorpay_order_id="order_uj_960361",
                 amount_paise=50000))
    await db.flush()
    db.add(Payment(order_id=960361, booking_id=960361, user_id=uid, razorpay_order_id="order_uj_960361",
                   amount_paise=50000, status="failed", failure_reason="Insufficient funds"))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert _line(eng, "payment_completed")["state"] == "failed"


@pytest.mark.asyncio
async def test_vifc_journey(async_client, test_db_session):
    db = test_db_session
    uid, eid = 960401, 960401
    vifc_pkg = (await db.execute(select(AssessmentPackage).where(AssessmentPackage.package_code == "vifc"))).scalar_one_or_none()
    if vifc_pkg is None:
        vifc_pkg = AssessmentPackage(package_id=960401, package_code="vifc", display_name="Aurae Face Scan",
                                     status="active", assessment_type_code="vifc")
        db.add(vifc_pkg)
        await db.flush()
    participant = await _setup(db, uid=uid, eid=eid, type_code="vifc", type_name="Aurae - Face Scan",
                               payment="paid_by_group", org_name="Face Co")
    eng, _ = await _journey(async_client, uid, eid)
    assert eng["journey"]["name"] == "VIFC_PaidByGroup"
    assert _line(eng, "vifc_booking_created")["right"] == {"type": "done"}
    assert _line(eng, "face_scan_result")["state"] == "pending"

    participant.face_scan_link = "https://aurae.example.com/scan/1"
    db.add(participant)
    db.add(AssessmentInstance(assessment_instance_id=960401, user_id=uid, package_id=vifc_pkg.package_id,
                              engagement_id=eid, status="completed", assigned_at=T0, completed_at=T0 + timedelta(hours=1)))
    await db.flush()
    db.add(IndividualHealthReport(user_id=uid, engagement_id=eid, assessment_instance_id=960401,
                                  reports={"heart_rate": 72}, created_at=T0 + timedelta(hours=2)))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    for key in ("vifc_assessment_created", "face_scan_link", "vifc_completed", "face_scan_result"):
        assert _line(eng, key)["state"] == "done", key
    assert _step(eng, "Assessment")["state"] == "completed"
    assert _step(eng, "Reports")["state"] == "completed"


@pytest.mark.asyncio
async def test_consultation_type_slot_in_booking(async_client, test_db_session):
    db = test_db_session
    uid, eid = 960501, 960501
    participant = await _setup(db, uid=uid, eid=eid, type_code="consultation", type_name="Consultation",
                               payment="paid_by_patient", mode="online")
    db.add(ConsultationBooking(engagement_participant_id=participant.engagement_participant_id, expert_type="doctor",
                               want=True, consultation_date=date(2026, 9, 30), consultation_slot="11:00 AM",
                               created_at=T0))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert eng["journey"]["name"] == "Consultation_PaidByPatient_Online"
    assert _line(eng, "consult_slot_selected")["text"] == "Consultation slot selected: 30 Sep 2026 11:00 AM"
    assert [ln["key"] for ln in _step(eng, "Consultation")["lines"]] == ["consult_online", "consult_done"]


@pytest.mark.asyncio
async def test_engagement_without_type_is_explained(async_client, test_db_session):
    db = test_db_session
    uid, eid = 960601, 960601
    await seed_employee(db, employee_id=EMPLOYEE_ID, role="admin")
    db.add(User(user_id=uid, first_name="No", last_name="Type", phone="9960601000", status="active", age=40))
    await db.flush()
    db.add(Engagement(engagement_id=eid, engagement_name="Legacy", engagement_code="UJLEG", city="Pune",
                      slot_duration=30, status="draft"))
    await db.flush()
    db.add(EngagementParticipant(engagement_participant_id=eid, engagement_id=eid, user_id=uid))
    await db.commit()
    eng, _ = await _journey(async_client, uid, eid)
    assert eng["journey"] is None
    assert eng["unsupported_reason"] == "This engagement has no engagement type set, so its journey can't be shown."


@pytest.mark.asyncio
async def test_user_without_engagements_and_auth(async_client, test_db_session):
    db = test_db_session
    await seed_employee(db, employee_id=EMPLOYEE_ID, role="admin")
    db.add(User(user_id=960701, first_name="Lone", last_name="User", phone="9960701000", status="active", age=25))
    await db.commit()
    res = await async_client.get("/users/960701/participant-journey/engagements", headers=employee_auth_header(EMPLOYEE_ID))
    assert res.status_code == 200
    assert res.json()["data"]["engagements"] == []
    assert (await async_client.get("/users/960701/participant-journey/engagements")).status_code == 401
    missing = await async_client.get("/users/960799/participant-journey/engagements", headers=employee_auth_header(EMPLOYEE_ID))
    assert missing.status_code == 404
