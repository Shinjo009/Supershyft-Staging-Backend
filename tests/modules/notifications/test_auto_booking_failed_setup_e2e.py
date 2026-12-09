"""E2E: system.auto_booking_failed appears on engagement notification setup when home + auto on."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from modules.engagement_notifications.notification_setup import (
    build_notification_setup_for_engagement,
    build_notification_setup_for_profile,
    list_addable_event_codes,
)
from modules.notifications.event_applicability import profile_from_mapping
from tests.helpers.engagement_types import engagement_type_id


async def _insert_engagement(
    test_db_session,
    *,
    eid: int,
    blood_collection_type: str,
    auto_booking: bool,
    etype: str = "blood_test",
) -> None:
    type_id = await engagement_type_id(test_db_session, etype)
    await test_db_session.execute(
        text(
            """
            INSERT INTO engagements (
                engagement_id, engagement_name, engagement_code, engagement_type,
                assessment_package_id, diagnostic_package_id, city, slot_duration,
                start_date, end_date, status, blood_collection_type, payment_type,
                auto_booking
            )
            VALUES (
                :eid, 'Auto Book Fail Setup', :code, :etype, 1, 1, 'BLR', 20,
                CURRENT_DATE, CURRENT_DATE + 1, 1, :bct, 'paid_by_group', :auto
            )
            ON CONFLICT (engagement_id) DO NOTHING
            """
        ),
        {
            "eid": eid,
            "code": f"ABF{eid}",
            "etype": type_id,
            "bct": blood_collection_type,
            "auto": auto_booking,
        },
    )
    await test_db_session.commit()


@pytest.mark.asyncio
async def test_notification_setup_includes_auto_booking_failed_when_home_auto_on(
    test_db_session,
):
    eid = 992101
    await _insert_engagement(
        test_db_session,
        eid=eid,
        blood_collection_type="home_collection",
        auto_booking=True,
    )

    setup = await build_notification_setup_for_engagement(test_db_session, eid)
    failed = next(
        (e for e in setup["events"] if e["event_code"] == "system.auto_booking_failed"),
        None,
    )
    assert failed is not None
    assert failed["is_applicable"] is True
    assert failed["is_extra"] is False
    assert failed["name"] == "Auto booking failed"


@pytest.mark.asyncio
async def test_notification_setup_excludes_auto_booking_failed_when_auto_off(
    test_db_session,
):
    eid = 992102
    await _insert_engagement(
        test_db_session,
        eid=eid,
        blood_collection_type="home_collection",
        auto_booking=False,
    )

    setup = await build_notification_setup_for_engagement(test_db_session, eid)
    codes = {e["event_code"] for e in setup["events"]}
    assert "system.auto_booking_failed" not in codes


@pytest.mark.asyncio
async def test_notification_setup_profile_query_home_auto_on(test_db_session):
    profile = profile_from_mapping(
        {
            "engagement_kind": "blood_test",
            "payment_type": "paid_by_group",
            "blood_collection_type": "home_collection",
            "auto_booking": True,
        }
    )
    setup = await build_notification_setup_for_profile(test_db_session, profile)
    failed = next(
        (e for e in setup["events"] if e["event_code"] == "system.auto_booking_failed"),
        None,
    )
    assert failed is not None
    assert failed["is_applicable"] is True


def test_addable_events_do_not_list_auto_booking_failed_when_already_applicable():
    profile = profile_from_mapping(
        {
            "engagement_kind": "blood_test",
            "blood_collection_type": "home_collection",
            "auto_booking": True,
            "payment_type": "paid_by_group",
        }
    )
    addable_codes = {e["code"] for e in list_addable_event_codes(profile)}
    assert "system.auto_booking_failed" not in addable_codes
