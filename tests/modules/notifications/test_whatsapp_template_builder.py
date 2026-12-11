"""Tests for WhatsApp template slot resolution and send payload building."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.notifications.models import NotificationService
from modules.notifications.template_variables import (
    build_legacy_message_csv,
    resolve_header_filename,
    resolve_header_link,
    resolve_slots,
)
from modules.notifications.whatsapp_template_builder import build_whatsapp_send_payload


def test_sanitize_whatsapp_template_param_strips_newlines_and_tabs():
    from modules.notifications.whatsapp_template_builder import sanitize_whatsapp_template_param

    raw = (
        "Client error '401 Unauthorized' for url 'https://example.com/x'\n"
        "For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/401"
    )
    cleaned = sanitize_whatsapp_template_param(raw)
    assert "\n" not in cleaned
    assert "\t" not in cleaned
    assert "401 Unauthorized" in cleaned
    assert "     " not in cleaned


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_sanitizes_newline_body_params():
    """Meta #132018: newlines in body params make queued messages fail delivery."""
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "camp13",
                    "language": "en",
                    "components": [{"type": "BODY", "text": "{{1}} {{2}} {{3}}"}],
                }
            ]
        }
    )
    svc = NotificationService(
        service_key="system-auto-booking-failed-whatsapp",
        display_name="Auto booking failed",
        channel="whatsapp",
        template_name="camp13",
        template_variables={
            "slots": [
                {"index": 1, "source": "staff.name"},
                {"index": 2, "source": "emergency.title"},
                {"index": 3, "source": "emergency.summary"},
            ]
        },
    )
    member = {
        "first_name": "Harshili",
        "last_name": "",
        "emergency": {
            "title": "Auto booking failed",
            "summary": "Client error '401'\nFor more information check: https://x",
        },
    }

    _, components, _ = await build_whatsapp_send_payload(client, svc, member=member)
    body = next(c for c in components if c.get("type") == "body")
    texts = [p["text"] for p in body["parameters"]]
    assert texts[0] == "Harshili"
    assert texts[1] == "Auto booking failed"
    assert "\n" not in texts[2]
    assert "401" in texts[2]


def test_resolve_slots_otp():
    context = {"otp": {"otp": "654321"}, "user": {"first_name": "A"}}
    tv = {"slots": [{"index": 1, "source": "otp.otp"}]}
    assert resolve_slots(tv, context) == ["654321"]


def test_resolve_header_filename_literal_and_variable():
    context = {"report": {"filename": "blood-report.pdf"}}
    assert (
        resolve_header_filename(
            {"header": {"filename_source": "literal", "filename_value": "document.pdf"}},
            context,
        )
        == "document.pdf"
    )
    assert (
        resolve_header_filename(
            {"header": {"filename_source": "report.filename"}},
            context,
        )
        == "blood-report.pdf"
    )
    assert resolve_header_filename({"header": {"source": "literal", "value": "https://x"}}, context) is None


def test_resolve_header_link_literal_and_variable():
    context = {"user": {"first_name": "A"}, "gift": {"gift_card_url": "https://x/y.pdf"}}
    assert (
        resolve_header_link(
            {"header": {"source": "literal", "value": "https://static/pretest.pdf"}},
            context,
        )
        == "https://static/pretest.pdf"
    )
    assert (
        resolve_header_link({"header": {"source": "gift.gift_card_url"}}, context)
        == "https://x/y.pdf"
    )


def test_resolve_slots_literal_mustache_interpolates():
    context = {"user": {"first_name": "Pratheek"}}
    tv = {
        "slots": [
            {"index": 1, "source": "literal", "value": "Hello {{user.first_name}}"},
            {"index": 2, "source": "{{user.first_name}}"},
        ]
    }
    assert resolve_slots(tv, context) == ["Hello Pratheek", "Pratheek"]


def test_resolve_slots_auto_booking_failed_camp13_shape():
    """camp13 / system.auto_booking_failed: emergency slot + [[ ]] literals must resolve."""
    from modules.notifications.context_builder import (
        attach_event_template_context,
        build_member_context,
        extract_event_template_context,
    )

    emit_context = {
        "emergency": {
            "title": "Auto booking failed",
            "summary": "Provider booking failed",
            "occurred_at": "2026-12-09 13:49 IST",
        },
        "error": {
            "error_message": "401 Unauthorized",
            "api_path": "/createBooking",
        },
        "provider": {"name": "healthians"},
        "participant_details": {
            "name": "Ada Lovelace",
            "phone": "919999999999",
            "email": "ada@example.com",
        },
    }
    member = {
        "first_name": "Ketan",
        "last_name": "Kedar",
        "phone": "919769422110",
        "email": "ops@example.com",
        "participant_details": emit_context["participant_details"],
    }
    attach_event_template_context(member, extract_event_template_context(emit_context))
    context = build_member_context(member)

    tv = {
        "slots": [
            {"index": 1, "source": "staff.name"},
            {"index": 2, "source": "emergency.title"},
            {"index": 3, "source": "emergency.summary"},
            {
                "index": 4,
                "source": "literal",
                "value": "[[error.error_message]][[error.api_path]][[provider.name]]",
            },
            {
                "index": 5,
                "source": "literal",
                "value": "{{participant.name}}{{participant.phone}}{{participant.email}}",
            },
            {"index": 6, "source": "emergency.occurred_at"},
        ]
    }
    slots = resolve_slots(tv, context)
    assert slots[0] == "Ketan Kedar"
    assert slots[1] == "Auto booking failed"
    assert slots[2] == "Provider booking failed"
    assert slots[3] == "401 Unauthorized/createBookinghealthians"
    assert slots[4].startswith("Ada Lovelace")
    assert "ada@example.com" in slots[4]
    assert slots[5] == "2026-12-09 13:49 IST"


def test_normalize_bracket_slot_source():
    context = {"emergency": {"title": "Auto booking failed"}}
    tv = {"slots": [{"index": 1, "source": "[[emergency.title]]"}]}
    assert resolve_slots(tv, context) == ["Auto booking failed"]


def test_resolve_corrupted_multi_mustache_source_as_literal():
    """Admin greedy regex saved {{a}}|{{b}} as one source path — must still interpolate."""
    context = {
        "error": {"error_message": "401 Unauthorized", "api_path": "/createBooking_v3"},
        "provider": {"name": "healthians"},
        "participant": {
            "name": "Ada Lovelace",
            "phone": "9999999999",
            "email": "ada@example.com",
        },
    }
    tv = {
        "slots": [
            {
                "index": 4,
                "source": "error.error_message}}|{{error.api_path}}|{{provider.name",
            },
            {
                "index": 5,
                "source": "participant.name}}{{participant.phone}}{{participant.email",
            },
        ]
    }
    assert resolve_slots(tv, context) == [
        "401 Unauthorized|/createBooking_v3|healthians",
        "Ada Lovelace9999999999ada@example.com",
    ]


def test_resolve_participant_literal_with_truncated_trailing_tag():
    context = {
        "participant": {
            "name": "Ada Lovelace",
            "phone": "9999999999",
            "email": "ada@example.com",
        }
    }
    tv = {
        "slots": [
            {
                "index": 5,
                "source": "literal",
                "value": "{{participant.name}}{{participant.phone}}{{participant.email}}{{participar",
            }
        ]
    }
    assert resolve_slots(tv, context) == ["Ada Lovelace9999999999ada@example.com"]


def test_camp13_ops_member_uses_emit_participant_not_staff():
    from modules.notifications.context_builder import (
        attach_event_template_context,
        build_member_context,
        extract_event_template_context,
    )

    emit = {
        "participant": {
            "name": "Booking User",
            "phone": "919999999999",
            "email": "booker@example.com",
        },
        "participant_details": {
            "name": "Booking User",
            "phone": "919999999999",
            "email": "booker@example.com",
        },
        "error": {"error_message": "401", "api_path": ""},
        "provider": {"name": "healthians"},
        "emergency": {"title": "Auto booking failed", "summary": "401"},
    }
    # Ops recipient member (staff), not the booked participant.
    member = {"first_name": "Pratheek", "last_name": "Bedre", "phone": "918762830757"}
    attach_event_template_context(member, extract_event_template_context(emit))
    member["participant_details"] = emit["participant_details"]
    ctx = build_member_context(member)
    assert ctx["staff"]["name"] == "Pratheek Bedre"
    assert ctx["participant"]["name"] == "Booking User"
    tv = {
        "slots": [
            {
                "index": 5,
                "source": "participant.name}}{{participant.phone}}{{participant.email",
            }
        ]
    }
    slot = resolve_slots(tv, ctx)[0]
    assert "Booking User" in slot
    assert "booker@example.com" in slot
    assert "Pratheek" not in slot


def test_camp13_slot4_salvages_when_error_provider_blank():
    """Prod failure: slot 4 [[error.*]][[api]][[provider]] was empty while summary existed."""
    from modules.notifications.context_builder import (
        attach_event_template_context,
        build_member_context,
        extract_event_template_context,
    )

    member = {"first_name": "Ketan", "last_name": "Kedar"}
    attach_event_template_context(
        member,
        extract_event_template_context(
            {
                "emergency": {
                    "title": "Auto booking failed",
                    "summary": "Healthians create returned 401",
                    "source": "bookings.auto_booking",
                    "occurred_at": "t",
                },
                "error": {"error_message": "", "api_path": ""},
                "provider": {"name": ""},
            }
        ),
    )
    context = build_member_context(member)
    tv = {
        "slots": [
            {
                "index": 4,
                "source": "literal",
                "value": "[[error.error_message]][[error.api_path]][[provider.name]]",
            }
        ]
    }
    # Enrichment copies emergency.summary into error.error_message before resolve.
    assert resolve_slots(tv, context) == [
        "Healthians create returned 401bookings.auto_booking"
    ]


def test_legacy_csv_otp():
    assert build_legacy_message_csv("otp", ["123456"]) == "otp,123456"


def test_resolve_slots_legacy_component_list():
    context = {"otp": {"otp": "654321"}, "user": {"first_name": "Pratheek"}}
    tv = [
        {
            "component": "body",
            "parameters": [
                {"ref": "member.first_name", "type": "text"},
                {"ref": "member.otp", "type": "text"},
            ],
        }
    ]
    assert resolve_slots(tv, context) == ["Pratheek", "654321"]
    assert build_legacy_message_csv("otpmsg", resolve_slots(tv, context)) == (
        "otpmsg,Pratheek,654321"
    )


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_infers_otp_slots_when_unconfigured():
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "otpmsg__",
                    "language": "en",
                    "components": [{"type": "BODY", "text": "Hi {{1}}, code {{2}}"}],
                }
            ]
        }
    )
    svc = NotificationService(
        service_key="whatapi-otp",
        display_name="OTP",
        channel="whatsapp",
        template_name="otpmsg",
        template_variables=None,
        require_otp=True,
    )
    member = {"first_name": "Pratheek", "phone": "8762830757", "otp": "482913"}

    name, components, _ = await build_whatsapp_send_payload(client, svc, member=member)

    assert name == "otpmsg__"
    body = next(c for c in components if c.get("type") == "body")
    texts = [p["text"] for p in body["parameters"]]
    assert texts == ["Pratheek", "482913"]


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_prefers_english_language():
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "otpmsg__",
                    "language": "sk",
                    "components": [{"type": "BODY", "text": "{{1}}"}],
                },
                {
                    "name": "otpmsg__",
                    "language": "en",
                    "components": [{"type": "BODY", "text": "{{1}}"}],
                },
            ]
        }
    )
    svc = NotificationService(
        service_key="whatapi-otp",
        display_name="OTP",
        channel="whatsapp",
        template_name="otpmsg",
        template_variables={"slots": [{"index": 1, "source": "otp.otp"}]},
    )
    member = {"first_name": "A", "otp": "123456"}

    _, _, language = await build_whatsapp_send_payload(client, svc, member=member)

    assert language == "en"


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_uses_meta_canonical_template_name():
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "otpmsg__",
                    "language": "en",
                    "components": [
                        {
                            "type": "BODY",
                            "text": "Hello {{1}}, code {{2}}",
                        }
                    ],
                }
            ]
        }
    )
    svc = NotificationService(
        service_key="whatapi-otp",
        display_name="OTP",
        channel="whatsapp",
        template_name="otpmsg",
        template_variables={
            "slots": [
                {"index": 1, "source": "user.first_name"},
                {"index": 2, "source": "otp.otp"},
            ]
        },
    )
    member = {"first_name": "A", "otp": "123456"}

    name, components, language = await build_whatsapp_send_payload(
        client, svc, member=member
    )

    assert name == "otpmsg__"
    assert language == "en"
    assert components
    client.fetch_message_template.assert_awaited_once_with(template_name="otpmsg")


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_document_header_filename_from_config():
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "camp15",
                    "language": "en",
                    "components": [
                        {"type": "HEADER", "format": "DOCUMENT"},
                        {"type": "BODY", "text": "Hi {{1}}"},
                    ],
                }
            ]
        }
    )
    svc = NotificationService(
        service_key="pretest-whatsapp-session-v1",
        display_name="Pretest PDF",
        channel="whatsapp",
        template_name="camp15",
        template_variables={
            "slots": [{"index": 1, "source": "literal", "value": "Hello"}],
            "header": {
                "source": "literal",
                "value": "https://supershyft.com/reports/tCO8xWspk1Mdxsn5.pdf",
                "filename_source": "literal",
                "filename_value": "pretest-guidelines.pdf",
            },
        },
    )
    member = {"first_name": "Pratheek"}

    _, components, _ = await build_whatsapp_send_payload(client, svc, member=member)

    doc = components[0]["parameters"][0]["document"]
    assert doc["link"] == "https://supershyft.com/reports/tCO8xWspk1Mdxsn5.pdf"
    assert doc["filename"] == "pretest-guidelines.pdf"


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_video_header():
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "inst_phlebo_3",
                    "language": "en",
                    "components": [
                        {"type": "HEADER", "format": "VIDEO"},
                        {
                            "type": "BODY",
                            "text": (
                                "Hello {{1}},\n\nPlease watch the attached video...\n{{2}}\n\n"
                                "Regards\nTeam Supershyft"
                            ),
                        },
                    ],
                }
            ]
        }
    )
    video_url = (
        "https://api.supershyft.com/media/video/Admin%20dashboard%20guide%20-%20English.mp4"
    )
    svc = NotificationService(
        service_key="reminders-booking-guide-whatsapp",
        display_name="Booking guide video for phlebos | English",
        channel="whatsapp",
        template_name="inst_phlebo_3",
        template_variables={
            "slots": [
                {"index": 1, "source": "literal", "value": "Harshili Gada"},
                {
                    "index": 2,
                    "source": "literal",
                    "value": "https://admin.supershyft.com/engagements/console",
                },
            ],
            "header": {"source": "literal", "value": video_url},
        },
    )
    member = {"first_name": "Harshili"}

    name, components, language = await build_whatsapp_send_payload(
        client, svc, member=member
    )

    assert name == "inst_phlebo_3"
    assert language == "en"
    header = components[0]
    assert header["type"] == "header"
    assert header["parameters"][0] == {
        "type": "video",
        "video": {"link": video_url},
    }
    body = components[1]
    assert [p["text"] for p in body["parameters"]] == [
        "Harshili Gada",
        "https://admin.supershyft.com/engagements/console",
    ]


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_image_header():
    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "camp_image",
                    "language": "en",
                    "components": [
                        {"type": "HEADER", "format": "IMAGE"},
                        {"type": "BODY", "text": "Hi {{1}}"},
                    ],
                }
            ]
        }
    )
    image_url = "https://api.supershyft.com/media/image/guide.png"
    svc = NotificationService(
        service_key="image-guide-whatsapp",
        display_name="Image guide",
        channel="whatsapp",
        template_name="camp_image",
        template_variables={
            "slots": [{"index": 1, "source": "literal", "value": "Hello"}],
            "header": {"source": "literal", "value": image_url},
        },
    )

    _, components, _ = await build_whatsapp_send_payload(
        client, svc, member={"first_name": "A"}
    )

    assert components[0]["parameters"][0] == {
        "type": "image",
        "image": {"link": image_url},
    }


@pytest.mark.asyncio
async def test_build_whatsapp_send_payload_fails_on_empty_slot_instead_of_sending_none():
    """NOT-4: an empty value used to go out as the literal word "none" ("Hi none, ...")."""
    from core.exceptions import AppError

    client = MagicMock()
    client.fetch_message_template = AsyncMock(
        return_value={
            "data": [
                {
                    "name": "report_ready",
                    "language": "en",
                    "components": [{"type": "BODY", "text": "Hi {{1}}, your report: {{2}}"}],
                }
            ]
        }
    )
    svc = NotificationService(
        service_key="report-ready-wa",
        display_name="Report ready",
        channel="whatsapp",
        template_name="report_ready",
        template_variables={
            "slots": [
                {"index": 1, "source": "user.first_name"},
                {"index": 2, "source": "report.url"},
            ]
        },
    )

    with pytest.raises(AppError) as excinfo:
        await build_whatsapp_send_payload(client, svc, member={"first_name": "", "last_name": ""})

    assert excinfo.value.error_code == "INVALID_INPUT"
    assert "is empty" in excinfo.value.message
