"""User Journey page: one journey per engagement the user is enrolled in.

Reads the facts for every event in journey_config.json from the database and hands them to
the pure engine. The steps shown come only from the engagement's combination
(engagement_type | blood_collection_type | payment_type | consultation_mode).
"""

from __future__ import annotations

from datetime import date, time
from typing import Any

from sqlalchemy import String, bindparam, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.assessments.models import (
    AssessmentCategoryProgress,
    AssessmentInstance,
    AssessmentPackage,
    AssessmentPackageCategory,
)
from modules.engagements.models import (
    Engagement,
    EngagementParticipant,
    EngagementType,
    ParticipantBloodBooking,
)
from modules.experts.models import ConsultationBooking
from modules.notifications.load_bioai_reports import is_registered_bio_ai_pdf_url
from modules.notifications.models import Notification, NotificationService
from modules.organizations.models import Organization
from modules.payments.models import Booking, Payment
from modules.questionnaire.models import QuestionnaireCategory
from modules.reports.blood_report_archival import is_persistable_blood_report_url
from modules.reports.models import IndividualHealthReport
from modules.users.models import User
from modules.users.user_journey.config import load_journey_config
from modules.users.user_journey.engine import Fact, build_journey, journey_key

_BLOOD_PARAMETERS_CATEGORY_KEY = "blood-parameters"
_VIFC_PACKAGE_CODE = "vifc"
_BOOKING_FULFILLMENT_FAILED = "failed"

_PROVIDER_LABELS = {
    "healthians": "Healthians",
    "orange_health": "Orange Health",
    "redcliffe": "Redcliffe",
    "healthlabs": "HealthLabs",
}


def _fmt_date(value: date | None) -> str | None:
    return value.strftime("%d %b %Y").lstrip("0") if value else None


def _fmt_time(value: time | None) -> str | None:
    if value is None:
        return None
    return value.strftime("%I:%M %p").lstrip("0")


def _provider_label(value: str | None) -> str | None:
    if not value:
        return None
    return _PROVIDER_LABELS.get(value.strip().lower(), value)


def _amount_rupees(paise: int | None) -> str | None:
    if paise is None:
        return None
    rupees = paise / 100
    return f"{rupees:,.0f}" if rupees == int(rupees) else f"{rupees:,.2f}"


def _text(value: Any) -> str:
    """String form of a column value; enum members give their value, not 'Enum.member'."""
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    return str(raw).strip()


class UserJourneyService:
    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self._config = config or load_journey_config()

    async def get_user_journeys(self, db: AsyncSession, *, employee, user_id: int) -> dict[str, Any]:
        if employee is None:
            raise AppError(status_code=403, error_code="FORBIDDEN", message="You do not have permission to perform this action")
        user = (await db.execute(select(User).where(User.user_id == user_id))).scalar_one_or_none()
        if user is None:
            raise AppError(status_code=404, error_code="USER_NOT_FOUND", message="User does not exist")

        rows = (
            await db.execute(
                select(EngagementParticipant, Engagement, EngagementType, Organization)
                .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
                .outerjoin(EngagementType, EngagementType.id == Engagement.engagement_type)
                .outerjoin(Organization, Organization.organization_id == Engagement.organization_id)
                .where(EngagementParticipant.user_id == user_id)
                .order_by(Engagement.created_at.desc(), Engagement.engagement_id.desc())
            )
        ).all()

        engagements: list[dict[str, Any]] = []
        seen: set[int] = set()
        for participant, engagement, etype, org in rows:
            eid = int(engagement.engagement_id)
            if eid in seen:
                continue
            seen.add(eid)
            engagements.append(await self._engagement_journey(db, user, participant, engagement, etype, org))

        return {"user_id": int(user.user_id), "engagements": engagements}

    # ------------------------------------------------------------------ per engagement

    async def _engagement_journey(self, db, user, participant, engagement, etype, org) -> dict[str, Any]:
        type_code = _text(etype.code) if etype else ""
        key = journey_key(
            type_code,
            _text(engagement.blood_collection_type) or None,
            _text(engagement.payment_type) or None,
            _text(engagement.consultation_mode) or None,
            self._config,
        )
        facts = await self._collect_facts(db, user, participant, engagement, org)
        journey = build_journey(self._config, key, facts)

        consult = facts.get("_consultation")
        blood = facts.get("_blood")
        booked_at = None
        if journey:
            booking_step = next((s for s in journey["steps"] if s["name"] == "Booking"), None)
            first = booking_step["lines"][0] if booking_step and booking_step["lines"] else None
            if first and first["right"]["type"] == "time":
                booked_at = first["right"]["value"]

        return {
            "engagement_id": int(engagement.engagement_id),
            "engagement_name": engagement.engagement_name,
            "engagement_code": engagement.engagement_code,
            "engagement_type": type_code or None,
            "engagement_type_name": (etype.display_name if etype else None) or type_code or "Engagement",
            "engagement_status": _text(engagement.status) or None,
            "combination": {
                "engagement_type": type_code or None,
                "blood_collection_type": _text(engagement.blood_collection_type) or None,
                "payment_type": _text(engagement.payment_type) or None,
                "consultation_mode": _text(engagement.consultation_mode) or None,
            },
            "summary": {
                "booked_at": booked_at,
                "collection_date": blood.collection_date.isoformat() if blood and blood.collection_date else None,
                "consultation_date": consult.consultation_date.isoformat() if consult and consult.consultation_date else None,
                "consultation_slot": consult.consultation_slot if consult else None,
            },
            "journey": journey,
            "unsupported_reason": None if journey else self._unsupported_reason(type_code, engagement, key),
        }

    @staticmethod
    def _unsupported_reason(type_code: str, engagement, key: str) -> str:
        if not type_code:
            return "This engagement has no engagement type set, so its journey can't be shown."
        missing = []
        _type, collection, payment, mode = key.split("|")
        if collection == "?":
            missing.append("blood collection type")
        if payment == "?":
            missing.append("payment type")
        if mode == "?":
            missing.append("consultation mode")
        if missing:
            return f"This engagement has no {' or '.join(missing)} set, so its journey can't be shown."
        return f"No journey is configured for this engagement's combination ({key.replace('|', ', ')})."

    async def _collect_facts(self, db, user, participant, engagement, org) -> dict[str, Any]:
        uid = int(user.user_id)
        eid = int(engagement.engagement_id)
        epid = int(participant.engagement_participant_id)
        f: dict[str, Any] = {}

        # Account / Setup / onboarding
        f["account_created"] = Fact(done=user.created_at is not None, at=user.created_at)
        f["engagement_created"] = Fact(
            done=True,
            at=engagement.created_at,
            values={"engagement_name": engagement.engagement_name, "engagement_code": engagement.engagement_code},
        )
        f["engagement_dates"] = Fact(
            done=bool(engagement.start_date and engagement.end_date),
            values={"start_date": _fmt_date(engagement.start_date), "end_date": _fmt_date(engagement.end_date)},
        )
        f["user_onboarded"] = Fact(done=True)
        f["engagement_completed"] = Fact(
            done=_text(engagement.status).lower() == "completed", on_date=engagement.end_date
        )

        # Blood booking (primary for "created"; current active row for slot / collection / report)
        blood_rows = list(
            (
                await db.execute(
                    select(ParticipantBloodBooking)
                    .where(ParticipantBloodBooking.engagement_participant_id == epid)
                    .order_by(ParticipantBloodBooking.id.desc())
                )
            ).scalars().all()
        )
        primary = next((r for r in blood_rows if _text(r.relation) == "primary"), None)
        current = next((r for r in blood_rows if _text(r.status) == "active"), None) or primary
        f["_blood"] = current

        fulfillment_failed = _text(participant.booking_fulfillment_status).lower() == _BOOKING_FULFILLMENT_FAILED
        booking_fact = Fact(
            done=primary is not None,
            at=primary.created_at if primary else None,
            failed=fulfillment_failed,
            reason=_text(participant.booking_fulfillment_error) or ("Lab booking failed" if fulfillment_failed else None),
        )
        f["bioai_booking_created"] = booking_fact
        f["blood_booking_created"] = booking_fact

        slot_values = {
            "collection_date": _fmt_date(current.collection_date) if current else None,
            "collection_time": _fmt_time(current.collection_time) if current else None,
            "diagnostic_provider": _provider_label(_text(current.diagnostic_provider)) if current else None,
            "collection_cabin": _text(current.collection_cabin) or None if current else None,
        }
        has_slot = bool(current and current.collection_date)
        f["slot_home"] = Fact(done=has_slot, values=slot_values)
        f["slot_camp"] = Fact(done=has_slot, values=slot_values)
        collected_at = current.collected_at if current else None
        f["sample_home"] = Fact(done=collected_at is not None, at=collected_at)
        f["sample_camp"] = Fact(done=collected_at is not None, at=collected_at)

        report_url = _text(current.diagnostic_report_url) if current else ""
        report_loaded = bool(report_url and is_persistable_blood_report_url(report_url))
        f["blood_report_loaded"] = Fact(
            done=report_loaded,
            at=current.report_received_at if current and report_loaded else None,
            values={"diagnostic_provider": slot_values["diagnostic_provider"] or "lab"},
        )

        # Payment (paid_by_patient) / organization (paid_by_group)
        f["payment_completed"] = await self._payment_fact(db, uid, eid, participant)
        f["paid_by_group"] = Fact(done=bool(org and org.name), values={"organization_name": org.name if org else None})

        # Consultation
        consult = (
            await db.execute(
                select(ConsultationBooking)
                .where(ConsultationBooking.engagement_participant_id == epid)
                .order_by(ConsultationBooking.want.desc(), ConsultationBooking.consultation_id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        f["_consultation"] = consult
        consult_values = {
            "consultation_date": _fmt_date(consult.consultation_date) if consult else None,
            "consultation_slot": _text(consult.consultation_slot) or None if consult else None,
            "meet_link": _text(consult.meet_link) or None if consult else None,
            "consultation_cabin": _text(consult.consultation_cabin) or None if consult else None,
            "engagement_address": _text(engagement.address) or None,
        }
        has_slot_selected = bool(consult and consult.consultation_date)
        f["consult_slot_selected"] = Fact(
            done=has_slot_selected, at=consult.created_at if consult else None, values=consult_values
        )
        f["consult_booked"] = Fact(
            done=bool(consult and consult.want and consult.consultation_date),
            at=consult.created_at if consult else None,
            values=consult_values,
        )
        f["consult_online"] = Fact(done=bool(consult_values["meet_link"]), values=consult_values)
        f["consult_offline"] = Fact(done=bool(consult_values["consultation_cabin"]), values=consult_values)
        f["consult_done"] = Fact(
            done=bool(consult and consult.done), at=consult.consultation_done_at if consult else None
        )

        # Assessments
        instances = list(
            (
                await db.execute(
                    select(AssessmentInstance, AssessmentPackage)
                    .join(AssessmentPackage, AssessmentPackage.package_id == AssessmentInstance.package_id)
                    .where(AssessmentInstance.user_id == uid, AssessmentInstance.engagement_id == eid)
                    .order_by(AssessmentInstance.assessment_instance_id.asc())
                )
            ).all()
        )
        vifc = next(
            (i for i, p in instances if _text(p.package_code).lower() == _VIFC_PACKAGE_CODE), None
        )
        non_vifc = [i for i, p in instances if _text(p.package_code).lower() != _VIFC_PACKAGE_CODE]
        primary_inst = None
        if engagement.assessment_package_id is not None:
            primary_inst = next((i for i in non_vifc if i.package_id == engagement.assessment_package_id), None)
        if primary_inst is None and non_vifc:
            primary_inst = non_vifc[0]

        f["primary_assessment_created"] = Fact(
            done=primary_inst is not None, at=primary_inst.assigned_at if primary_inst else None
        )
        f["assessment_synced"] = Fact(
            done=bool(primary_inst and _text(primary_inst.metsights_record_id)),
            values={"metsights_record_id": _text(primary_inst.metsights_record_id) if primary_inst else None},
        )
        f["metsights_profile"] = Fact(
            done=bool(_text(user.metsights_profile_id)),
            values={"metsights_profile_id": _text(user.metsights_profile_id) or None},
        )
        f["questionnaire_completed"] = await self._questionnaire_fact(db, primary_inst)
        f["blood_params_pushed"] = await self._blood_params_pushed_fact(db, primary_inst)

        ihr = await self._health_report(db, primary_inst)
        f["bioai_json"] = Fact(done=bool(ihr and ihr.reports), at=ihr.created_at if ihr and ihr.reports else None)
        # A temporary MetSights-hosted PDF URL is not "ready": the loader still has to register it.
        pdf_ready = bool(ihr and is_registered_bio_ai_pdf_url(ihr.report_url))
        f["bioai_pdf"] = Fact(done=pdf_ready, at=ihr.report_received_at if pdf_ready else None)

        # VIFC
        f["vifc_booking_created"] = Fact(done=True)
        f["vifc_assessment_created"] = Fact(done=vifc is not None, at=vifc.assigned_at if vifc else None)
        f["face_scan_link"] = Fact(done=bool(_text(participant.face_scan_link)))
        f["vifc_completed"] = Fact(
            done=bool(vifc and vifc.completed_at), at=vifc.completed_at if vifc else None
        )
        vifc_report = await self._health_report(db, vifc)
        has_result = bool(vifc_report and (vifc_report.reports or _text(vifc_report.report_url)))
        f["face_scan_result"] = Fact(
            done=has_result,
            at=(vifc_report.report_received_at or vifc_report.created_at) if has_result else None,
        )

        # Notifications
        f["notifications"] = await self._notifications_fact(db, uid, eid)
        return f

    # ------------------------------------------------------------------ helpers

    async def _payment_fact(self, db, uid: int, eid: int, participant) -> Fact:
        payer_ids = {uid}
        if participant.booked_by_user_id:
            payer_ids.add(int(participant.booked_by_user_id))
        engagement_of_booking = cast(func.json_extract_path_text(Booking.metadata_, "engagement_id"), String)
        rows = list(
            (
                await db.execute(
                    select(Payment)
                    .join(Booking, Booking.booking_id == Payment.booking_id)
                    .where(Payment.user_id.in_(payer_ids), engagement_of_booking == str(eid))
                    .order_by(Payment.payment_id.desc())
                )
            ).scalars().all()
        )
        success = next((p for p in rows if _text(p.status) == "success"), None)
        if success is not None:
            return Fact(
                done=True,
                at=success.paid_at or success.created_at,
                values={"amount": _amount_rupees(success.amount_paise), "payment_method": success.payment_method or "--"},
            )
        failed = next((p for p in rows if _text(p.status) == "failed"), None)
        if failed is not None:
            return Fact(
                failed=True,
                at=failed.created_at,
                reason=_text(failed.failure_reason) or "Payment failed",
                values={"amount": _amount_rupees(failed.amount_paise), "payment_method": failed.payment_method},
            )
        if rows:
            # Payment rows exist but none succeeded or failed (e.g. still processing).
            return Fact()
        # No payment row for this engagement: the participant's paid flag decides
        # (set when payment is settled outside Razorpay or marked paid by staff).
        if participant.paid:
            return Fact(done=True)
        return Fact()

    async def _questionnaire_fact(self, db, instance) -> Fact:
        if instance is None:
            return Fact()
        required = list(
            (
                await db.execute(
                    select(QuestionnaireCategory.category_id)
                    .join(AssessmentPackageCategory, AssessmentPackageCategory.category_id == QuestionnaireCategory.category_id)
                    .where(
                        AssessmentPackageCategory.package_id == instance.package_id,
                        cast(QuestionnaireCategory.category_of, String) == "supershyft",
                    )
                )
            ).scalars().all()
        )
        required_ids = set(int(c) for c in required)
        progress = list(
            (
                await db.execute(
                    select(AssessmentCategoryProgress).where(
                        AssessmentCategoryProgress.assessment_instance_id == instance.assessment_instance_id,
                        AssessmentCategoryProgress.category_id.in_(required_ids or {-1}),
                    )
                )
            ).scalars().all()
        )
        complete = [p for p in progress if _text(p.status) in {"complete", "completed"} and p.completed_at]
        done_ids = {int(p.category_id) for p in complete}
        all_done = bool(required_ids) and required_ids <= done_ids
        latest = max((p.completed_at for p in complete), default=None)
        return Fact(
            done=all_done,
            at=latest if all_done else None,
            values={"done": len(done_ids & required_ids), "total": len(required_ids)} if required_ids else {},
        )

    async def _blood_params_pushed_fact(self, db, instance) -> Fact:
        if instance is None:
            return Fact()
        row = (
            await db.execute(
                select(AssessmentCategoryProgress)
                .join(QuestionnaireCategory, QuestionnaireCategory.category_id == AssessmentCategoryProgress.category_id)
                .where(
                    AssessmentCategoryProgress.assessment_instance_id == instance.assessment_instance_id,
                    QuestionnaireCategory.category_key == _BLOOD_PARAMETERS_CATEGORY_KEY,
                    AssessmentCategoryProgress.is_submitted.is_(True),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return Fact(done=row is not None, at=row.completed_at if row else None)

    async def _health_report(self, db, instance):
        if instance is None:
            return None
        return (
            await db.execute(
                select(IndividualHealthReport)
                .where(IndividualHealthReport.assessment_instance_id == instance.assessment_instance_id)
                .order_by(IndividualHealthReport.report_id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def _notifications_fact(self, db, uid: int, eid: int) -> Fact:
        # notifications."user" holds {"user_ids": [..]}; older rows may hold {"user_id": n}.
        for_user = text(
            "((notifications.\"user\"::jsonb -> 'user_ids') @> jsonb_build_array(CAST(:journey_uid AS integer))"
            " OR (notifications.\"user\"::jsonb ->> 'user_id') = CAST(:journey_uid AS text))"
        ).bindparams(bindparam("journey_uid", value=uid))
        rows = (
            await db.execute(
                select(
                    Notification.notification_id,
                    Notification.channel,
                    Notification.status,
                    Notification.service_key,
                    NotificationService.display_name,
                    Notification.completed_at,
                )
                .outerjoin(NotificationService, NotificationService.service_key == Notification.service_key)
                .where(Notification.engagement_id == eid, for_user)
            )
        ).all()
        # Notification log order: newest completed first; not completed yet (no completed_at) last.
        rows = sorted(
            rows,
            key=lambda r: (
                r.completed_at is None,
                -(r.completed_at.timestamp() if r.completed_at else 0),
                -int(r.notification_id),
            ),
        )
        counts = {"whatsapp": 0, "email": 0}
        failed = 0
        items: list[dict[str, Any]] = []
        for notification_id, channel, status, service_key, service_name, completed_at in rows:
            ch = _text(channel).lower()
            st = _text(status).lower()
            if ch in counts:
                counts[ch] += 1
            if st == "failed":
                failed += 1
            items.append(
                {
                    "notification_id": int(notification_id),
                    "channel": ch or None,
                    "status": st or None,
                    # Service the notification was sent through: its display name, else its key.
                    "service": (service_name or "").strip() or (service_key or "").strip() or None,
                    "service_key": (service_key or "").strip() or None,
                    "completed_at": completed_at.isoformat() if completed_at else None,
                }
            )
        return Fact(
            done=len(rows) > 0,
            values={"total": len(rows), **counts, "failed": failed},
            items=items,
        )
