"""Build dispatch context from notification member payloads."""

from __future__ import annotations

from typing import Any


def normalize_whatsapp_phone(phone: str | None) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 10:
        return f"91{digits}"
    return digits


def format_phone_display(phone: str | None) -> str:
    """Human-readable phone for template slots (not WhatsApp E.164 routing)."""
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    return digits or str(phone or "").strip()


def _strip_placeholder(value: object | None) -> str:
    text = str(value or "").strip()
    return "" if text == "-" else text


def _phlebo_block_from_pd(pd: dict[str, Any]) -> dict[str, str]:
    """Map Healthians / catalog phlebo fields onto `phlebo.*` template paths.

    Webhooks store flat keys on participant_details (`phlebo_name`, `masked_number`).
    Templates and the variable catalog use `phlebo.phlebo_name` / `phlebo.phlebo_phone`
    (and some email bodies still use `phlebo.phone_number`).
    """
    nested = pd.get("phlebo") if isinstance(pd.get("phlebo"), dict) else {}
    name = _strip_placeholder(
        pd.get("phlebo_name")
        or nested.get("phlebo_name")
        or nested.get("name")
    )
    phone_raw = _strip_placeholder(
        pd.get("phlebo_phone")
        or pd.get("phone_number")
        or pd.get("masked_number")
        or nested.get("phlebo_phone")
        or nested.get("phone_number")
        or nested.get("masked_number")
        or nested.get("phone")
    )
    phone = format_phone_display(phone_raw) if phone_raw else ""
    tracking = _strip_placeholder(
        pd.get("tracking_url")
        or pd.get("tracking_link")
        or nested.get("tracking_url")
        or nested.get("tracking_link")
        or nested.get("url")
    )
    eta = _strip_placeholder(
        pd.get("eta_in_minutes")
        if pd.get("eta_in_minutes") is not None
        else nested.get("eta_in_minutes")
    )
    return {
        "phlebo_name": name,
        "phlebo_phone": phone,
        "phone_number": phone,
        "masked_number": phone or _strip_placeholder(pd.get("masked_number")),
        "tracking_url": tracking,
        "eta_in_minutes": eta,
    }


def _participant_block_from_pd(
    pd: dict[str, Any],
    *,
    fallback_member: dict[str, Any] | None = None,
) -> dict[str, str]:
    name = _strip_placeholder(pd.get("name"))
    first = _strip_placeholder(pd.get("first_name"))
    last = _strip_placeholder(pd.get("last_name"))
    if not first and name:
        parts = name.split(None, 1)
        first = parts[0]
        last = parts[1] if len(parts) > 1 else ""
    if not name:
        name = f"{first} {last}".strip()
    if not name and fallback_member:
        mf = _strip_placeholder(fallback_member.get("first_name"))
        ml = _strip_placeholder(fallback_member.get("last_name"))
        first = first or mf
        last = last or ml
        name = f"{first} {ml}".strip() or first
    phone = _strip_placeholder(pd.get("phone"))
    if not phone and fallback_member:
        phone = _strip_placeholder(fallback_member.get("phone"))
    display_phone = format_phone_display(phone) if phone else ""
    return {
        "name": name or first or "Participant",
        "first_name": first,
        "last_name": last,
        "phone": display_phone,
        "email": _strip_placeholder(pd.get("email"))
        or _strip_placeholder((fallback_member or {}).get("email")),
        "age": _strip_placeholder(pd.get("age")),
        "gender": _strip_placeholder(pd.get("gender")),
        "address": _strip_placeholder(pd.get("address")),
        "pincode": _strip_placeholder(pd.get("pincode")),
    }


# Event emit blocks that templates may reference (e.g. system.auto_booking_failed).
EVENT_TEMPLATE_CONTEXT_KEYS = (
    "emergency",
    "error",
    "provider",
    "booking",
    "engagement",
    "participant",
)


def extract_event_template_context(context: dict[str, Any] | None) -> dict[str, Any]:
    """Pull template-facing event blocks out of an emit context."""
    if not isinstance(context, dict):
        return {}
    out: dict[str, Any] = {}
    for key in EVENT_TEMPLATE_CONTEXT_KEYS:
        block = context.get(key)
        if isinstance(block, dict) and block:
            out[key] = dict(block)
    return out


def attach_event_template_context(
    member: dict[str, Any],
    event_template_context: dict[str, Any] | None,
) -> None:
    """Copy emit event blocks onto a dispatch member for template resolution."""
    if not isinstance(event_template_context, dict):
        return
    for key in EVENT_TEMPLATE_CONTEXT_KEYS:
        block = event_template_context.get(key)
        if isinstance(block, dict) and block:
            member[key] = dict(block)


def _enrich_event_template_blocks(context: dict[str, Any]) -> None:
    """Fill gaps so camp13-style multi-field literals do not collapse to empty."""
    emergency = context.get("emergency") if isinstance(context.get("emergency"), dict) else {}
    booking = context.get("booking") if isinstance(context.get("booking"), dict) else {}
    error = dict(context["error"]) if isinstance(context.get("error"), dict) else {}
    provider = dict(context["provider"]) if isinstance(context.get("provider"), dict) else {}

    summary = str(emergency.get("summary") or "").strip()
    if not str(error.get("error_message") or "").strip() and summary:
        error["error_message"] = summary
    if error:
        context["error"] = error

    if not str(provider.get("name") or "").strip():
        for candidate in (booking.get("provider"), emergency.get("source")):
            name = str(candidate or "").strip()
            if name:
                provider["name"] = name
                break
    if provider:
        context["provider"] = provider


def build_member_context(
    member: dict[str, Any],
    *,
    participant_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    session = member.get("session_details") or {}
    if not isinstance(session, dict):
        session = {}

    pd = participant_details or member.get("participant_details") or {}
    if not isinstance(pd, dict):
        pd = {}

    member_first = str(member.get("first_name") or "").strip()
    member_last = str(member.get("last_name") or "").strip()
    member_name = f"{member_first} {member_last}".strip() or member_first or "Team member"

    gift_url = str(pd.get("gift_url") or "").strip()
    otp_value = str(member.get("otp") or "").strip()

    participant_block = _participant_block_from_pd(pd, fallback_member=member)
    has_enrolled_participant = bool(
        pd.get("participant_user_id")
        or _strip_placeholder(pd.get("name"))
        or _strip_placeholder(pd.get("phone"))
        or _strip_placeholder(pd.get("email"))
    )

    pd_user = pd.get("user") if isinstance(pd.get("user"), dict) else {}
    if pd_user:
        user_block = {k: str(v or "").strip() for k, v in pd_user.items()}
    elif has_enrolled_participant:
        user_block = dict(participant_block)
        user_block["phone"] = normalize_whatsapp_phone(
            str(pd.get("phone") or participant_block.get("phone") or "")
        )
    else:
        legacy_first = member_first or "Participant"
        user_block = {
            "first_name": legacy_first,
            "last_name": member_last,
            "name": member_name if member_name != "Team member" else legacy_first,
            "phone": normalize_whatsapp_phone(member.get("phone")),
            "email": str(member.get("email") or "").strip(),
            "address": str(pd.get("address") or member.get("address") or "").strip(),
        }

    session_date = str(session.get("date") or pd.get("collection_date") or "").strip()
    session_time = str(
        session.get("slot") or session.get("time") or pd.get("collection_time") or ""
    ).strip()
    session_cabin = str(session.get("cabin") or pd.get("cabin_name") or "").strip()
    # Strip display placeholders from legacy payloads
    if session_date == "-":
        session_date = ""
    if session_time == "-":
        session_time = ""
    if session_cabin == "-":
        session_cabin = ""

    phlebo_block = _phlebo_block_from_pd(pd)

    context: dict[str, Any] = {
        "staff": {
            "name": member_name,
            "first_name": member_first,
            "last_name": member_last,
            "phone": str(member.get("phone") or "").strip(),
            "email": str(member.get("email") or "").strip(),
        },
        "user": user_block,
        "participant": participant_block,
        "session": {
            "date": session_date,
            "time": session_time,
            "cabin": session_cabin,
        },
        "phlebo": phlebo_block,
        "report": {
            "blood_report_url": str(member.get("blood_report_url") or "").strip(),
            "bio_ai_report_url": str(member.get("bio_ai_report_url") or "").strip(),
            "face_scan_report_url": str(member.get("face_scan_report_url") or "").strip(),
        },
        "gift": {
            "booker_name": str(pd.get("booker_name") or "").strip(),
            "booker_phone": str(pd.get("booker_phone") or "").strip(),
            "recipient_name": str(pd.get("recipient_name") or user_block.get("first_name") or "").strip(),
            "relationship": str(pd.get("relationship") or "").strip(),
            "gift_url": gift_url,
            "gift_card_url": gift_url,
            "gift_message": str(pd.get("gift_message") or "").strip(),
        },
        # Catalog variables use otp.otp; keep a string alias for legacy {{otp}} templates.
        "otp": {"otp": otp_value},
        "participant_details": pd,
        "external_link": str(member.get("external_link") or "").strip(),
    }

    support_pd = pd.get("support") if isinstance(pd.get("support"), dict) else pd
    if isinstance(support_pd, dict) and (
        support_pd.get("ticket_id") or support_pd.get("query_text")
    ):
        context["support"] = {
            "ticket_id": str(support_pd.get("ticket_id") or "").strip(),
            "query_text": str(support_pd.get("query_text") or "").strip(),
        }

    for key in ("engagement", "consultation", "booking", "emergency", "error", "provider"):
        block = member.get(key)
        if isinstance(block, dict) and block:
            context[key] = {k: v for k, v in block.items() if v is not None}

    # Prefer emit-time participant over staff fallback when PD is empty (ops recipients).
    emit_participant = member.get("participant")
    if isinstance(emit_participant, dict) and emit_participant:
        emit_name = str(emit_participant.get("name") or "").strip()
        emit_phone = str(emit_participant.get("phone") or "").strip()
        emit_email = str(emit_participant.get("email") or "").strip()
        if emit_name or emit_phone or emit_email:
            merged = dict(context.get("participant") or {})
            for key, value in emit_participant.items():
                if value is not None and str(value).strip():
                    merged[key] = value
            context["participant"] = merged

    _enrich_event_template_blocks(context)

    if pd:
        coll_date = str(pd.get("collection_date") or "").strip()
        coll_time = str(pd.get("collection_time") or "").strip()
        if coll_date or coll_time:
            booking = dict(context.get("booking") or {})
            if coll_date:
                booking.setdefault("collection_date", coll_date)
            if coll_time:
                booking.setdefault("collection_time", coll_time)
            context["booking"] = booking
        eng_name = str(pd.get("engagement_name") or "").strip()
        eng_code = str(pd.get("engagement_code") or "").strip()
        eng_label = str(pd.get("engagement") or "").strip()
        if eng_name in ("-", ""):
            eng_name = ""
        if eng_code in ("-", ""):
            eng_code = ""
        if eng_label in ("-", ""):
            eng_label = ""
        if eng_name or eng_code or eng_label:
            engagement = dict(context.get("engagement") or {})
            if eng_name:
                engagement["engagement_name"] = eng_name
            elif eng_label and not engagement.get("engagement_name"):
                engagement["engagement_name"] = eng_label
            if eng_code:
                engagement["engagement_code"] = eng_code
            if eng_label and not engagement.get("engagement_code"):
                engagement["engagement_code"] = eng_label
            context["engagement"] = engagement

    return context
