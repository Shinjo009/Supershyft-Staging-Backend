"""Fulfillment status stays in sync when Healthians booking_id is persisted."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select, text

from modules.bookings.booking_fulfillment import (
    BOOKING_FULFILLMENT_IN_PROGRESS,
    BOOKING_FULFILLMENT_PENDING,
    BOOKING_FULFILLMENT_SUCCEEDED,
    mark_fulfillment_succeeded_if_booked,
)
from modules.bookings.service import create_healthians_booking_after_payment
from modules.engagements.blood_booking_enums import BloodBookingRelation, BloodBookingStatus
from modules.engagements.models import EngagementParticipant, ParticipantBloodBooking
from modules.users.models import User
from tests.modules.bookings.test_bookings_routes import (
    _seed_draft_engagement,
    _seed_healthians_diagnostic_package,
)


@pytest.mark.asyncio
async def test_mark_fulfillment_succeeded_if_booked_promotes_pending(test_db_session):
    await _seed_healthians_diagnostic_package(test_db_session)
    user = User(
        user_id=881001,
        age=30,
        phone="8810010000",
        status="active",
        gender="male",
        city="Mumbai",
        parent_id=None,
    )
    test_db_session.add(user)
    await test_db_session.commit()
    await _seed_draft_engagement(
        test_db_session,
        engagement_id=88101,
        user_id=881001,
        booked_by_user_id=881001,
        locked=False,
    )

    participant = (
        await test_db_session.execute(
            select(EngagementParticipant).where(EngagementParticipant.engagement_id == 88101)
        )
    ).scalar_one()
    participant.booking_fulfillment_status = BOOKING_FULFILLMENT_PENDING
    test_db_session.add(participant)
    await test_db_session.flush()
    test_db_session.add(
        ParticipantBloodBooking(
            engagement_participant_id=participant.engagement_participant_id,
            booking_id="HB881001",
            relation=BloodBookingRelation.primary.value,
            status=BloodBookingStatus.active.value,
        )
    )
    await test_db_session.commit()
    await test_db_session.refresh(participant)

    changed = await mark_fulfillment_succeeded_if_booked(test_db_session, participant=participant)
    await test_db_session.commit()

    assert changed is True
    assert participant.booking_fulfillment_status == BOOKING_FULFILLMENT_SUCCEEDED


@pytest.mark.asyncio
async def test_create_healthians_booking_after_payment_sets_fulfillment_succeeded(
    test_db_session,
):
    await _seed_healthians_diagnostic_package(test_db_session)
    user = User(
        user_id=881002,
        age=30,
        phone="8810020000",
        status="active",
        first_name="Sync",
        last_name="Fulfill",
        gender="male",
        city="Mumbai",
        parent_id=None,
    )
    test_db_session.add(user)
    await test_db_session.commit()
    await _seed_draft_engagement(
        test_db_session,
        engagement_id=881102,
        user_id=881002,
        booked_by_user_id=881002,
        locked=True,
        status="scheduled",
    )

    participant = (
        await test_db_session.execute(
            select(EngagementParticipant).where(EngagementParticipant.engagement_id == 881102)
        )
    ).scalar_one()
    participant.paid = True
    participant.booking_fulfillment_status = BOOKING_FULFILLMENT_IN_PROGRESS
    test_db_session.add(participant)
    await test_db_session.commit()

    healthians_resp = {"status": True, "booking_id": "HI881002", "message": "Booking placed"}
    freeze_resp = {"status": True, "resCode": "RES0001", "message": "ok", "data": {"slot_id": "slot-881"}}

    with patch(
        "modules.bookings.service.healthians_client.get_access_token",
        new_callable=AsyncMock,
        return_value="tok",
    ), patch(
        "modules.bookings.service.healthians_client.freeze_slot_v1",
        new_callable=AsyncMock,
        return_value=freeze_resp,
    ), patch(
        "modules.bookings.service.healthians_client.create_booking_v3",
        new_callable=AsyncMock,
        return_value=healthians_resp,
    ), patch(
        "modules.bookings.service.log_healthians_call",
        new_callable=AsyncMock,
    ):
        results = await create_healthians_booking_after_payment(
            test_db_session,
            members=[{"user_id": 881002, "engagement_id": 881102}],
            caller_user_id=881002,
            allow_active_engagement_status=True,
            preserve_engagement_status=True,
            payment_already_finalized=True,
        )

    assert results[0]["status"] == "success"
    await test_db_session.commit()

    status_row = (
        await test_db_session.execute(
            text(
                "SELECT booking_fulfillment_status FROM engagement_participants "
                "WHERE engagement_id = 881102"
            )
        )
    ).one()
    assert status_row.booking_fulfillment_status == BOOKING_FULFILLMENT_SUCCEEDED

    bid_row = (
        await test_db_session.execute(
            text(
                "SELECT booking_id FROM participant_blood_bookings pbb "
                "JOIN engagement_participants ep ON ep.engagement_participant_id = pbb.engagement_participant_id "
                "WHERE ep.engagement_id = 881102"
            )
        )
    ).scalar_one()
    assert bid_row == "HI881002"