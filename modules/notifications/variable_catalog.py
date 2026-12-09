"""Map event variable groups to insertable field paths for admin wizards."""

from __future__ import annotations

VARIABLE_GROUP_FIELDS: dict[str, tuple[str, ...]] = {
    "user": (
        "user.name",
        "user.first_name",
        "user.last_name",
        "user.phone",
        "user.email",
        "user.age",
        "user.gender",
        "user.address",
        "user.pincode",
    ),
    "staff": (
        "staff.name",
        "staff.first_name",
        "staff.last_name",
        "staff.phone",
        "staff.email",
    ),
    "participant": (
        "participant.user_id",
        "participant.name",
        "participant.first_name",
        "participant.last_name",
        "participant.phone",
        "participant.email",
        "participant.age",
        "participant.gender",
        "participant.address",
        "participant.pincode",
    ),
    "engagement": (
        "engagement.engagement_id",
        "engagement.engagement_code",
        "engagement.engagement_name",
        "engagement.engagement_type",
        "engagement.cabin_name",
        "engagement.consultation_types",
    ),
    "session": ("session.date", "session.time", "session.cabin"),
    "booking": (
        "booking.booking_id",
        "booking.vendor_booking_id",
        "booking.provider",
        "booking.package_name",
        "booking.collection_date",
        "booking.collection_time",
        "booking.slot_id",
        "booking.attempt_number",
        "booking.payment_id",
        "booking.order_id",
        "booking.amount",
        "booking.booking_status",
        "booking.failed_at",
        "booking.failed_date",
        "booking.failed_time",
    ),
    "consultation": (
        "consultation.expert_type",
        "consultation.expert_name",
        "consultation.meet_link",
        "consultation.date",
        "consultation.time",
        "consultation.cabin",
    ),
    "payment": ("payment.order_id", "payment.payment_id", "payment.amount", "payment.discount_code"),
    "report": ("report.blood_report_url", "report.bio_ai_report_url", "report.face_scan_report_url"),
    "otp": ("otp.otp",),
    "gift": (
        "gift.booker_name",
        "gift.booker_phone",
        "gift.recipient_name",
        "gift.relationship",
        "gift.gift_url",
        "gift.gift_card_url",
        "gift.gift_message",
    ),
    "support": ("support.ticket_id", "support.query_text"),
    "phlebo": (
        "phlebo.phlebo_name",
        "phlebo.phlebo_phone",
        "phlebo.phone_number",
        "phlebo.tracking_url",
        "phlebo.eta_in_minutes",
    ),
    "error": (
        "error.error_type",
        "error.error_message",
        "error.api_path",
        "error.traceback_summary",
    ),
    "emergency": (
        "emergency.title",
        "emergency.severity",
        "emergency.source",
        "emergency.summary",
        "emergency.occurred_at",
        "emergency.occurred_date",
        "emergency.occurred_time",
        "emergency.environment",
        "emergency.action_needed",
        "emergency.reference",
    ),
    "provider": (
        "provider.name",
        "provider.operation",
        "provider.status_code",
        "provider.response_summary",
    ),
    "server": (
        "server.hostname",
        "server.cpu_usage",
        "server.memory_usage",
        "server.storage_usage",
        "server.load_1m",
        "server.cores",
    ),
}

# Human-readable labels for admin wizards (additive metadata).
VARIABLE_FIELD_META: dict[str, dict[str, str]] = {
    "emergency.title": {
        "label": "Headline",
        "description": "Short headline, e.g. Provider booking failed",
    },
    "emergency.severity": {
        "label": "Severity",
        "description": "How serious it is: critical, high, or medium",
    },
    "emergency.source": {
        "label": "Source",
        "description": "Module or job name where the failure occurred",
    },
    "emergency.summary": {
        "label": "Summary",
        "description": "One sentence describing what went wrong",
    },
    "emergency.occurred_at": {"label": "Occurred at", "description": "ISO timestamp (IST)"},
    "emergency.occurred_date": {"label": "Occurred date", "description": "Date in IST"},
    "emergency.occurred_time": {"label": "Occurred time", "description": "Time in IST"},
    "emergency.environment": {
        "label": "Environment",
        "description": "staging or production",
    },
    "emergency.action_needed": {
        "label": "Action needed",
        "description": "One line telling staff what to check",
    },
    "emergency.reference": {
        "label": "Reference",
        "description": "Request id, job id, or log search key",
    },
    "error.error_type": {"label": "Error type", "description": "Exception class name"},
    "error.error_message": {"label": "Error message", "description": "Truncated error message (no secrets)"},
    "error.api_path": {"label": "API path", "description": "HTTP path when applicable"},
    "error.traceback_summary": {
        "label": "Traceback summary",
        "description": "Last 3 stack frames, truncated",
    },
    "provider.name": {"label": "Provider", "description": "Diagnostic or partner name"},
    "provider.operation": {"label": "Operation", "description": "What we were doing with the provider"},
    "provider.status_code": {"label": "Status code", "description": "HTTP or partner status code"},
    "provider.response_summary": {
        "label": "Response summary",
        "description": "Truncated provider response",
    },
    "booking.provider": {"label": "Booking provider", "description": "Diagnostic provider for this booking"},
    "booking.package_name": {"label": "Package name", "description": "Diagnostic package display name"},
    "booking.slot_id": {"label": "Slot id", "description": "Partner slot identifier"},
    "booking.attempt_number": {"label": "Attempt", "description": "Fulfillment or booking attempt count"},
    "booking.payment_id": {"label": "Payment id", "description": "Razorpay or internal payment id"},
    "booking.order_id": {"label": "Order id", "description": "Razorpay order id"},
    "booking.amount": {"label": "Amount", "description": "Paid amount when known"},
    "booking.booking_status": {
        "label": "Booking status",
        "description": "processing, failed, or confirmed",
    },
    "booking.failed_at": {"label": "Failed at", "description": "ISO timestamp when booking failed"},
    "booking.failed_date": {"label": "Failed date", "description": "Date of failure (IST)"},
    "booking.failed_time": {"label": "Failed time", "description": "Time of failure (IST)"},
    "participant.user_id": {"label": "User id", "description": "Participant user id"},
}


def variable_field_meta_for_paths(paths: list[str]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for path in paths:
        meta = VARIABLE_FIELD_META.get(path)
        if meta:
            out.append({"path": path, "label": meta["label"], "description": meta["description"]})
        else:
            out.append({"path": path, "label": path, "description": ""})
    return out


def fields_for_groups(groups: tuple[str, ...] | list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for field in VARIABLE_GROUP_FIELDS.get(group, ()):
            if field not in seen:
                seen.add(field)
                out.append(field)
    return out


def is_team_recipient(recipient_type: str | None) -> bool:
    """Ops/tech/design departments and onboarding assistants (message goes to internal staff)."""
    rt = (recipient_type or "").strip()
    if not rt:
        return False
    if rt in (
        "assistants",
        "assistants.phlebo",
        "assistants.expert",
        "assistants.staff",
        "departments",
    ):
        return True
    return rt.startswith("departments.")


def variable_groups_for_recipient(
    event_groups: tuple[str, ...] | list[str],
    recipient_type: str | None,
) -> list[str]:
    groups = list(event_groups)
    if not is_team_recipient(recipient_type):
        return groups
    prepend: list[str] = []
    if "staff" not in groups:
        prepend.append("staff")
    if "participant" not in groups and "user" in groups:
        prepend.append("participant")
    return prepend + groups


def variable_fields_for_recipient(
    event_groups: tuple[str, ...] | list[str],
    recipient_type: str | None,
) -> list[str]:
    groups = variable_groups_for_recipient(event_groups, recipient_type)
    if is_team_recipient(recipient_type):
        groups = [g for g in groups if g != "user"]
    return fields_for_groups(groups)


KNOWN_RECIPIENT_TYPES: frozenset[str] = frozenset(
    {
        "user",
        "members",
        "booker",
        "assistants",
        "assistants.phlebo",
        "assistants.expert",
        "assistants.staff",
        "departments",
        "departments.ops",
        "departments.tech",
        "departments.design",
        "departments.ops_camp_crew",
        "departments.expert_camp_crew",
        "custom",
        "payload",
    }
)

RECIPIENT_PAYLOAD_HINTS: dict[str, str] = {
    "user": "user_id or participant_user_id (or user_ids)",
    "members": "members[] or member_contacts[]",
    "booker": "booker_user_id or booker_contact",
    "assistants": "engagement_id → all camp crew",
    "assistants.phlebo": "engagement_id → phlebo assistants",
    "assistants.expert": "engagement_id → expert assistants",
    "assistants.staff": "engagement_id → staff assistants",
    "departments": "active employees with any department assignment",
    "departments.ops": "active employees in ops department",
    "departments.tech": "active employees in tech department",
    "departments.design": "active employees in design department",
    "departments.ops_camp_crew": "active employees in ops camp crew department",
    "departments.expert_camp_crew": "active employees in expert camp crew department",
    "custom": "phones and emails configured on this binding",
    "payload": "phone or email path from API emit context (per binding)",
}
