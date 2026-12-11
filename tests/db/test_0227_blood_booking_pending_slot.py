"""Migration 0227 adds pending reschedule slot + unconfirmed booking id columns."""

from __future__ import annotations

import pytest
from sqlalchemy import inspect


@pytest.mark.asyncio
async def test_participant_blood_bookings_has_pending_slot_columns(test_db_session):
    conn = await test_db_session.connection()
    cols = await conn.run_sync(
        lambda sync_conn: {c["name"] for c in inspect(sync_conn).get_columns("participant_blood_bookings")}
    )
    for name in (
        "pending_collection_date",
        "pending_collection_time",
        "pending_collection_time_slot_id",
        "unconfirmed_booking_id",
    ):
        assert name in cols
