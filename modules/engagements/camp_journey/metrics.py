"""Numbers and facts behind the Camp Journey.

One aggregate query per table group (never row by row). Every value lands in a flat dict keyed by
the names in METRIC_KEYS, which is what camp_journey_config.json may reference. Counts reuse the
same rules as the Overview progress cards (current blood booking, questionnaire KPI) so both
screens always agree.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from modules.dashboard.report_sent_kpi import (
    EVENT_BIOAI_READY,
    EVENT_BLOOD_READY,
    count_report_sent_for_engagement,
    notification_user_ids,
)
from modules.engagements.blood_bookings_repository import current_blood_booking_subquery
from modules.engagements.models import Engagement, EngagementParticipant
from modules.engagements.slot_detail_dates import (
    _blood_collection_section,
    _consultation_section,
    enabled_blood_collection_dates,
    enabled_consultation_dates,
)
from modules.notifications.models import Notification
from modules.reports.questionnaire_kpi_completion import questionnaire_kpi_counts_for_engagement

IST = ZoneInfo("Asia/Kolkata")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
FITPRINT_PACKAGE_CODE = "MY_FITNESS_PRINT"
NOTIFICATION_SENT = "sent"  # same status test as the Overview report sent counts

METRIC_KEYS = frozenset({
    # engagement
    "engagement.code", "engagement.name", "engagement.camp_no", "engagement.created_at", "engagement.created_day",
    "engagement.city", "engagement.address", "engagement.start_date", "engagement.end_date", "engagement.end_day",
    "engagement.type_name", "engagement.payment_label", "engagement.consultation_label", "engagement.expert_types",
    # organization
    "org.name", "org.industry",
    # packages and settings
    "assessment.package_name", "diagnostic.package_label",
    "flags.fitprint", "flags.metsights_profiles", "flags.copy_previous",
    # slots
    "slots.collection_days", "slots.collection_rooms", "slots.collection_hours",
    "slots.consultation_days", "slots.consultation_rooms", "slots.consultation_hours",
    # team and rules
    "team.ops_staff", "team.phlebos", "team.experts", "team.total", "notify.rules", "notify.events",
    # participants and assessments
    "participants.total", "participants.with_metsights_profile", "participants.first_at", "participants.last_at",
    "participants.range", "assessments.primary", "assessments.fitprint",
    # blood
    "blood.slot_booked", "blood.slots_by_day", "blood.collected", "blood.collected_by_day", "blood.barcode",
    "blood.report_received", "blood.report_sent", "blood.not_collected", "reports.range",
    # questionnaire
    "questionnaire.complete", "questionnaire.partial", "questionnaire.not_started", "questionnaire.not_complete",
    # Bio-AI
    "bioai.json", "bioai.pdf", "bioai.missing", "bioai.report_sent",
    # consultations
    "consultations.opted_in", "consultations.consent_taken", "consultations.done", "consultations.summary",
    "consultations.open",
})


# ------------------------------------------------------------------------------------------------
# Formatting (dates in IST, month names fixed so output never depends on the server locale)
# ------------------------------------------------------------------------------------------------

def fmt_date(value: date) -> str:
    return f"{value.day} {MONTHS[value.month - 1]} {value.year}"


def fmt_day(value: date) -> str:
    return f"{value.day} {MONTHS[value.month - 1]}"


def fmt_time(value: datetime) -> str:
    local = value.astimezone(IST) if value.tzinfo else value
    return f"{local.day} {MONTHS[local.month - 1]}, {local:%H:%M}"


def ist_date(value: datetime) -> date:
    return (value.astimezone(IST) if value.tzinfo else value).date()


def fmt_days(days: list[date]) -> str | None:
    """'19 Nov', '19 and 20 Nov', '19, 20 and 21 Nov', '30 Nov and 1 Dec', or a range for long camps."""
    days = sorted(set(days))
    if not days:
        return None
    if len(days) > 4:
        return f"{fmt_range(days[0], days[-1])} ({len(days)} days)"
    same_month = all((d.year, d.month) == (days[0].year, days[0].month) for d in days)
    parts = [str(d.day) for d in days] if same_month else [fmt_day(d) for d in days]
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return f"{joined} {MONTHS[days[0].month - 1]}" if same_month else joined


def fmt_range(first: date | None, last: date | None) -> str | None:
    if first is None or last is None:
        return None
    if first == last:
        return fmt_day(first)
    if (first.year, first.month) == (last.year, last.month):
        return f"{first.day} to {last.day} {MONTHS[last.month - 1]}"
    return f"{fmt_day(first)} to {fmt_day(last)}"


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value)).strip()


def _section_rooms_hours(section: dict[str, Any] | None, days: list[date]) -> tuple[str | None, str | None]:
    """Active cabin names and the earliest start to latest end across the enabled days."""
    if not isinstance(section, dict) or not days:
        return None, None
    wanted = {d.isoformat() for d in days}
    rooms: list[str] = []
    starts: list[str] = []
    ends: list[str] = []
    for key, day in section.items():
        if key not in wanted or not isinstance(day, dict):
            continue
        for cabin in day.get("cabins") or []:
            if not isinstance(cabin, dict) or cabin.get("is_active") is False:
                continue
            name = _text(cabin.get("cabin_name"))
            if name and name not in rooms:
                rooms.append(name)
            if _text(cabin.get("start_time")):
                starts.append(_text(cabin.get("start_time")))
            if _text(cabin.get("end_time")):
                ends.append(_text(cabin.get("end_time")))
    hours = f"{min(starts)} to {max(ends)}" if starts and ends else None
    return (", ".join(rooms) or None), hours


@dataclass
class CampMetrics:
    values: dict[str, Any]
    # (event_code, channel) -> {"sent": int (distinct people reached), "visible": bool}
    messages: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)


async def _one(db: AsyncSession, sql: str, **params: Any):
    return (await db.execute(text(sql), params)).mappings().first() or {}


async def _all(db: AsyncSession, sql: str, **params: Any):
    return list((await db.execute(text(sql), params)).mappings().all())


async def collect_camp_metrics(
    db: AsyncSession,
    *,
    engagement: Engagement,
    type_name: str | None,
    slot_detail: dict[str, Any] | None,
) -> CampMetrics:
    eid = int(engagement.engagement_id)
    v: dict[str, Any] = {key: None for key in METRIC_KEYS}

    # -- engagement -------------------------------------------------------------------------------
    created_at = engagement.created_at
    v["engagement.code"] = _text(engagement.engagement_code) or None
    v["engagement.name"] = _text(engagement.engagement_name) or None
    v["engagement.camp_no"] = str(engagement.camp_no) if engagement.camp_no is not None else None  # an id, not a count
    v["engagement.created_at"] = created_at
    v["engagement.created_day"] = fmt_day(ist_date(created_at)) if created_at else None
    v["engagement.city"] = _text(engagement.city) or None
    v["engagement.address"] = _text(engagement.address) or None
    v["engagement.start_date"] = engagement.start_date
    v["engagement.end_date"] = engagement.end_date
    v["engagement.end_day"] = fmt_day(engagement.end_date) if engagement.end_date else None
    v["engagement.type_name"] = type_name
    payment = _text(engagement.payment_type)
    v["engagement.payment_label"] = {"paid_by_group": "paid by company", "paid_by_patient": "paid by participant"}.get(
        payment
    )

    expert_labels = {
        row["type_key"]: row["type"]
        for row in await _all(db, "select type_key, type from expert_types")
    }
    consultations = engagement.consultations if isinstance(engagement.consultations, dict) else {}
    experts = [expert_labels.get(k, k.replace("_", " ").title()) for k, on in consultations.items() if on is True]
    v["engagement.expert_types"] = ", ".join(experts) or None
    mode = _text(engagement.consultation_mode)
    if mode:
        v["engagement.consultation_label"] = mode.title() + (f" ({', '.join(experts)})" if experts else "")

    # -- organization -----------------------------------------------------------------------------
    if engagement.organization_id is not None:
        org = await _one(
            db,
            "select o.name, coalesce(i.industry, o.industry_key) as industry from organizations o "
            "left join industries i on i.industry_key = o.industry_key where o.organization_id = :oid",
            oid=int(engagement.organization_id),
        )
        v["org.name"] = _text(org.get("name")) or None
        v["org.industry"] = _text(org.get("industry")) or None

    # -- packages and settings --------------------------------------------------------------------
    if engagement.assessment_package_id is not None:
        pkg = await _one(
            db, "select display_name from assessment_packages where package_id = :pid",
            pid=int(engagement.assessment_package_id),
        )
        v["assessment.package_name"] = _text(pkg.get("display_name")) or None
    diag_ids = {
        "all": engagement.diagnostic_package_id,
        "men": engagement.diagnostic_package_id_male,
        "women": engagement.diagnostic_package_id_female,
    }
    ids = [int(x) for x in diag_ids.values() if x is not None]
    if ids:
        names = {
            int(r["diagnostic_package_id"]): _text(r["package_name"])
            for r in await _all(
                db,
                "select diagnostic_package_id, package_name from diagnostic_package "
                "where diagnostic_package_id = any(:ids)",
                ids=ids,
            )
        }
        if diag_ids["men"] is not None or diag_ids["women"] is not None:
            parts = []
            if diag_ids["men"] is not None:
                parts.append(f"Men: {names.get(int(diag_ids['men'])) or diag_ids['men']}")
            if diag_ids["women"] is not None:
                parts.append(f"Women: {names.get(int(diag_ids['women'])) or diag_ids['women']}")
            v["diagnostic.package_label"] = " · ".join(parts)
        elif diag_ids["all"] is not None:
            v["diagnostic.package_label"] = names.get(int(diag_ids["all"])) or f"#{diag_ids['all']}"
    on_off = lambda flag: "on" if flag else "off"  # noqa: E731
    v["flags.fitprint"] = on_off(engagement.enroll_for_fitprint_full)
    v["flags.metsights_profiles"] = on_off(engagement.create_profile_on_metsights)
    v["flags.copy_previous"] = on_off(engagement.load_prev_assessment_questionnaires)

    # -- slots ------------------------------------------------------------------------------------
    collection_days = enabled_blood_collection_dates(slot_detail)
    consultation_days = enabled_consultation_dates(slot_detail)
    v["slots.collection_days"] = fmt_days(collection_days)
    v["slots.collection_rooms"], v["slots.collection_hours"] = _section_rooms_hours(
        _blood_collection_section(slot_detail), collection_days
    )
    v["slots.consultation_days"] = fmt_days(consultation_days)
    v["slots.consultation_rooms"], v["slots.consultation_hours"] = _section_rooms_hours(
        _consultation_section(slot_detail), consultation_days
    )

    # -- team and notification rules --------------------------------------------------------------
    team = await _one(
        db,
        "select count(distinct a.employee_id) as ops, "
        "count(distinct a.partner_id) filter (where p.role::text = 'phlebo') as phlebos, "
        "count(distinct a.partner_id) filter (where p.role::text = 'expert') as experts "
        "from onboarding_assistant_assignment a left join partners p on p.partner_id = a.partner_id "
        "where a.engagement_id = :eid",
        eid=eid,
    )
    v["team.ops_staff"] = int(team.get("ops") or 0)
    v["team.phlebos"] = int(team.get("phlebos") or 0)
    v["team.experts"] = int(team.get("experts") or 0)
    v["team.total"] = v["team.ops_staff"] + v["team.phlebos"] + v["team.experts"]

    rules = await _all(
        db,
        "select event_code, lower(coalesce(delivery_channel, '')) as channel, notification_services "
        "from engagement_notifications where engagement_id = :eid",
        eid=eid,
    )
    v["notify.rules"] = len(rules)
    v["notify.events"] = len({r["event_code"] for r in rules if r["event_code"]})

    # -- participants and assessments -------------------------------------------------------------
    people = await _one(
        db,
        "select count(*) as total, "
        "count(*) filter (where coalesce(btrim(u.metsights_profile_id), '') <> '') as with_profile "
        "from engagement_participants ep join users u on u.user_id = ep.user_id where ep.engagement_id = :eid",
        eid=eid,
    )
    v["participants.total"] = int(people.get("total") or 0)
    v["participants.with_metsights_profile"] = int(people.get("with_profile") or 0)

    assess = await _one(
        db,
        "select min(ai.assigned_at) as first_at, max(ai.assigned_at) as last_at, "
        "count(distinct ai.user_id) filter (where ai.package_id = :primary_id) as primary_users, "
        "count(distinct ai.user_id) filter (where ap.package_code = :fitprint) as fitprint_users "
        "from assessment_instances ai join assessment_packages ap on ap.package_id = ai.package_id "
        "join engagement_participants ep on ep.engagement_id = ai.engagement_id and ep.user_id = ai.user_id "
        "where ai.engagement_id = :eid",
        eid=eid,
        primary_id=int(engagement.assessment_package_id or 0),
        fitprint=FITPRINT_PACKAGE_CODE,
    )
    v["participants.first_at"] = assess.get("first_at")
    v["participants.last_at"] = assess.get("last_at")
    if v["participants.first_at"] and v["participants.last_at"]:
        v["participants.range"] = fmt_range(ist_date(v["participants.first_at"]), ist_date(v["participants.last_at"]))
    v["assessments.primary"] = int(assess.get("primary_users") or 0)
    v["assessments.fitprint"] = int(assess.get("fitprint_users") or 0)

    # -- blood: one current booking per participant (same rule as the Overview cards) ---------------
    curr = current_blood_booking_subquery()
    has_booking_id = and_(curr.c.booking_id.is_not(None), func.btrim(curr.c.booking_id) != "")
    collected = and_(curr.c.collected_at.is_not(None), has_booking_id)
    blood_rows = (
        await db.execute(
            select(
                curr.c.collection_date.label("day"),
                func.count().label("booked"),
                func.count().filter(collected).label("collected"),
                func.count().filter(and_(collected, func.coalesce(func.btrim(curr.c.barcode), "") != "")).label(
                    "barcode"
                ),
                func.count()
                .filter(and_(collected, func.coalesce(func.btrim(curr.c.diagnostic_report_url), "") != ""))
                .label("report"),
                func.min(curr.c.report_received_at).label("report_first"),
                func.max(curr.c.report_received_at).label("report_last"),
            )
            .select_from(curr)
            .join(
                EngagementParticipant,
                EngagementParticipant.engagement_participant_id == curr.c.engagement_participant_id,
            )
            .where(EngagementParticipant.engagement_id == eid)
            .group_by(curr.c.collection_date)
            .order_by(curr.c.collection_date)
        )
    ).mappings().all()
    dated = [r for r in blood_rows if r["day"] is not None]
    v["blood.slot_booked"] = sum(int(r["booked"]) for r in dated)
    v["blood.collected"] = sum(int(r["collected"]) for r in blood_rows)
    v["blood.barcode"] = sum(int(r["barcode"]) for r in blood_rows)
    v["blood.report_received"] = sum(int(r["report"]) for r in blood_rows)
    v["blood.not_collected"] = max(v["participants.total"] - v["blood.collected"], 0)
    if dated:
        v["blood.slots_by_day"] = " · ".join(f"{fmt_day(r['day'])}: {int(r['booked'])}" for r in dated)
        v["blood.collected_by_day"] = " · ".join(
            f"{fmt_day(r['day'])}: {int(r['collected'])} of {int(r['booked'])}" for r in dated
        )
    firsts = [r["report_first"] for r in blood_rows if r["report_first"] is not None]
    lasts = [r["report_last"] for r in blood_rows if r["report_last"] is not None]
    if firsts and lasts:
        v["reports.range"] = fmt_range(ist_date(min(firsts)), ist_date(max(lasts)))

    # -- questionnaire (camp KPI rules, as on the Overview cards) ---------------------------------
    kpi = await questionnaire_kpi_counts_for_engagement(db, engagement_id=eid)
    v["questionnaire.complete"] = int(kpi.get("filled") or 0)
    v["questionnaire.partial"] = int(kpi.get("partially_filled") or 0)
    v["questionnaire.not_started"] = int(kpi.get("not_started") or 0)
    v["questionnaire.not_complete"] = max(v["participants.total"] - v["questionnaire.complete"], 0)

    # -- Bio-AI -----------------------------------------------------------------------------------
    bio = await _one(
        db,
        "select count(distinct ihr.user_id) filter (where ihr.reports is not null) as json_users, "
        "count(distinct ihr.user_id) filter (where ihr.reports is not null "
        "and coalesce(btrim(ihr.report_url), '') <> '') as pdf_users "
        "from individual_health_report ihr "
        "join engagement_participants ep on ep.engagement_id = ihr.engagement_id and ep.user_id = ihr.user_id "
        "where ihr.engagement_id = :eid",
        eid=eid,
    )
    v["bioai.json"] = int(bio.get("json_users") or 0)
    v["bioai.pdf"] = int(bio.get("pdf_users") or 0)
    v["bioai.missing"] = max(v["blood.collected"] - v["bioai.json"], 0)

    # -- reports sent: exactly the Overview "Blood report sent" / "Bio-AI report sent" counts ------
    # (distinct enrolled participants with a sent WhatsApp or email for the report event)
    v["blood.report_sent"] = await count_report_sent_for_engagement(db, engagement_id=eid, event_code=EVENT_BLOOD_READY)
    v["bioai.report_sent"] = await count_report_sent_for_engagement(db, engagement_id=eid, event_code=EVENT_BIOAI_READY)

    # -- consultations ----------------------------------------------------------------------------
    consult = await _one(
        db,
        "select count(distinct cb.engagement_participant_id) filter (where cb.want) as opted_in, "
        "count(distinct cb.engagement_participant_id) filter (where cb.done) as done, "
        "count(distinct cb.engagement_participant_id) filter (where cb.done "
        "and coalesce(btrim(cb.consultation_summary), '') <> '') as summary "
        "from consultation_bookings cb join engagement_participants ep "
        "on ep.engagement_participant_id = cb.engagement_participant_id where ep.engagement_id = :eid",
        eid=eid,
    )
    consent = await _one(
        db,
        "select count(distinct engagement_participant_id) as consent from camp_consultation_request_otp_contexts "
        "where engagement_id = :eid and intent = 'consent' and consumed_at is not null",
        eid=eid,
    )
    v["consultations.opted_in"] = int(consult.get("opted_in") or 0)
    v["consultations.done"] = int(consult.get("done") or 0)
    v["consultations.summary"] = int(consult.get("summary") or 0)
    v["consultations.consent_taken"] = int(consent.get("consent") or 0)
    v["consultations.open"] = max(v["consultations.opted_in"] - v["consultations.done"], 0)

    # -- messages ---------------------------------------------------------------------------------
    messages = await _collect_messages(db, eid=eid, rules=rules)
    return CampMetrics(values=v, messages=messages)


async def _collect_messages(
    db: AsyncSession, *, eid: int, rules: list[Any]
) -> dict[tuple[str, str], dict[str, Any]]:
    """People the message was sent to, per (event, channel).

    Only notifications with status "sent" count (the same test as the Overview report sent cards).
    "sent" is the number of distinct people reached, not the number of notification rows: one bulk
    row lists many people in user.user_ids, so counting rows would undercount. A sent row that names
    no user ids (e.g. a message to staff) counts as one recipient.

    A notification counts for an event when its event_code matches, or when it has no event_code
    but was sent through one of the services the engagement's rule for that event uses (older rows).
    A line is visible when the engagement has a rule for that event and channel, or when such
    messages were sent anyway (a rule can send through services of another channel).
    """
    services_by_event: dict[str, set[str]] = {}
    rule_pairs: set[tuple[str, str]] = set()
    for rule in rules:
        event = _text(rule["event_code"])
        if not event:
            continue
        rule_pairs.add((event, _text(rule["channel"]).lower()))
        for svc in rule["notification_services"] or []:
            key = _text(svc.get("service_key")) if isinstance(svc, dict) else _text(svc)
            if key:
                services_by_event.setdefault(event, set()).add(key)

    rows = (
        await db.execute(
            select(
                Notification.notification_id,
                Notification.event_code,
                Notification.channel,
                Notification.service_key,
                Notification.user,
            ).where(
                Notification.engagement_id == eid,
                Notification.status == NOTIFICATION_SENT,
            )
        )
    ).all()

    # (event, channel) -> recipient keys: ("u", user_id) per person, ("n", notification_id) when none named
    recipients: dict[tuple[str, str], set[tuple[str, int]]] = {}
    for notification_id, event_code, channel_raw, service_key, user_payload in rows:
        channel = _text(channel_raw).lower()
        events = [_text(event_code)] if _text(event_code) else [
            ev for ev, keys in services_by_event.items() if _text(service_key) in keys
        ]
        if not events:
            continue
        user_ids = notification_user_ids(user_payload)
        if not user_ids and isinstance(user_payload, dict) and user_payload.get("user_id") is not None:
            try:
                user_ids = {int(user_payload["user_id"])}
            except (TypeError, ValueError):
                user_ids = set()
        keys = {("u", uid) for uid in user_ids} or {("n", int(notification_id))}
        for event in events:
            recipients.setdefault((event, channel), set()).update(keys)

    out: dict[tuple[str, str], dict[str, Any]] = {
        pair: {"sent": len(keys), "visible": bool(keys)} for pair, keys in recipients.items()
    }
    for pair in rule_pairs:
        out.setdefault(pair, {"sent": 0, "visible": False})["visible"] = True
    return out
