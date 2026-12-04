"""Combined Command Dashboard Overview summary (cached 60s, single-flight)."""

from __future__ import annotations

import asyncio
import copy
import time
import weakref
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from modules.dashboard.command_period import resolve_period_bounds
from modules.dashboard.command_service import (
    bioai_report_generated_counts,
    blood_report_generated_counts,
    blood_reports_pending_counts,
    consultation_done_counts,
    consultation_pending_counts,
    notification_health_counts,
    open_engagement_counts,
    overdue_collections_counts,
    people_registered_count,
    tests_completed_counts,
    tickets_counts,
    upcoming_collections_counts,
)
from modules.dashboard.overview_cache import (
    command_overview_summary_cache_key,
    get_cached_command_overview_summary,
    set_cached_command_overview_summary,
)
from modules.reports.kpi_heavy_counts_sql import (
    METRIC_BIOAI,
    METRIC_DONE,
    METRIC_PENDING,
    sql_heavy_counts,
)

# One lock per cache key: concurrent cold requests for the same period compute once and the
# others reuse that result (single-flight). Entries disappear when no request holds them.
_KEY_LOCKS: "weakref.WeakValueDictionary[str, asyncio.Lock]" = weakref.WeakValueDictionary()


def _lock_for(key: str) -> asyncio.Lock:
    lock = _KEY_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _KEY_LOCKS[key] = lock
    return lock


def _split(counts: dict[str, int]) -> dict[str, int]:
    return {
        "total": int(counts.get("total", 0)),
        "b2b": int(counts.get("b2b", 0)),
        "b2c": int(counts.get("b2c", 0)),
    }


def _from_cache(cache_key: str, preset: str, *, fresh_after: float | None) -> tuple[dict, dict] | None:
    cached = get_cached_command_overview_summary(cache_key)
    if cached is None:
        return None
    # A refresh may only reuse a result generated strictly after the refresh was requested.
    if fresh_after is not None and cached.get("_generated_mono", 0.0) <= fresh_after:
        return None
    payload = copy.deepcopy(cached)
    generated_at = payload.pop("_generated_at")
    payload.pop("_generated_mono", None)
    return payload, {"period": preset, "cached": True, "generated_at": generated_at}


async def _compute(
    db: AsyncSession, *, start: datetime | None, end: datetime | None, all_time: bool
) -> dict[str, Any]:
    # Sequential on the request session: an AsyncSession cannot run concurrent queries, and
    # extra sessions would compete for the small connection pool.
    notif = await notification_health_counts(db, dispatched_from=start, dispatched_to=end)
    people_total = await people_registered_count(
        db, created_from=start, created_to=end, all_time=all_time
    )
    tests = await tests_completed_counts(
        db, collected_from=start, collected_to=end, all_time=all_time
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
    tickets = await tickets_counts(db, created_from=start, created_to=end, all_time=all_time)
    upcoming = await upcoming_collections_counts(
        db, collection_from=start, collection_to=end, all_time=all_time
    )
    overdue = await overdue_collections_counts(
        db, collection_from=start, collection_to=end, all_time=all_time
    )
    blood_pending = await blood_reports_pending_counts(
        db, collected_from=start, collected_to=end, all_time=all_time
    )
    consult_pending = await consultation_pending_counts(
        db, created_from=start, created_to=end, all_time=all_time
    )
    # The 3 heavy KPI counts share one completeness check: one statement for all three.
    heavy = await sql_heavy_counts(db, start=start, end=end, all_time=all_time)
    quest_done = heavy[METRIC_DONE]
    quest_pending = heavy[METRIC_PENDING]
    bioai_pending = heavy[METRIC_BIOAI]

    return {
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


async def build_command_overview_summary(
    db: AsyncSession,
    *,
    period: str,
    from_date: date | None,
    to_date: date | None,
    refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (data, meta) for GET /command/overview-summary."""
    # perf_counter, not monotonic: monotonic ticks every ~15ms on Windows, too coarse for ordering.
    requested_at = time.perf_counter()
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
        hit = _from_cache(cache_key, preset, fresh_after=None)
        if hit is not None:
            return hit

    lock = _lock_for(cache_key)
    async with lock:
        # Another request may have computed this key while we waited. A refresh only reuses a
        # result that was generated after the refresh was requested.
        hit = _from_cache(cache_key, preset, fresh_after=requested_at if refresh else None)
        if hit is not None:
            return hit

        data = await _compute(db, start=start, end=end, all_time=all_time)
        generated_at = datetime.now(timezone.utc).isoformat()
        set_cached_command_overview_summary(
            cache_key,
            {**data, "_generated_at": generated_at, "_generated_mono": time.perf_counter()},
        )

    return data, {"period": preset, "cached": False, "generated_at": generated_at}
