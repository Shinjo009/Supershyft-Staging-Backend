"""Combined Command Dashboard Overview summary (cached 60s)."""

from __future__ import annotations

import asyncio
import copy
from datetime import date, datetime, timezone
from typing import Any, Awaitable, Callable, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from db.session import AsyncSessionLocal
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

_T = TypeVar("_T")


async def _with_isolated_session(
    coro: Callable[[AsyncSession], Awaitable[_T]],
) -> _T:
    async with AsyncSessionLocal() as session:
        return await coro(session)


def _split(counts: dict[str, int]) -> dict[str, int]:
    return {
        "total": int(counts.get("total", 0)),
        "b2b": int(counts.get("b2b", 0)),
        "b2c": int(counts.get("b2c", 0)),
    }


async def build_command_overview_summary(
    _db: AsyncSession,
    *,
    period: str,
    from_date: date | None,
    to_date: date | None,
    refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (data, meta) for GET /command/overview-summary."""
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

    (
        notif,
        people_total,
        tests,
        quest_done,
        blood_gen,
        bioai_gen,
        consult_done,
        open_eng,
        tickets,
        upcoming,
        overdue,
        quest_pending,
        blood_pending,
        bioai_pending,
        consult_pending,
    ) = await asyncio.gather(
        _with_isolated_session(
            lambda s: notification_health_counts(
                s, dispatched_from=start, dispatched_to=end
            )
        ),
        _with_isolated_session(
            lambda s: people_registered_count(
                s, created_from=start, created_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: tests_completed_counts(
                s, collected_from=start, collected_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: questionnaire_done_counts(
                s, completed_from=start, completed_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: blood_report_generated_counts(
                s, received_from=start, received_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: bioai_report_generated_counts(
                s, received_from=start, received_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: consultation_done_counts(
                s, done_from=start, done_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: open_engagement_counts(
                s, start_from=start, start_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: tickets_counts(
                s, created_from=start, created_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: upcoming_collections_counts(
                s, collection_from=start, collection_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: overdue_collections_counts(
                s, collection_from=start, collection_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: questionnaire_pending_counts(
                s, assigned_from=start, assigned_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: blood_reports_pending_counts(
                s, collected_from=start, collected_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: bio_ai_pending_counts(
                s, stamp_from=start, stamp_to=end, all_time=all_time
            )
        ),
        _with_isolated_session(
            lambda s: consultation_pending_counts(
                s, created_from=start, created_to=end, all_time=all_time
            )
        ),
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
