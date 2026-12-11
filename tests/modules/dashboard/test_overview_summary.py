"""Tests for GET /admin/dashboard/command/overview-summary."""

from __future__ import annotations

import time

import pytest

from modules.dashboard.overview_cache import clear_command_overview_summary_cache
from tests.helpers.auth import employee_auth_header, seed_employee


@pytest.fixture(autouse=True)
def _clear_summary_cache():
    clear_command_overview_summary_cache()
    yield
    clear_command_overview_summary_cache()


@pytest.mark.asyncio
async def test_overview_summary_requires_auth(async_client):
    response = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "this_week"},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_overview_summary_shape_and_matches_individual_endpoints(
    async_client, test_db_session
):
    await seed_employee(test_db_session, employee_id=9910, role="admin")
    headers = employee_auth_header(9910)
    params = {"period": "all_time", "include_rows": "false", "page": 1, "limit": 1}

    summary = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "all_time"},
        headers=headers,
    )
    assert summary.status_code == 200
    body = summary.json()
    data = body["data"]
    meta = body["meta"]
    assert meta["period"] == "all_time"
    assert meta["cached"] is False
    assert "generated_at" in meta

    expected_keys = {
        "notification_health",
        "people_registered",
        "tests_completed",
        "questionnaire_done",
        "blood_report_generated",
        "bioai_report_generated",
        "consultation_done",
        "open_engagements",
        "tickets",
        "action_center",
    }
    assert expected_keys <= set(data.keys())

    notif = await async_client.get(
        "/admin/dashboard/command/notification-health",
        params={"period": "all_time"},
        headers=headers,
    )
    assert notif.json()["data"] == data["notification_health"]

    people = await async_client.get(
        "/admin/dashboard/command/people-registered",
        params=params,
        headers=headers,
    )
    assert people.json()["meta"]["total"] == data["people_registered"]["total"]

    for path, key in (
        ("tests-completed", "tests_completed"),
        ("questionnaire-done", "questionnaire_done"),
        ("blood-report-generated", "blood_report_generated"),
        ("bioai-report-generated", "bioai_report_generated"),
        ("consultation-done", "consultation_done"),
        ("open-engagements", "open_engagements"),
    ):
        res = await async_client.get(
            f"/admin/dashboard/command/{path}",
            params=params,
            headers=headers,
        )
        m = res.json()["meta"]
        assert m["total"] == data[key]["total"]
        assert m["b2b"] == data[key]["b2b"]
        assert m["b2c"] == data[key]["b2c"]

    tickets = await async_client.get(
        "/admin/dashboard/command/tickets",
        params=params,
        headers=headers,
    )
    tm = tickets.json()["meta"]
    assert tm["open"] == data["tickets"]["open"]
    assert tm["solved"] == data["tickets"]["solved"]
    assert tm["total"] == data["tickets"]["total"]

    for path, key in (
        ("upcoming-collections", "upcoming_collections"),
        ("overdue-collections", "overdue_collections"),
        ("questionnaire-pending", "questionnaire_pending"),
        ("blood-reports-pending", "blood_reports_pending"),
        ("bioai-pending", "bio_ai_pending"),
        ("consultation-pending", "consultation_pending"),
    ):
        res = await async_client.get(
            f"/admin/dashboard/command/{path}",
            params=params,
            headers=headers,
        )
        assert res.json()["meta"]["total"] == data["action_center"][key]


@pytest.mark.asyncio
async def test_overview_summary_cache_hit_and_refresh(async_client, test_db_session):
    await seed_employee(test_db_session, employee_id=9911, role="admin")
    headers = employee_auth_header(9911)

    first = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "this_week"},
        headers=headers,
    )
    assert first.status_code == 200
    assert first.json()["meta"]["cached"] is False
    generated = first.json()["meta"]["generated_at"]

    second = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "this_week"},
        headers=headers,
    )
    assert second.status_code == 200
    assert second.json()["meta"]["cached"] is True
    assert second.json()["meta"]["generated_at"] == generated
    assert second.json()["data"] == first.json()["data"]

    refreshed = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "this_week", "refresh": "true"},
        headers=headers,
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["meta"]["cached"] is False


@pytest.mark.asyncio
async def test_overview_summary_cache_miss_after_ttl(async_client, test_db_session, monkeypatch):
    await seed_employee(test_db_session, employee_id=9912, role="admin")
    headers = employee_auth_header(9912)

    import modules.dashboard.overview_cache as cache_mod

    monkeypatch.setattr(cache_mod, "_COMMAND_OVERVIEW_SUMMARY_TTL_SECONDS", 0.05)

    first = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "this_month"},
        headers=headers,
    )
    assert first.json()["meta"]["cached"] is False

    time.sleep(0.08)

    second = await async_client.get(
        "/admin/dashboard/command/overview-summary",
        params={"period": "this_month"},
        headers=headers,
    )
    assert second.json()["meta"]["cached"] is False


@pytest.mark.asyncio
async def test_overview_summary_does_not_open_extra_sessions(
    test_db_session, monkeypatch
):
    """Pool-safe: summary must use the passed session only (no AsyncSessionLocal)."""
    import modules.dashboard.overview_summary as summary_mod
    from modules.dashboard.overview_summary import build_command_overview_summary

    def _forbid_extra_session(*_args, **_kwargs):
        raise AssertionError(
            "overview-summary must not open AsyncSessionLocal sessions"
        )

    assert not hasattr(summary_mod, "AsyncSessionLocal")
    monkeypatch.setattr(
        "db.session.AsyncSessionLocal",
        _forbid_extra_session,
    )

    data, meta = await build_command_overview_summary(
        test_db_session,
        period="this_week",
        from_date=None,
        to_date=None,
    )
    assert "notification_health" in data
    assert "action_center" in data
    assert meta["cached"] is False
    assert "generated_at" in meta
