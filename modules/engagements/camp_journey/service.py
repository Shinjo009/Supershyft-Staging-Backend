"""Camp Journey for one engagement: checks it applies, gathers metrics, runs the engine."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.employee.access_control import ensure_admin
from modules.engagements.camp_journey.config import load_camp_journey_config
from modules.engagements.camp_journey.engine import build_camp_journey
from modules.engagements.camp_journey.metrics import IST, collect_camp_metrics
from modules.engagements.models import Engagement, EngagementSlotInfo, EngagementType
from modules.organizations.models import Organization


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value)).strip()


def _today_ist() -> date:
    return datetime.now(IST).date()


class CampJourneyService:
    def __init__(self, config: dict[str, Any] | None = None, *, today: date | None = None) -> None:
        self._config = config or load_camp_journey_config()
        self._today = today

    async def get_camp_journey(self, db: AsyncSession, *, employee, engagement_id: int) -> dict[str, Any]:
        ensure_admin(employee)
        row = (
            await db.execute(
                select(Engagement, EngagementType, Organization)
                .outerjoin(EngagementType, EngagementType.id == Engagement.engagement_type)
                .outerjoin(Organization, Organization.organization_id == Engagement.organization_id)
                .where(Engagement.engagement_id == engagement_id)
            )
        ).first()
        if row is None:
            raise AppError(status_code=404, error_code="ENGAGEMENT_NOT_FOUND", message="Engagement does not exist")
        engagement, etype, org = row
        type_code = _text(etype.code) if etype else ""
        type_name = (etype.display_name if etype else None) or None

        header = {
            "engagement_id": int(engagement.engagement_id),
            "name": engagement.engagement_name,
            "code": engagement.engagement_code,
            "status": _text(engagement.status) or None,
            "organization": org.name if org else None,
            "city": engagement.city,
            "start_date": engagement.start_date.isoformat() if engagement.start_date else None,
            "end_date": engagement.end_date.isoformat() if engagement.end_date else None,
            "camp_no": engagement.camp_no,
            "engagement_type": type_code or None,
            "engagement_type_name": type_name,
            "payment_type": _text(engagement.payment_type) or None,
            "consultation_mode": _text(engagement.consultation_mode) or None,
            "participants": 0,
            "offers_consultation": False,
            "offers_bio_ai": False,
        }

        reason = self._not_applicable_reason(engagement, type_code)
        if reason:
            return {"engagement_id": int(engagement.engagement_id), "applies": False, "reason": reason,
                    "header": header, "journey": None}

        flags = self._config["engagement_types"][type_code]
        conditions = {
            "consultation": bool(flags["consultation"]),
            "bio_ai": bool(flags["bio_ai"]),
            "fitprint": bool(engagement.enroll_for_fitprint_full),
        }
        slot_detail = None
        if engagement.slot_detail_id is not None:
            slot_row = (
                await db.execute(
                    select(EngagementSlotInfo).where(EngagementSlotInfo.slot_detail_id == engagement.slot_detail_id)
                )
            ).scalar_one_or_none()
            slot_detail = slot_row.slot_detail if slot_row is not None else None

        metrics = await collect_camp_metrics(db, engagement=engagement, type_name=type_name, slot_detail=slot_detail)
        journey = build_camp_journey(
            self._config, metrics, conditions=conditions, today=self._today or _today_ist()
        )
        header["participants"] = int(metrics.values.get("participants.total") or 0)
        header["offers_consultation"] = conditions["consultation"]
        header["offers_bio_ai"] = conditions["bio_ai"]
        return {"engagement_id": int(engagement.engagement_id), "applies": True, "reason": None,
                "header": header, "journey": journey}

    def _not_applicable_reason(self, engagement: Engagement, type_code: str) -> str | None:
        applies = self._config["applies_to"]
        if applies.get("organization_required") and engagement.organization_id is None:
            return "Camp Journey is for B2B camps; this engagement has no organization."
        if _text(engagement.blood_collection_type) != applies["blood_collection_type"]:
            return "Camp Journey is for camp collection engagements; this one uses another collection type."
        if not type_code:
            return "This engagement has no engagement type set, so its camp journey can't be shown."
        if type_code not in self._config["engagement_types"]:
            return f"Camp Journey is not set up for the engagement type {type_code!r}."
        return None
