"""Cancel clears stuck fulfillment when no vendor booking exists."""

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
async def test_cancel_still_blocks_when_vendor_booking_in_progress():
    participant = SimpleNamespace(
        engagement_participant_id=11,
        user_id=7,
        booked_by_user_id=7,
        booking_fulfillment_status="in_progress",
        booking_fulfillment_error=None,
    )
    engagement = SimpleNamespace(engagement_id=99)
    repository = MagicMock()
    db = MagicMock()

    with patch(
        "modules.bookings.service.current_booking_id",
        new_callable=AsyncMock,
        return_value="HB-1",
    ):
        with pytest.raises(AppError) as exc_info:
            await cancel_healthians_participant_booking(
                db,
                participant=participant,
                engagement=engagement,
                remarks="test",
                repository=repository,
            )

    assert exc_info.value.error_code == "BOOKING_FULFILLMENT_IN_PROGRESS"
