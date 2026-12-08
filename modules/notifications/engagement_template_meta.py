"""Load engagement fields into notification template context."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from modules.experts.consultations import format_consultation_types_list
from modules.experts.repository import ExpertTypesRepository


async def load_engagement_template_meta(
    db: AsyncSession,
    engagement_id: int,
) -> dict[str, str] | None:
    from modules.engagements.models import Engagement, EngagementType

    engagement_row = await db.get(Engagement, engagement_id)
    if engagement_row is None:
        return None

    type_code = ""
    if engagement_row.engagement_type is not None:
        engagement_type_row = await db.get(EngagementType, int(engagement_row.engagement_type))
        if engagement_type_row is not None:
            type_code = str(engagement_type_row.code or "").strip()

    types = await ExpertTypesRepository().list_all(db)
    type_keys_order = [t.type_key for t in types]
    consultations = engagement_row.consultations if isinstance(engagement_row.consultations, dict) else {}

    meta: dict[str, str] = {
        "engagement_id": str(engagement_row.engagement_id),
        "engagement_code": str(engagement_row.engagement_code or "").strip(),
        "engagement_name": str(engagement_row.engagement_name or "").strip(),
        "consultation_types": format_consultation_types_list(
            consultations,
            type_keys_order=type_keys_order,
        ),
    }
    if type_code:
        meta["engagement_type"] = type_code
    return meta


def merge_engagement_member_block(
    engagement_meta: dict[str, str],
    contact_engagement: object | None,
) -> dict[str, str]:
    merged = dict(engagement_meta)
    if isinstance(contact_engagement, dict):
        for key, value in contact_engagement.items():
            if value not in (None, ""):
                merged[str(key)] = str(value).strip()
    return merged