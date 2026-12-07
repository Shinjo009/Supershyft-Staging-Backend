"""Camp Journey (Engagement page tab): config rules, engine rules and the API end to end.

The API test seeds one B2B camp engagement and inserts the database rows stage by stage, checking
that each line moves from pending to partial to done, that consultation and Bio-AI content follow
the engagement type, and that Needs attention only ever appears on the Closure step.
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from modules.assessments.models import AssessmentInstance
from modules.engagements.camp_journey.config import (
    CampJourneyConfigError,
    load_camp_journey_config,
    validate_camp_journey_config,
)
from modules.engagements.camp_journey.engine import build_camp_journey, render
from modules.engagements.camp_journey.metrics import METRIC_KEYS, CampMetrics, fmt_days
from modules.engagements.models import Engagement, EngagementParticipant, EngagementSlotInfo, ParticipantBloodBooking
from modules.experts.models import ConsultationBooking
from modules.notifications.models import Notification
from modules.organizations.models import Organization
from modules.reports.models import IndividualHealthReport
from modules.users.models import User
from tests.helpers.auth import employee_auth_header, seed_employee

EMPLOYEE_ID = 9701
T0 = datetime(2026, 11, 18, 7, 10, tzinfo=timezone.utc)
ORDER_WITH_CONSULTATION = ["setup", "team", "registration", "precamp", "camp_day", "reports", "consultations", "closure"]
CONSULTATION_LINES = {"consultation_mode", "consultation_slots", "experts", "opted_in", "consent_taken",
                      "consultation_done", "summary_written", "consultation_guide"}
BIOAI_LINES = {"bioai_pdf", "bioai_sent"}
RIGHT_TYPES = {"count", "number", "messages", "time", "date", "done", "none"}


# ---------------------------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------------------------

def test_config_loads_and_matches_the_agreed_order():
    config = load_camp_journey_config()
    assert [s["key"] for s in config["steps"]] == ORDER_WITH_CONSULTATION
    assert config["display"] == {"show_percentage": False, "needs_attention_step": "closure"}
    consult = next(s for s in config["steps"] if s["key"] == "consultations")
    assert consult["requires"] == ["consultation"]
    closure = next(s for s in config["steps"] if s["key"] == "closure")
    assert [l["key"] for l in closure["lines"]] == ["end_date_reached"]


def test_config_leaves_out_the_removed_lines():
    config = load_camp_journey_config()
    keys = {l["key"] for s in config["steps"] for l in s["lines"]}
    removed = {"client_contacts", "onboarding_form", "ops_checklist", "employee_id", "assessment_synced",
               "blood_params_pushed", "expert_recorded", "ready_to_book", "status_running", "camp_report",
               "feedback", "exports", "notification_rules", "blood_report_whatsapp", "blood_report_email",
               "bioai_json", "bioai_email", "bioai_whatsapp", "consultation_reminder"}
    assert not keys & removed
    assert {a["key"] for a in config["attention"]} == {
        "not_collected", "questionnaire_open", "bioai_missing", "consultation_open"}


def test_config_report_lines_and_texts():
    config = load_camp_journey_config()
    steps = {s["key"]: s for s in config["steps"]}
    assert [l["key"] for l in steps["reports"]["lines"]] == [
        "blood_report_received", "blood_report_sent", "bioai_pdf", "bioai_sent"]
    lines = {l["key"]: l for s in config["steps"] for l in s["lines"]}
    assert lines["blood_report_sent"]["text"] == "Blood report sent"
    assert lines["bioai_sent"]["text"] == "Bio-AI sent"
    assert lines["bioai_pdf"]["show_total"] is False
    assert lines["questionnaire_complete"]["text"] == "Questionnaire complete"
    assert [l["key"] for l in steps["team"]["lines"]] == ["ops_staff", "phlebos", "experts"]


def test_every_consultation_line_is_conditional():
    config = load_camp_journey_config()
    for step in config["steps"]:
        step_needs = "consultation" in (step.get("requires") or [])
        for line in step["lines"]:
            if line["key"] in CONSULTATION_LINES:
                assert step_needs or "consultation" in (line.get("requires") or []), line["key"]


@pytest.mark.parametrize("breaker, message", [
    (lambda c: c["steps"][0]["lines"][0].update(metric="nope.metric"), "unknown metric"),
    (lambda c: c["steps"][0]["lines"][0].update(kind="gauge"), "unknown kind"),
    (lambda c: c["steps"][0]["lines"][0].update(text="Hello {nope.key}"), "unknown placeholder"),
    (lambda c: c["steps"][0]["lines"][0].update(requires=["vip"]), "unknown condition"),
    (lambda c: c["attention"][0].update(goto="nowhere"), "'goto'"),
    (lambda c: c["display"].update(show_percentage=True), "show_percentage"),
    (lambda c: c["steps"].append(copy.deepcopy(c["steps"][0])), "duplicate step key"),
    (lambda c: c["steps"][3]["lines"][0].update(channel="sms"), "channel"),
    (lambda c: c["steps"][0]["lines"][0].update(done_when="any"), "done_when"),
    (lambda c: c["steps"][0]["lines"][0].update(show_total=False), "show_total"),
])
def test_config_validation_rejects_broken_edits(breaker, message):
    config = copy.deepcopy(load_camp_journey_config())
    breaker(config)
    with pytest.raises(CampJourneyConfigError, match=message):
        validate_camp_journey_config(config)


def test_fmt_days():
    assert fmt_days([date(2026, 11, 19)]) == "19 Nov"
    assert fmt_days([date(2026, 11, 20), date(2026, 11, 19)]) == "19 and 20 Nov"
    assert fmt_days([date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 21)]) == "19, 20 and 21 Nov"
    assert fmt_days([date(2026, 11, 30), date(2026, 12, 1)]) == "30 Nov and 1 Dec"
    assert fmt_days([date(2026, 11, d) for d in range(1, 7)]) == "1 to 6 Nov (6 days)"
    assert fmt_days([]) is None


def test_numbers_use_indian_grouping_but_ids_do_not():
    from modules.engagements.camp_journey.engine import fmt_count

    assert [fmt_count(n) for n in (7, 999, 1486, 123456, 1234567)] == ["7", "999", "1,486", "1,23,456", "12,34,567"]
    assert render("Participants enrolled: {participants.total}", {"participants.total": 1486}) == (
        "Participants enrolled: 1,486")
    assert render("camp no {engagement.camp_no}", {"engagement.camp_no": "6141026"}) == "camp no 6141026"


def test_render_drops_text_with_missing_values():
    assert render("Venue: {engagement.city}", {"engagement.city": "Mumbai"}) == "Venue: Mumbai"
    assert render("Venue: {engagement.city}", {"engagement.city": None}) is None
    assert render("Ends {engagement.end_date}", {"engagement.end_date": date(2026, 11, 30)}) == "Ends 30 Nov 2026"


# ---------------------------------------------------------------------------------------------
# Engine (no database)
# ---------------------------------------------------------------------------------------------

def _metrics(**overrides):
    values = {k: None for k in METRIC_KEYS}
    values.update({
        "org.name": "Force One", "engagement.code": "FOMU1026", "engagement.camp_no": "6141026",
        "engagement.created_at": T0, "engagement.created_day": "18 Nov", "engagement.city": "Mumbai",
        "engagement.start_date": date(2026, 11, 19), "engagement.end_date": date(2026, 11, 22),
        "engagement.end_day": "22 Nov", "engagement.type_name": "BioAI with Consultation",
        "engagement.payment_label": "paid by company", "engagement.consultation_label": "Offline (Doctor)",
        "engagement.expert_types": "Doctor", "assessment.package_name": "MetSights Essentials",
        "flags.fitprint": "on", "flags.metsights_profiles": "on", "flags.copy_previous": "off",
        "diagnostic.package_label": "Camp package", "slots.collection_days": "19 and 20 Nov",
        "slots.collection_rooms": "Room 1", "slots.collection_hours": "07:30 to 10:30",
        "slots.consultation_days": "21 Nov", "slots.consultation_rooms": "Room 1",
        "slots.consultation_hours": "07:00 to 12:00", "team.ops_staff": 2, "team.phlebos": 3, "team.experts": 1,
        "team.total": 6, "notify.rules": 4, "notify.events": 3, "participants.total": 10,
        "participants.with_metsights_profile": 10, "assessments.primary": 10, "assessments.fitprint": 10,
        "blood.slot_booked": 10, "blood.collected": 8, "blood.barcode": 8, "blood.report_received": 8,
        "blood.not_collected": 2, "questionnaire.complete": 6, "questionnaire.partial": 3,
        "questionnaire.not_started": 1, "questionnaire.not_complete": 4, "bioai.json": 7, "bioai.pdf": 7,
        "bioai.missing": 1, "consultations.opted_in": 5, "consultations.consent_taken": 5,
        "consultations.done": 3, "consultations.summary": 3, "consultations.open": 2,
        "blood.report_sent": 6, "bioai.report_sent": 5,
    })
    values.update(overrides)
    messages = {
        ("users.onboarded", "whatsapp"): {"sent": 10, "visible": True},
        ("reminders.pretest", "whatsapp"): {"sent": 6, "visible": True},
        ("reminders.questionnaire_before", "whatsapp"): {"sent": 0, "visible": True},
        ("reports.bioai_ready", "email"): {"sent": 7, "visible": True},
        ("reminders.consultation_guide", "whatsapp"): {"sent": 0, "visible": True},
    }
    return CampMetrics(values=values, messages=messages)


def _build(consultation=True, bio_ai=True, fitprint=True, today=date(2026, 11, 25), **overrides):
    return build_camp_journey(
        load_camp_journey_config(), _metrics(**overrides),
        conditions={"consultation": consultation, "bio_ai": bio_ai, "fitprint": fitprint}, today=today,
    )


def _lines(journey):
    return {l["key"]: l for s in journey["steps"] for l in s["lines"]}


def test_engine_order_reports_before_consultations():
    j = _build()
    assert [s["key"] for s in j["steps"]] == ORDER_WITH_CONSULTATION


def test_engine_type_without_consultation_has_no_consultation_anywhere():
    j = _build(consultation=False)
    assert "consultations" not in [s["key"] for s in j["steps"]]
    assert not set(_lines(j)) & CONSULTATION_LINES
    closure = j["steps"][-1]
    assert "consultation_open" not in {a["key"] for a in closure["attention"]}


def test_engine_blood_test_has_no_bioai_lines():
    j = _build(bio_ai=False)
    assert not set(_lines(j)) & BIOAI_LINES
    assert "bioai_missing" not in {a["key"] for a in j["steps"][-1]["attention"]}


def test_engine_fitprint_line_follows_the_setting():
    assert "fitprint_assessment" in _lines(_build(fitprint=True))
    assert "fitprint_assessment" not in _lines(_build(fitprint=False))


def test_engine_never_sends_percentages_or_failed_states():
    j = _build()
    blob = json.dumps(j, default=str)
    assert "%" not in blob and "percent" not in blob
    for line in _lines(j).values():
        assert line["state"] in {"done", "partial", "pending"}
        assert line["right"]["type"] in RIGHT_TYPES
    assert all(s["state"] in {"completed", "in_progress", "pending"} for s in j["steps"])


def test_engine_needs_attention_only_on_closure_and_zero_items_hidden():
    j = _build(**{"blood.not_collected": 0})
    for step in j["steps"][:-1]:
        assert "attention" not in step
    items = {a["key"]: a for a in j["steps"][-1]["attention"]}
    assert set(items) == {"questionnaire_open", "bioai_missing", "consultation_open"}
    assert items["questionnaire_open"] == {"key": "questionnaire_open", "n": 4,
                                           "text": "Questionnaires not complete", "goto": "camp_day"}


def test_engine_line_states_and_right_side():
    lines = _lines(_build())
    assert lines["samples_collected"]["state"] == "partial"
    assert lines["samples_collected"]["right"] == {"type": "count", "n": 8, "d": 10}
    assert lines["barcode_recorded"]["state"] == "done"
    assert lines["opted_in"]["state"] == "done"  # done_when any: 5 of 10 opting in is complete
    assert lines["pretest_whatsapp"]["right"] == {"type": "messages", "sent": 6}  # sent only, no failed
    assert lines["questionnaire_before"]["state"] == "pending"
    assert lines["consultation_guide"]["state"] == "pending"
    for line in lines.values():
        if line["kind"] == "message":
            assert set(line["right"]) == {"type", "sent"}
    assert lines["blood_report_sent"]["right"] == {"type": "count", "n": 6, "d": 10}
    assert lines["bioai_sent"]["right"] == {"type": "count", "n": 5, "d": 10}
    assert lines["bioai_pdf"]["right"] == {"type": "number", "n": 7}  # shown without its total
    assert lines["bioai_pdf"]["state"] == "partial"  # 7 of 8 collected
    assert "bioai_email" not in lines and "bioai_whatsapp" not in lines
    assert lines["engagement_created"]["right"] == {"type": "time", "value": T0.isoformat()}
    assert lines["enrolled"]["right"] == {"type": "none"}
    assert lines["engagement_created"]["text"] == "Engagement created: FOMU1026, camp no 6141026"
    assert lines["questionnaire_complete"]["sub"] == "3 partly done · 1 not started"
    assert "welcome_email" not in lines  # no rule and nothing sent: not shown


def test_engine_closure_date_before_and_after():
    before = _lines(_build(today=date(2026, 11, 21)))["end_date_reached"]
    assert before["state"] == "pending" and before["text"] == "Camp ends on 22 Nov 2026"
    assert before["right"] == {"type": "date", "value": "2026-11-22"}
    after = _lines(_build(today=date(2026, 11, 22)))["end_date_reached"]
    assert after["state"] == "done" and after["text"] == "Camp end date reached: 22 Nov 2026"
    assert after["right"] == {"type": "done"}  # the date is already in the text


def test_engine_missing_fact_uses_pending_text():
    lines = _lines(_build(**{"team.ops_staff": 0, "slots.collection_days": None}))
    assert lines["ops_staff"] == {**lines["ops_staff"], "state": "pending", "text": "No ops staff assigned"}
    assert lines["collection_slots"]["text"] == "Collection slots not set"
    assert lines["collection_slots"]["sub"] is None


def test_engine_journey_status():
    j = _build()
    assert j["status"] == "in_progress"
    assert j["steps"][0]["state"] == "completed"


# ---------------------------------------------------------------------------------------------
# API end to end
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


async def _seed_camp(db, *, eid, type_code, type_name, people=3, org=True, collection="camp_collection",
                     end_date=date(2026, 11, 22)):
    await seed_employee(db, employee_id=EMPLOYEE_ID, role="admin")
    org_id = None
    if org:
        db.add(Organization(organization_id=eid, name="Camp Journey Org", status="active"))
        org_id = eid
    slot = EngagementSlotInfo(slot_detail={
        "blood_collection": {"is_enable": True, "2026-11-19": {"is_enable": True, "cabins": [
            {"cabin_key": "room_1", "cabin_name": "Room 1", "start_time": "07:30", "end_time": "10:30",
             "is_active": True, "slot_duration": 30, "capacity_per_slot": 5}]}},
        "consultation": {"is_enable": True, "2026-11-21": {"is_enable": True, "cabins": [
            {"cabin_key": "room_2", "cabin_name": "Room 2", "start_time": "09:00", "end_time": "12:00",
             "is_active": True, "slot_duration": 30, "capacity_per_slot": 5}]}},
    })
    db.add(slot)
    await db.flush()
    db.add(Engagement(
        engagement_id=eid, engagement_name=f"Camp {eid}", engagement_code=f"CJ{eid}", camp_no=eid,
        engagement_type=await _type_id(db, type_code, type_name), assessment_package_id=2,
        city="Mumbai", slot_duration=30, status="running", start_date=date(2026, 11, 19), end_date=end_date,
        blood_collection_type=collection, payment_type="paid_by_group",
        consultation_mode="offline" if "consultation" in type_code else None,
        consultations={"doctor": True} if "consultation" in type_code else None,
        organization_id=org_id, enroll_for_fitprint_full=True, slot_detail_id=slot.slot_detail_id, created_at=T0,
    ))
    await db.flush()
    pids = []
    for i in range(people):
        uid = eid * 10 + i
        db.add(User(user_id=uid, first_name="Camp", last_name=f"P{i}", phone=f"8{uid:09d}"[:10], status="active",
                    age=30, created_at=T0, metsights_profile_id=f"MS-{uid}" if i < 2 else None))
        await db.flush()
        db.add(EngagementParticipant(engagement_participant_id=uid, engagement_id=eid, user_id=uid))
        pids.append(uid)
    await db.commit()
    return pids


async def _get(client, eid):
    res = await client.get(f"/engagements/{eid}/camp-journey", headers=employee_auth_header(EMPLOYEE_ID))
    assert res.status_code == 200, res.text
    return res.json()["data"]


def _by_key(data):
    return {l["key"]: l for s in data["journey"]["steps"] for l in s["lines"]}


@pytest.mark.asyncio
async def test_camp_journey_api_stage_by_stage(async_client, test_db_session):
    db = test_db_session
    eid = 970101
    pids = await _seed_camp(db, eid=eid, type_code="bio_ai_with_consultation", type_name="BioAI with Consultation")

    # 0. Engagement and participants only.
    data = await _get(async_client, eid)
    assert data["applies"] is True and data["reason"] is None
    assert data["header"]["participants"] == 3 and data["header"]["offers_consultation"] is True
    assert [s["key"] for s in data["journey"]["steps"]] == ["setup", "team", "registration", "camp_day",
                                                             "reports", "consultations", "closure"]
    lines = _by_key(data)
    assert lines["organization"]["text"] == "Organization linked: Camp Journey Org"
    assert lines["collection_slots"]["text"] == "Collection slots: 19 Nov"
    assert lines["collection_slots"]["sub"] == "Room 1 · 07:30 to 10:30"
    assert lines["consultation_slots"]["sub"] == "Room 2 · 09:00 to 12:00"
    assert lines["consultation_mode"]["text"].startswith("Consultation: Offline")
    assert lines["ops_staff"]["state"] == "pending"
    assert lines["metsights_profile"]["right"] == {"type": "count", "n": 2, "d": 3}
    assert lines["samples_collected"]["state"] == "pending"
    assert "precamp" not in [s["key"] for s in data["journey"]["steps"]]  # no message rules yet

    # 1. Team and a message rule.
    phlebo_id = (await db.execute(text(
        "insert into partners (name, role, phone) values ('Phlebo CJ', 'phlebo', '9700000001') "
        "returning partner_id"))).scalar_one()
    await db.execute(text("insert into onboarding_assistant_assignment (engagement_id, partner_id) values (:e, :p)"),
                     {"e": eid, "p": phlebo_id})
    await db.execute(text("insert into onboarding_assistant_assignment (engagement_id, employee_id) values (:e, :m)"),
                     {"e": eid, "m": EMPLOYEE_ID})
    service_key = (await db.execute(text("select service_key from notification_services limit 1"))).scalar_one()
    await db.execute(text(
        "insert into engagement_notifications (engagement_id, notification_services, event_code, delivery_channel) "
        "values (:e, cast(:s as jsonb), 'reminders.pretest', 'whatsapp')"),
        {"e": eid, "s": json.dumps([{"service_key": service_key}])})
    await db.commit()
    lines = _by_key(await _get(async_client, eid))
    assert lines["ops_staff"]["text"] == "Ops staff assigned: 1"
    assert lines["phlebos"]["text"] == "Phlebos assigned: 1"
    assert "notification_rules" not in lines
    assert lines["pretest_whatsapp"]["right"] == {"type": "messages", "sent": 0}
    assert lines["pretest_whatsapp"]["state"] == "pending"

    # 2. Assessments, slots and messages (one sent, one failed, one older row with no event code).
    for i, pid in enumerate(pids):
        db.add(AssessmentInstance(user_id=pid, package_id=2, engagement_id=eid, status="active",
                                  assigned_at=T0 + timedelta(hours=i)))
        db.add(ParticipantBloodBooking(engagement_participant_id=pid, relation="primary", status="active",
                                       collection_date=date(2026, 11, 19), collection_cabin="room_1"))
    db.add(Notification(service_key=service_key, status="sent", channel="whatsapp", engagement_id=eid,
                        event_code="reminders.pretest", user={"user_ids": [pids[0]]}))
    db.add(Notification(service_key=service_key, status="failed", channel="whatsapp", engagement_id=eid,
                        event_code="reminders.pretest", user={"user_ids": [pids[1]]}))
    db.add(Notification(service_key=service_key, status="sent", channel="whatsapp", engagement_id=eid,
                        user={"user_ids": [pids[2]]}))
    # Welcome: one bulk row to all three, one re-send to the first person: 3 people reached, not 2 rows or 4 ids.
    db.add(Notification(service_key=service_key, status="sent", channel="whatsapp", engagement_id=eid,
                        event_code="users.onboarded", user={"user_ids": pids}))
    db.add(Notification(service_key=service_key, status="sent", channel="whatsapp", engagement_id=eid,
                        event_code="users.onboarded", user={"user_ids": [pids[0]]}))
    await db.commit()
    data = await _get(async_client, eid)
    lines = _by_key(data)
    assert lines["primary_assessment"]["right"] == {"type": "count", "n": 3, "d": 3}
    assert lines["collection_slot_booked"]["state"] == "done"
    assert lines["collection_slot_booked"]["sub"] == "19 Nov: 3"
    assert lines["pretest_whatsapp"]["right"] == {"type": "messages", "sent": 2}  # the failed one is not shown
    assert lines["pretest_whatsapp"]["state"] == "done"
    assert lines["welcome_whatsapp"]["right"] == {"type": "messages", "sent": 3}
    registration = next(s for s in data["journey"]["steps"] if s["key"] == "registration")
    assert registration["subtitle"] == "18 Nov"

    # 3. Camp day: two samples collected (one without a booking id does not count).
    await db.execute(text(
        "update participant_blood_bookings set collected_at = :t, booking_id = 'B' || engagement_participant_id, "
        "barcode = 'BC1' where engagement_participant_id = any(:ids)"), {"t": T0 + timedelta(days=1), "ids": pids[:2]})
    await db.execute(text(
        "update participant_blood_bookings set collected_at = :t where engagement_participant_id = :p"),
        {"t": T0 + timedelta(days=1), "p": pids[2]})
    await db.commit()
    lines = _by_key(await _get(async_client, eid))
    assert lines["samples_collected"]["right"] == {"type": "count", "n": 2, "d": 3}
    assert lines["samples_collected"]["state"] == "partial"
    assert lines["samples_collected"]["sub"] == "19 Nov: 2 of 3"
    assert lines["barcode_recorded"]["right"] == {"type": "count", "n": 2, "d": 2}

    # 4. Reports: one blood report and one Bio-AI JSON + PDF.
    await db.execute(text(
        "update participant_blood_bookings set diagnostic_report_url = 'https://r.example/x.pdf', "
        "report_received_at = :t where engagement_participant_id = :p"), {"t": T0 + timedelta(days=2), "p": pids[0]})
    db.add(IndividualHealthReport(user_id=pids[0], engagement_id=eid, reports={"score": 80},
                                  report_url="https://r.example/bio.pdf", report_received_at=T0 + timedelta(days=3)))
    await db.commit()
    lines = _by_key(await _get(async_client, eid))
    assert lines["blood_report_received"]["right"] == {"type": "count", "n": 1, "d": 2}
    assert "bioai_json" not in lines
    assert lines["bioai_pdf"]["right"] == {"type": "number", "n": 1}
    assert lines["bioai_pdf"]["state"] == "partial"  # 1 of 2 collected
    assert lines["blood_report_sent"]["right"] == {"type": "count", "n": 0, "d": 3}
    assert lines["bioai_sent"]["right"] == {"type": "count", "n": 0, "d": 3}

    # 4b. Reports sent: same rule as the Overview cards (sent WhatsApp or email per participant).
    db.add(Notification(service_key=service_key, status="sent", channel="email", engagement_id=eid,
                        event_code="reports.blood_ready", user={"user_ids": [pids[0]]}))
    db.add(Notification(service_key=service_key, status="sent", channel="whatsapp", engagement_id=eid,
                        event_code="reports.blood_ready", user={"user_ids": [pids[0]]}))
    db.add(Notification(service_key=service_key, status="failed", channel="whatsapp", engagement_id=eid,
                        event_code="reports.blood_ready", user={"user_ids": [pids[1]]}))
    db.add(Notification(service_key=service_key, status="sent", channel="whatsapp", engagement_id=eid,
                        event_code="reports.bioai_ready", user={"user_ids": [pids[0]]}))
    await db.commit()
    lines = _by_key(await _get(async_client, eid))
    assert lines["blood_report_sent"]["right"] == {"type": "count", "n": 1, "d": 3}
    assert lines["bioai_sent"]["right"] == {"type": "count", "n": 1, "d": 3}
    assert not {"blood_report_whatsapp", "blood_report_email", "bioai_email", "bioai_whatsapp"} & set(lines)

    # 5. Consultations: two opt in, one consent by OTP, one done with a summary.
    for pid in pids[:2]:
        db.add(ConsultationBooking(engagement_participant_id=pid, expert_type="doctor", want=True))
    await db.commit()
    await db.execute(text(
        "update consultation_bookings set done = true, consultation_summary = 'Diet advice', "
        "consultation_done_at = :t where engagement_participant_id = :p"), {"t": T0 + timedelta(days=3), "p": pids[0]})
    session_id = (await db.execute(text(
        "insert into auth_otp_sessions (user_id, otp_hash, otp_expires_at, created_at) "
        "values (:u, 'x', :t, :t) returning session_id"), {"u": pids[0], "t": T0})).scalar_one()
    await db.execute(text(
        "insert into camp_consultation_request_otp_contexts (auth_otp_session_id, engagement_id, "
        "engagement_participant_id, expert_type, consent, intent, consumed_at) "
        "values (:s, :e, :p, 'doctor', '{}', 'consent', :t)"), {"s": session_id, "e": eid, "p": pids[0], "t": T0})
    await db.commit()
    data = await _get(async_client, eid)
    lines = _by_key(data)
    assert lines["opted_in"]["state"] == "done" and lines["opted_in"]["sub"] == "Doctor"
    assert lines["consent_taken"]["right"] == {"type": "count", "n": 1, "d": 2}
    assert lines["consultation_done"]["right"] == {"type": "count", "n": 1, "d": 2}
    assert lines["summary_written"]["right"] == {"type": "count", "n": 1, "d": 1}

    # 6. Closure: Needs attention lives only here, zero items hidden.
    steps = data["journey"]["steps"]
    for step in steps[:-1]:
        assert "attention" not in step
    attention = {a["key"]: a["n"] for a in steps[-1]["attention"]}
    assert attention == {"not_collected": 1, "questionnaire_open": 3, "bioai_missing": 1, "consultation_open": 1}
    assert "%" not in json.dumps(data)


@pytest.mark.asyncio
async def test_camp_journey_api_type_without_consultation(async_client, test_db_session):
    db = test_db_session
    eid = 970102
    await _seed_camp(db, eid=eid, type_code="bio_ai", type_name="BioAI", people=1)
    data = await _get(async_client, eid)
    keys = [s["key"] for s in data["journey"]["steps"]]
    assert "consultations" not in keys
    assert not set(_by_key(data)) & CONSULTATION_LINES
    assert data["header"]["offers_consultation"] is False


@pytest.mark.asyncio
async def test_camp_journey_api_blood_test_has_no_bioai(async_client, test_db_session):
    db = test_db_session
    eid = 970103
    await _seed_camp(db, eid=eid, type_code="blood_test", type_name="Blood Test", people=1)
    data = await _get(async_client, eid)
    assert not set(_by_key(data)) & BIOAI_LINES
    assert data["header"]["offers_bio_ai"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("org, collection, reason_part", [
    (False, "camp_collection", "no organization"),
    (True, "home_collection", "camp collection"),
])
async def test_camp_journey_api_not_applicable(async_client, test_db_session, org, collection, reason_part):
    db = test_db_session
    eid = 970104 if org else 970105
    await _seed_camp(db, eid=eid, type_code="bio_ai", type_name="BioAI", people=1, org=org, collection=collection)
    data = await _get(async_client, eid)
    assert data["applies"] is False and data["journey"] is None
    assert reason_part in data["reason"]


@pytest.mark.asyncio
async def test_camp_journey_api_needs_an_employee(async_client, test_db_session):
    res = await async_client.get("/engagements/970101/camp-journey")
    assert res.status_code in (401, 403)


@pytest.mark.asyncio
async def test_camp_journey_api_unknown_engagement(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=EMPLOYEE_ID, role="admin")
    await test_db_session.commit()
    res = await async_client.get("/engagements/979999/camp-journey", headers=employee_auth_header(EMPLOYEE_ID))
    assert res.status_code == 404
