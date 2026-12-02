"""Tests for emit_auto_booking_failed."""

from unittest.mock import AsyncMock, patch

import pytest

from modules.notifications import emergency as emergency_mod
from modules.notifications.emergency import emit_auto_booking_failed


@pytest.fixture(autouse=True)
def _clear_dedupe():
    emergency_mod._AUTO_BOOKING_DEDUP.clear()
    emergency_mod._EMERGENCY_DEDUP.clear()
    yield
    emergency_mod._AUTO_BOOKING_DEDUP.clear()


@pytest.mark.asyncio
async def test_emit_auto_booking_failed_context_shape():
    emit_mock = AsyncMock()
    with patch.object(emergency_mod, "_safe_emit", emit_mock):
        await emit_auto_booking_failed(
            None,
            engagement_id=99,
            user_id=7,
            provider="healthians",
            package_name="Basic panel",
            exc_or_message="Provider timeout",
            attempt_number=2,
            payment_id="pay_1",
            order_id="ord_1",
        )
    kwargs = emit_mock.await_args.kwargs
    assert kwargs["event_code"] == "system.auto_booking_failed"
    ctx = kwargs["context"]
    assert ctx["engagement_id"] == 99
    assert ctx["user_id"] == 7
    assert ctx["booking"]["provider"] == "healthians"
    assert ctx["booking"]["package_name"] == "Basic panel"
    assert ctx["booking"]["booking_status"] == "failed"
    assert ctx["emergency"]["title"]
    assert ctx["error"]["error_message"]


@pytest.mark.asyncio
async def test_emit_auto_booking_failed_dedupe_by_engagement_user_provider():
    emit_mock = AsyncMock()
    with patch.object(emergency_mod, "_safe_emit", emit_mock):
        await emit_auto_booking_failed(None, engagement_id=1, user_id=2, provider="orange", exc_or_message="a")
        await emit_auto_booking_failed(None, engagement_id=1, user_id=2, provider="orange", exc_or_message="b")
    assert emit_mock.await_count == 1