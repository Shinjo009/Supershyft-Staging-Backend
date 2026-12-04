"""Single-flight: concurrent cold Overview summary requests compute once."""

from __future__ import annotations

import asyncio

import pytest

from modules.dashboard import overview_cache, overview_summary


@pytest.fixture(autouse=True)
def _clear_summary_cache():
    overview_cache.clear_command_overview_summary_cache()
    yield
    overview_cache.clear_command_overview_summary_cache()


def _fake_compute(calls: list[int], delay: float = 0.2):
    async def fake(db, *, start, end, all_time):  # noqa: ARG001
        calls.append(1)
        await asyncio.sleep(delay)
        return {"questionnaire_done": {"total": len(calls), "b2b": 0, "b2c": 0}}

    return fake


@pytest.mark.asyncio
async def test_two_concurrent_cold_calls_compute_once(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(overview_summary, "_compute", _fake_compute(calls))

    (d1, m1), (d2, m2) = await asyncio.gather(
        overview_summary.build_command_overview_summary(
            None, period="this_week", from_date=None, to_date=None
        ),
        overview_summary.build_command_overview_summary(
            None, period="this_week", from_date=None, to_date=None
        ),
    )

    assert len(calls) == 1
    assert d1 == d2
    assert sorted([m1["cached"], m2["cached"]]) == [False, True]


@pytest.mark.asyncio
async def test_refresh_recomputes_even_when_cached(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(overview_summary, "_compute", _fake_compute(calls, delay=0))

    await overview_summary.build_command_overview_summary(
        None, period="this_week", from_date=None, to_date=None
    )
    _, meta = await overview_summary.build_command_overview_summary(
        None, period="this_week", from_date=None, to_date=None, refresh=True
    )

    assert len(calls) == 2
    assert meta["cached"] is False


@pytest.mark.asyncio
async def test_different_periods_do_not_share_a_lock(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(overview_summary, "_compute", _fake_compute(calls))

    await asyncio.gather(
        overview_summary.build_command_overview_summary(
            None, period="this_week", from_date=None, to_date=None
        ),
        overview_summary.build_command_overview_summary(
            None, period="all_time", from_date=None, to_date=None
        ),
    )

    assert len(calls) == 2


@pytest.mark.asyncio
async def test_errors_are_not_cached(monkeypatch):
    calls: list[int] = []

    async def boom(db, *, start, end, all_time):  # noqa: ARG001
        calls.append(1)
        raise RuntimeError("db down")

    monkeypatch.setattr(overview_summary, "_compute", boom)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await overview_summary.build_command_overview_summary(
                None, period="this_week", from_date=None, to_date=None
            )
    assert len(calls) == 2
