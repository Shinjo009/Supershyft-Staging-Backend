"""Parity + speed of the 3 heavy Overview counts on a realistic database.

Skipped unless RUN_PERF=1 and PERF_DATABASE_URL points at a copy of staging data
(for example the local supershyft_anon database). Read only.

  RUN_PERF=1 PERF_DATABASE_URL=postgresql+asyncpg://user:pass@localhost:5432/supershyft_anon \
    pytest tests/modules/dashboard/test_heavy_counts_real_data.py -q -s

The regular parity test (test_heavy_counts_sql_parity.py) runs on the small seeded test DB;
this one proves the same on real data volumes and fails if the queries get slow again.
"""

from __future__ import annotations

import os
import time
from datetime import date, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from modules.dashboard.command_period import resolve_period_bounds
from modules.dashboard.command_service import (
    bio_ai_pending_counts,
    questionnaire_done_counts,
    questionnaire_pending_counts,
)
from modules.reports.kpi_heavy_counts_sql import (
    sql_heavy_counts,
    sql_questionnaire_done_users_by_org,
    sql_questionnaire_pending_users_by_org,
)
from tests.modules.dashboard.legacy_heavy_counts import (
    legacy_bio_ai_pending_counts,
    legacy_questionnaire_done_counts,
    legacy_questionnaire_kpi_done_users_by_org,
    legacy_questionnaire_kpi_pending_users_by_org,
    legacy_questionnaire_pending_counts,
)

PERF_URL = os.getenv("PERF_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    os.getenv("RUN_PERF") != "1" or not PERF_URL,
    reason="set RUN_PERF=1 and PERF_DATABASE_URL to run real-data parity/speed checks",
)

# Limits from the task (seconds). Ranged periods vs all_time.
SINGLE_COUNT_LIMIT = {"ranged": 0.5, "all_time": 1.0}
SHARED_HEAVY_LIMIT = {"ranged": 1.0, "all_time": 1.5}

PERIODS = [
    ("this_week", None, None),
    ("this_month", None, None),
    ("all_time", None, None),
    ("custom", date.today() - timedelta(days=45), date.today()),
]


@pytest.fixture
async def perf_session():
    engine = create_async_engine(PERF_URL, pool_size=1, max_overflow=0)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def _timed(fn):
    t = time.perf_counter()
    result = await fn()
    return result, time.perf_counter() - t


@pytest.mark.asyncio
@pytest.mark.parametrize("period,from_date,to_date", PERIODS)
async def test_heavy_counts_parity_and_speed(perf_session, period, from_date, to_date):
    start, end, preset = resolve_period_bounds(period=period, from_date=from_date, to_date=to_date)
    all_time = preset == "all_time"
    kind = "all_time" if all_time else "ranged"
    db = perf_session

    cases = [
        (
            "questionnaire_done",
            lambda: questionnaire_done_counts(db, completed_from=start, completed_to=end, all_time=all_time),
            lambda: legacy_questionnaire_done_counts(db, completed_from=start, completed_to=end, all_time=all_time),
        ),
        (
            "questionnaire_pending",
            lambda: questionnaire_pending_counts(db, assigned_from=start, assigned_to=end, all_time=all_time),
            lambda: legacy_questionnaire_pending_counts(db, assigned_from=start, assigned_to=end, all_time=all_time),
        ),
        (
            "bio_ai_pending",
            lambda: bio_ai_pending_counts(db, stamp_from=start, stamp_to=end, all_time=all_time),
            lambda: legacy_bio_ai_pending_counts(db, stamp_from=start, stamp_to=end, all_time=all_time),
        ),
    ]
    for name, new_fn, legacy_fn in cases:
        new, took = await _timed(new_fn)
        old = await legacy_fn()
        print(f"{period:10s} {name:22s} {took * 1000:7.0f} ms  {new}")
        assert new == old, f"{name} {period}: sql {new} != legacy {old}"
        assert took < SINGLE_COUNT_LIMIT[kind], f"{name} {period} took {took:.2f}s"

    shared, took = await _timed(lambda: sql_heavy_counts(db, start=start, end=end, all_time=all_time))
    print(f"{period:10s} {'shared (all 3)':22s} {took * 1000:7.0f} ms")
    assert took < SHARED_HEAVY_LIMIT[kind], f"shared heavy counts {period} took {took:.2f}s"


@pytest.mark.asyncio
@pytest.mark.parametrize("period,from_date,to_date", PERIODS)
async def test_detail_page_user_rows_match_legacy(perf_session, period, from_date, to_date):
    """Detail pages list users from the *_users_by_org paths; same users and orgs as legacy."""
    start, end, preset = resolve_period_bounds(period=period, from_date=from_date, to_date=to_date)
    all_time = preset == "all_time"
    db = perf_session

    new_done = await sql_questionnaire_done_users_by_org(
        db, completed_from=start, completed_to=end, all_time=all_time
    )
    old_done = await legacy_questionnaire_kpi_done_users_by_org(
        db, completed_from=start, completed_to=end, all_time=all_time
    )
    assert set(new_done) == set(old_done)
    assert {u: o is None for u, o in new_done.items()} == {u: o is None for u, o in old_done.items()}

    new_pending = await sql_questionnaire_pending_users_by_org(
        db, assigned_from=start, assigned_to=end, all_time=all_time
    )
    old_pending = await legacy_questionnaire_kpi_pending_users_by_org(
        db, assigned_from=start, assigned_to=end, all_time=all_time
    )
    assert new_pending == old_pending
