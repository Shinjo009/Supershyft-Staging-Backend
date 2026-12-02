"""Tests for modules.notifications.emergency helpers."""

from unittest.mock import AsyncMock, patch

import pytest

from modules.notifications import emergency as emergency_mod
from modules.notifications.emergency import (
    format_traceback_summary,
    raise_emergency,
    sanitize_error_message,
)


@pytest.fixture(autouse=True)
def _clear_emergency_dedupe():
    emergency_mod._EMERGENCY_DEDUP.clear()
    emergency_mod._AUTO_BOOKING_DEDUP.clear()
    yield
    emergency_mod._EMERGENCY_DEDUP.clear()
    emergency_mod._AUTO_BOOKING_DEDUP.clear()


def test_sanitize_error_message_redacts_token():
    raw = "Authorization: Bearer secret-token-xyz"
    cleaned = sanitize_error_message(raw)
    assert "secret-token" not in cleaned
    assert "Bearer" in cleaned


def test_format_traceback_summary_limits_length():
    try:
        raise ValueError("boom")
    except ValueError as exc:
        summary = format_traceback_summary(exc, max_len=20)
        assert len(summary) <= 20


@pytest.mark.asyncio
async def test_raise_emergency_builds_ist_and_nested_context():
    emit_mock = AsyncMock()
    with patch.object(emergency_mod, "_safe_emit", emit_mock):
        await raise_emergency(
            title="Test alert",
            source="tests.unit",
            summary="something broke",
            severity="critical",
            api_path="/api/foo",
        )
    emit_mock.assert_awaited_once()
    kwargs = emit_mock.await_args.kwargs
    assert kwargs["event_code"] == "system.emergency"
    ctx = kwargs["context"]
    assert ctx["emergency"]["title"] == "Test alert"
    assert ctx["emergency"]["severity"] == "critical"
    assert ctx["emergency"]["occurred_at"]
    assert "+05:30" in ctx["emergency"]["occurred_at"] or "T" in ctx["emergency"]["occurred_at"]
    assert ctx["error"]["api_path"] == "/api/foo"


@pytest.mark.asyncio
async def test_raise_emergency_dedupes_within_ttl():
    emit_mock = AsyncMock()
    with patch.object(emergency_mod, "_safe_emit", emit_mock):
        await raise_emergency(title="A", source="dup", summary="same", severity="high")
        await raise_emergency(title="A", source="dup", summary="same", severity="high")
    assert emit_mock.await_count == 1


@pytest.mark.asyncio
async def test_safe_emit_swallows_engine_failure():
    with patch(
        "modules.notifications.emergency.get_notification_engine",
    ) as get_engine:
        engine = get_engine.return_value
        engine.emit = AsyncMock(side_effect=RuntimeError("emit down"))
        await emergency_mod._safe_emit(
            event_code="system.emergency",
            context={"emergency": {"title": "t"}},
            engagement_id=None,
            db=AsyncMock(),
        )