from datetime import date

import pytest

from core.exceptions import AppError
from modules.diagnostics.redcliffe.booking_helpers import (
    build_redcliffe_cancel_payload,
    build_redcliffe_reschedule_payload,
    extract_redcliffe_booking_id,
    geocoded_dict_from_participant,
    is_redcliffe_update_success,
    participant_address_matches_form,
    slim_redcliffe_slots,
)


def test_slim_redcliffe_slots_maps_stm_id():
    raw = [
        {
            "id": 27,
            "format_12_hrs": {"start_time": "03:30 PM", "end_time": "04:30 PM"},
        }
    ]
    slim = slim_redcliffe_slots(raw, collection_date=date(2026, 4, 15))
    assert slim[0]["stm_id"] == "27"
    assert slim[0]["slot_time"] == "03:30 PM"
    assert slim[0]["slot_date"] == "2026-04-15"


def test_extract_redcliffe_booking_id_prefers_confirm():
    assert extract_redcliffe_booking_id({"booking_id": 99}) == "99"
    assert extract_redcliffe_booking_id({"pk": 88}) == "88"


def test_build_redcliffe_cancel_payload():
    payload = build_redcliffe_cancel_payload(booking_id="1360273", remark="not available")
    assert payload == {
        "booking_status": "cancelled",
        "booking_id": 1360273,
        "remark": "not available",
    }


def test_build_redcliffe_reschedule_payload():
    payload = build_redcliffe_reschedule_payload(
        booking_id="1360273",
        remark="customer request",
        collection_date=date(2023, 2, 16),
        collection_slot_id="14",
    )
    assert payload["booking_status"] == "rescheduled"
    assert payload["booking_id"] == 1360273
    assert payload["collection_slot"] == 14
    assert payload["collection_date"] == "2023-02-16"


def test_build_redcliffe_cancel_payload_requires_remark():
    with pytest.raises(AppError) as exc:
        build_redcliffe_cancel_payload(booking_id="1", remark="  ")
    assert exc.value.error_code == "INVALID_CANCELLATION_REASON"


def test_is_redcliffe_update_success():
    assert is_redcliffe_update_success(
        {"status": "success", "booking_status": "cancelled"},
        expected_status="cancelled",
    )
    assert is_redcliffe_update_success(
        {"status": "success", "message": "Booking is rescheduled"},
        expected_status="rescheduled",
    )
    assert not is_redcliffe_update_success(
        {"status": "Failed", "message": "Phlebo assigned"},
        expected_status="cancelled",
    )


class _ParticipantStub:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


def test_participant_address_matches_form():
    participant = _ParticipantStub(
        address="123 Main St",
        landmark="Near mall",
        city="Mumbai",
        pincode="400069",
        latitude=19.0,
        longitude=72.0,
    )
    assert participant_address_matches_form(
        participant,
        address_line="123 Main St",
        landmark="Near mall",
        city="Mumbai",
        pincode="400069",
    )
    assert not participant_address_matches_form(
        participant,
        address_line="Different",
        landmark="Near mall",
        city="Mumbai",
        pincode="400069",
    )


def test_geocoded_dict_from_participant():
    participant = _ParticipantStub(
        latitude=19.076,
        longitude=72.8777,
        state="Maharashtra",
        country="India",
        city="Mumbai",
    )
    data = geocoded_dict_from_participant(participant)
    assert data["geocoding_provider"] == "redcliffe"
    assert data["latitude"] == pytest.approx(19.076)