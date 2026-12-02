"""Migration 0221 adds nullable booking fulfillment columns on engagement_participants."""

from __future__ import annotations

import pytest
from sqlalchemy import inspect


@pytest.mark.asyncio
async def test_engagement_participant_has_booking_fulfillment_columns(test_db_session):
    conn = await test_db_session.connection()
    cols = await conn.run_sync(
        lambda sync_conn: {
            c["name"]
            for c in inspect(sync_conn).get_columns("engagement_participants")
        }
    )
    for name in (
        "booking_fulfillment_status",
        "booking_fulfillment_attempts",
        "booking_fulfillment_error",
        "booking_fulfillment_updated_at",
    ):
        assert name in cols