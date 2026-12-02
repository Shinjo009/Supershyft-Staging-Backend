"""Parity: SQL heavy counts match frozen legacy Python on the same DB state."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from modules.dashboard.command_period import resolve_period_bounds
from modules.dashboard.command_service import (
    bio_ai_pending_counts,
    questionnaire_done_counts,
    questionnaire_pending_counts,
)
from tests.modules.dashboard.legacy_heavy_counts import (
    legacy_bio_ai_pending_counts,
    legacy_questionnaire_done_counts,
    legacy_questionnaire_pending_counts,
)


async def _assert_parity(test_db_session, *, period: str, from_date=None, to_date=None):
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"

    new_done = await questionnaire_done_counts(
        test_db_session,
        completed_from=start,
        completed_to=end,
        all_time=all_time,
    )
    old_done = await legacy_questionnaire_done_counts(
        test_db_session,
        completed_from=start,
        completed_to=end,
        all_time=all_time,
    )
    assert new_done == old_done

    new_pending = await questionnaire_pending_counts(
        test_db_session,
        assigned_from=start,
        assigned_to=end,
        all_time=all_time,
    )
    old_pending = await legacy_questionnaire_pending_counts(
        test_db_session,
        assigned_from=start,
        assigned_to=end,
        all_time=all_time,
    )
    assert new_pending == old_pending

    new_bio = await bio_ai_pending_counts(
        test_db_session,
        stamp_from=start,
        stamp_to=end,
        all_time=all_time,
    )
    old_bio = await legacy_bio_ai_pending_counts(
        test_db_session,
        stamp_from=start,
        stamp_to=end,
        all_time=all_time,
    )
    assert new_bio == old_bio


@pytest.mark.asyncio
@pytest.mark.parametrize("period", ["this_week", "this_month", "all_time"])
async def test_heavy_counts_sql_matches_legacy_presets(test_db_session, period):
    await _assert_parity(test_db_session, period=period)


@pytest.mark.asyncio
async def test_heavy_counts_sql_matches_legacy_custom_range(test_db_session):
    today = date.today()
    await _assert_parity(
        test_db_session,
        period="custom",
        from_date=today - timedelta(days=14),
        to_date=today,
    )
