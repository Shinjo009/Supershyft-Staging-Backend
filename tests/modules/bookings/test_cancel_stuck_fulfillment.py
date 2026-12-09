"""Cancel clears stuck fulfillment and still cancels when vendor booking exists."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.exceptions import AppError
from modules.bookings.booking_fulfillment import BOOKING_FULFILLMENT_PENDING
from modules.bookings.service import cancel_healthians_participant_booking


@pytest.mark.asyncio
async def test_cancel_abandons_stuck_fulfillment_without_vendor_booking():
    participant = SimpleNamespace(
        engagement_participant_id=11,
        user_id=7,
        booked_by_user_id=7,
        booking_fulfillment_status=BOOKING_FULFILLMENT_PENDING,
        booking_fulfillment_error="Healthians 401",
    )
    engagement = SimpleNamespace(engagement_id=99)
    repository = MagicMock()
    repository.clear_participant_healthians_booking = AsyncMock()
    db = MagicMock()

    with patch(
        "modules.bookings.service.current_booking_id",
        new_callable=AsyncMock,
        return_value=None,
    ), patch(
        "modules.bookings.service.log_healthians_call",
        new_callable=AsyncMock,
    ) as log_mock:
        result = await cancel_healthians_participant_booking(
            db,
            participant=participant,
            engagement=engagement,
            remarks="test",
            repository=repository,
        )

    assert result["status"] is True
    assert result["booking_id"] is None
    assert participant.booking_fulfillment_status is None
    repository.clear_participant_healthians_booking.assert_awaited_once()
    log_mock.assert_awaited_once()
    assert log_mock.await_args.kwargs["status"] == "success"


@pytest.mark.asyncio
async def test_cancel_calls_healthians_when_pending_but_vendor_booking_exists():
    """edwHarsh-style stuck pending + booking_id must hit cancelBooking and sync-log it."""
    participant = SimpleNamespace(
        engagement_participant_id=12436,
        user_id=14730,
        booked_by_user_id=14730,
        booking_fulfillment_status=BOOKING_FULFILLMENT_PENDING,
        booking_fulfillment_error=None,
    )
    engagement = SimpleNamespace(engagement_id=1362)
    repository = MagicMock()
    repository.clear_participant_healthians_booking = AsyncMock()
    db = MagicMock()

    with patch(
        "modules.bookings.service.current_booking_id",
        new_callable=AsyncMock,
        return_value="21628894648",
    ), patch(
        "modules.bookings.service._get_healthians_package_for_engagement",
        new_callable=AsyncMock,
    ), patch(
        "modules.bookings.service._get_healthians_token",
        new_callable=AsyncMock,
        return_value="tok",
    ), patch(
        "modules.bookings.service.release_request_transaction",
        new_callable=AsyncMock,
    ), patch(
        "modules.bookings.service.healthians_client.cancel_booking",
        new_callable=AsyncMock,
        return_value={"status": True, "message": "Order Cancelled Successfully!"},
    ) as cancel_mock, patch(
        "modules.bookings.service.log_healthians_call",
        new_callable=AsyncMock,
    ) as log_mock:
        result = await cancel_healthians_participant_booking(
            db,
            participant=participant,
            engagement=engagement,
            remarks="testing",
            repository=repository,
        )

    assert result["status"] is True
    assert result["booking_id"] == "21628894648"
    cancel_mock.assert_awaited_once()
    assert cancel_mock.await_args.kwargs["booking_id"] == "21628894648"
    log_mock.assert_awaited()
    assert log_mock.await_args.kwargs["status"] == "success"
    assert "cancelBooking" in log_mock.await_args.kwargs["api_url"]
    repository.clear_participant_healthians_booking.assert_awaited_once()
    assert participant.booking_fulfillment_status is None


@pytest.mark.asyncio
async def test_cancel_logs_when_no_booking_exists():
    participant = SimpleNamespace(
        engagement_participant_id=11,
        user_id=7,
        booked_by_user_id=7,
        booking_fulfillment_status=None,
        booking_fulfillment_error=None,
    )
    engagement = SimpleNamespace(engagement_id=99)
    repository = MagicMock()
    db = MagicMock()

    with patch(
        "modules.bookings.service.current_booking_id",
        new_callable=AsyncMock,
        return_value=None,
    ), patch(
        "modules.bookings.service.log_healthians_call",
        new_callable=AsyncMock,
    ) as log_mock:
        with pytest.raises(AppError) as exc_info:
            await cancel_healthians_participant_booking(
                db,
                participant=participant,
                engagement=engagement,
                remarks="testing",
                repository=repository,
            )

    assert exc_info.value.error_code == "NO_BOOKING"
    log_mock.assert_awaited_once()
    assert log_mock.await_args.kwargs["status"] == "failed"
