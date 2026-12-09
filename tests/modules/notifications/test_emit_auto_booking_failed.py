"""Tests for emit_auto_booking_failed."""

from datetime import date, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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


@pytest.mark.asyncio
async def test_emit_auto_booking_failed_loads_schedule_from_blood_booking():
    """Participant no longer has engagement_date/slot_start_time/booking_id columns."""
    emit_mock = AsyncMock()
    participant = SimpleNamespace(
        engagement_participant_id=11,
        engagement_id=99,
        user_id=7,
    )
    blood_row = SimpleNamespace(
        collection_date=date(2026, 3, 1),
        collection_time=time(9, 30),
        collection_cabin=None,
        collection_time_slot_id="stm-1",
        barcode=None,
        booking_id="HB-123",
    )

    def _result(value):
        result = MagicMock()
        result.scalar_one_or_none.return_value = value
        return result

    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            _result(
                SimpleNamespace(
                    engagement_id=99,
                    engagement_code="C1",
                    engagement_name="Camp",
                    engagement_type=1,
                )
            ),
            _result(participant),
            _result(
                SimpleNamespace(
                    user_id=7,
                    first_name="Pat",
                    last_name="One",
                    phone="9999999999",
                    email="p@example.com",
                )
            ),
        ]
    )

    with patch.object(emergency_mod, "_safe_emit", emit_mock), patch(
        "modules.engagements.blood_bookings_access.get_current_row",
        new_callable=AsyncMock,
        return_value=blood_row,
    ):
        await emit_auto_booking_failed(
            db,
            engagement_id=99,
            user_id=7,
            provider="healthians",
            exc_or_message="Provider timeout",
        )

    ctx = emit_mock.await_args.kwargs["context"]
    assert ctx["booking"]["collection_date"] == "2026-03-01"
    assert ctx["booking"]["collection_time"] == "09:30:00"
    assert ctx["booking"]["booking_id"] == "HB-123"
    assert ctx["emergency"]["reference"] == "HB-123"