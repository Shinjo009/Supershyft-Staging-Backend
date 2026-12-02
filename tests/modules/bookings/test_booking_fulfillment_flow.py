"""B2C booking fulfillment status and fast verify behaviour."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import text

from core.config import settings
from modules.bookings.booking_fulfillment import (
    BOOKING_FULFILLMENT_PENDING,
    BOOKING_FULFILLMENT_SUCCEEDED,
)
from tests.modules.bookings.test_bookings_routes import (
    _auth_header,
    _mock_razorpay_order,
    _razorpay_signature,
    _seed_draft_engagement,
    _seed_healthians_diagnostic_package,
)
from modules.users.models import User


@pytest.mark.asyncio
async def test_verify_returns_processing_when_delivery_deferred(
    async_client, test_db_session, monkeypatch
):
    monkeypatch.setattr(settings, "NOTIFICATION_DEFER_HTTP_DELIVERY", True)
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "test_razorpay_secret")
    await _seed_healthians_diagnostic_package(test_db_session)
    user = User(
        user_id=950001,
        age=30,
        phone="9500010000",
        status="active",
        first_name="Defer",
        last_name="User",
        gender="male",
        city="Mumbai",
        parent_id=None,
    )
    test_db_session.add(user)
    await test_db_session.commit()
    await _seed_draft_engagement(
        test_db_session,
        engagement_id=950101,
        user_id=950001,
        booked_by_user_id=950001,
        locked=True,
    )

    with patch(
        "modules.payments.services._create_razorpay_order_sync",
        side_effect=_mock_razorpay_order,
    ):
        pay_resp = await async_client.post(
            "/book/pay",
            headers=_auth_header(950001),
            json={"members": [{"user_id": 950001, "engagement_id": 950101}]},
        )
    order_id = pay_resp.json()["data"]["razorpay_order_id"]
    payment_id = "pay_defer_950001"
    signature = _razorpay_signature(order_id=order_id, payment_id=payment_id)

    with patch(
        "modules.bookings.booking_fulfillment_job.schedule_post_payment_booking_fulfillment",
        new_callable=AsyncMock,
    ) as mock_schedule:
        response = await async_client.post(
            "/book/bio-ai",
            headers=_auth_header(950001),
            json={
                "razorpay_order_id": order_id,
                "razorpay_payment_id": payment_id,
                "razorpay_signature": signature,
            },
        )

    assert response.status_code == 200
    member = response.json()["data"]["members"][0]
    assert member["paid"] is True
    assert member["booking_status"] == "processing"
    mock_schedule.assert_awaited_once()

    ep_row = (
        await test_db_session.execute(
            text(
                "SELECT paid, booking_fulfillment_status FROM engagement_participants "
                "WHERE engagement_id = 950101"
            )
        )
    ).one()
    assert bool(ep_row.paid) is True
    assert ep_row.booking_fulfillment_status == BOOKING_FULFILLMENT_PENDING


@pytest.mark.asyncio
async def test_check_service_availability_sets_engagement_type_when_requested(
    async_client, test_db_session, monkeypatch
):
    monkeypatch.setattr(settings, "NOTIFICATION_DEFER_HTTP_DELIVERY", False)
    await _seed_healthians_diagnostic_package(test_db_session)
    await test_db_session.execute(
        text(
            "INSERT INTO engagement_types (id, code, display_name, is_active) "
            "VALUES (9501, 'bio_ai', 'Bio AI', true) ON CONFLICT (code) DO NOTHING"
        )
    )
    user = User(
        user_id=950002,
        age=30,
        phone="9500020000",
        status="active",
        first_name="Type",
        last_name="Draft",
        gender="male",
        city="Mumbai",
        parent_id=None,
    )
    test_db_session.add(user)
    await test_db_session.commit()

    with patch(
        "modules.bookings.service.healthians_client.get_access_token",
        new_callable=AsyncMock,
        return_value="tok",
    ), patch(
        "modules.bookings.service.healthians_client.check_serviceability_by_location_v2",
        new_callable=AsyncMock,
        return_value={"status": True, "data": {"zone_id": "99"}, "message": "ok"},
    ):
        response = await async_client.post(
            "/book/check-service-availability",
            headers=_auth_header(950002),
            json={
                "engagement_type_code": "bio_ai",
                "members": [
                    {
                        "user_id": 950002,
                        "address_line": "123 Test St",
                        "city": "Mumbai",
                        "pincode": "400001",
                        "diagnostic_package_id": 1,
                    }
                ],
            },
        )

    assert response.status_code == 200
    engagement_id = response.json()["data"]["members"][0]["engagement_id"]
    type_code = (
        await test_db_session.execute(
            text(
                "SELECT et.code FROM engagements e "
                "JOIN engagement_types et ON et.id = e.engagement_type "
                "WHERE e.engagement_id = :eid"
            ),
            {"eid": engagement_id},
        )
    ).scalar_one_or_none()
    assert type_code == "bio_ai"