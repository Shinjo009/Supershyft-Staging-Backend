"""Unit tests for Healthians slot freeze helpers."""

from __future__ import annotations

from datetime import date, time

from modules.bookings.service import (
    _frozen_slot_id_from_healthians_freeze_response,
    _pick_healthians_stm_for_time,
)


def test_frozen_slot_id_prefers_healthians_response_data():
    resp = {"data": {"slot_id": "49873879"}}
    assert _frozen_slot_id_from_healthians_freeze_response(resp, "49873875") == "49873879"


def test_frozen_slot_id_falls_back_to_requested():
    resp = {"data": {}}
    assert _frozen_slot_id_from_healthians_freeze_response(resp, "49873875") == "49873875"


def test_pick_healthians_stm_for_time_matches_collection_schedule():
    slots = [
        {
            "slot_date": "2026-07-15",
            "slot_time": "06:00:00",
            "stm_id": "STM-A",
        },
        {
            "slot_date": "2026-07-15",
            "slot_time": "07:00:00",
            "stm_id": "STM-B",
        },
    ]
    picked = _pick_healthians_stm_for_time(slots, date(2026, 7, 15), time(6, 0))
    assert picked == "STM-A"