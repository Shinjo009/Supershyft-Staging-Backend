"""Combined Command Dashboard Overview summary (cached 60s)."""

from __future__ import annotations

import copy
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from modules.dashboard.command_period import resolve_period_bounds
from modules.dashboard.command_service import (
    bio_ai_pending_counts,
    bioai_report_generated_counts,
    blood_report_generated_counts,
    blood_reports_pending_counts,
    consultation_done_counts,
    consultation_pending_counts,
    notification_health_counts,
    open_engagement_counts,
    overdue_collections_counts,
    people_registered_count,
    questionnaire_done_counts,
    questionnaire_pending_counts,
    tests_completed_counts,
    tickets_counts,
    upcoming_collections_counts,
)
from modules.dashboard.overview_cache import (
    command_overview_summary_cache_key,
    get_cached_command_overview_summary,
    set_cached_command_overview_summary,
)


def _split(counts: dict[str, int]) -> dict[str, int]:
    return {
        "total": int(counts.get("total", 0)),
        "b2b": int(counts.get("b2b", 0)),
        "b2c": int(counts.get("b2c", 0)),
    }


async def build_command_overview_summary(
    db: AsyncSession,
    *,
    period: str,
    from_date: date | None,
    to_date: date | None,
    refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (data, meta) for GET /command/overview-summary.

    Counts run sequentially on the request session so we never open more
    connections than the process pool can provide (gather + isolated sessions
    previously exhausted DATABASE_POOL_SIZE + MAX_OVERFLOW).
    """
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    from_key = from_date.isoformat() if from_date is not None else None
    to_key = to_date.isoformat() if to_date is not None else None
    cache_key = command_overview_summary_cache_key(
        period=preset, from_date=from_key, to_date=to_key
    )

    if not refresh:
        cached = get_cached_command_overview_summary(cache_key)
        if cached is not None:
            payload = copy.deepcopy(cached)
            meta = {
                "period": preset,
                "cached": True,
                "generated_at": payload.pop("_generated_at"),
            }
            return payload, meta

    notif = await notification_health_counts(
        db, dispatched_from=start, dispatched_to=end
    )
    people_total = await people_registered_count(
        db, created_from=start, created_to=end, all_time=all_time
    )
    tests = await tests_completed_counts(
        db, collected_from=start, collected_to=end, all_time=all_time
    )
    quest_done = await questionnaire_done_counts(
        db, completed_from=start, completed_to=end, all_time=all_time
    )
    blood_gen = await blood_report_generated_counts(
        db, received_from=start, received_to=end, all_time=all_time
    )
    bioai_gen = await bioai_report_generated_counts(
        db, received_from=start, received_to=end, all_time=all_time
    )
    consult_done = await consultation_done_counts(
        db, done_from=start, done_to=end, all_time=all_time
    )
    open_eng = await open_engagement_counts(
        db, start_from=start, start_to=end, all_time=all_time
    )
    tickets = await tickets_counts(
        db, created_from=start, created_to=end, all_time=all_time
    )
    upcoming = await upcoming_collections_counts(
        db, collection_from=start, collection_to=end, all_time=all_time
    )
    overdue = await overdue_collections_counts(
        db, collection_from=start, collection_to=end, all_time=all_time
    )
    quest_pending = await questionnaire_pending_counts(
        db, assigned_from=start, assigned_to=end, all_time=all_time
    )
    blood_pending = await blood_reports_pending_counts(
        db, collected_from=start, collected_to=end, all_time=all_time
    )
    bioai_pending = await bio_ai_pending_counts(
        db, stamp_from=start, stamp_to=end, all_time=all_time
    )
    consult_pending = await consultation_pending_counts(
        db, created_from=start, created_to=end, all_time=all_time
    )

    generated_at = datetime.now(timezone.utc).isoformat()
    data = {
        "notification_health": notif,
        "people_registered": {"total": int(people_total)},
        "tests_completed": _split(tests),
        "questionnaire_done": _split(quest_done),
        "blood_report_generated": _split(blood_gen),
        "bioai_report_generated": _split(bioai_gen),
        "consultation_done": _split(consult_done),
        "open_engagements": _split(open_eng),
        "tickets": {
            "open": int(tickets.get("open", 0)),
            "solved": int(tickets.get("solved", 0)),
            "total": int(tickets.get("total", 0)),
        },
        "action_center": {
            "upcoming_collections": int(upcoming.get("total", 0)),
            "overdue_collections": int(overdue.get("total", 0)),
            "questionnaire_pending": int(quest_pending.get("total", 0)),
            "blood_reports_pending": int(blood_pending.get("total", 0)),
            "bio_ai_pending": int(bioai_pending.get("total", 0)),
            "consultation_pending": int(consult_pending.get("total", 0)),
        },
    }

    set_cached_command_overview_summary(
        cache_key, {**data, "_generated_at": generated_at}
    )
    meta = {
        "period": preset,
        "cached": False,
        "generated_at": generated_at,
    }
    return data, meta
