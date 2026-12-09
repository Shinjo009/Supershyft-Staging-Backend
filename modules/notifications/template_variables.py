"""Resolve template_variables slots into positional WhatsApp values."""

from __future__ import annotations

import re
from typing import Any


def _get_nested(context: dict[str, Any], path: str) -> str:
    if path == "participant_details":
        raw = context.get("participant_details")
        if isinstance(raw, dict):
            return ""
        return str(raw or "")
    if path == "external_link":
        return str(context.get("external_link") or "")
    if path == "otp":
        raw = context.get("otp")
        if isinstance(raw, dict):
            return str(raw.get("otp") or "").strip()
        return str(raw or "").strip()

    parts = path.split(".")
    node: Any = context
    for part in parts:
        if not isinstance(node, dict):
            return ""
        node = node.get(part)
    if node is None:
        return ""
    return str(node).strip()


def _normalize_slot_source(source: str) -> str:
    """Accept admin-style `{{user.first_name}}` / `[[path]]` stored as source instead of a path."""
    trimmed = source.strip()
    match = re.fullmatch(r"\{\{([^}]+)\}\}", trimmed) or re.fullmatch(
        r"\[\[([^\]]+)\]\]", trimmed
    )
    if match:
        return _expand_email_placeholder(match.group(1).strip())
    return trimmed


def _salvage_empty_placeholder_literal(context: dict[str, Any]) -> str:
    """When a placeholder-only literal resolves empty, pick a diagnostic fallback."""
    for path in (
        "error.error_message",
        "emergency.summary",
        "provider.name",
        "booking.provider",
        "participant.name",
        "emergency.title",
    ):
        value = _get_nested(context, path)
        if value:
            return value
    return "none"


def _is_corrupted_multi_mustache_source(source: str) -> bool:
    """Detect greedy-admin saves like `a}}|{{b}}|{{c` stored as source instead of literal."""
    if source in ("", "literal") or source.startswith("expression:"):
        return False
    return "{{" in source or "}}" in source or "[[" in source or "]]" in source


def _rebuild_template_from_corrupted_source(source: str) -> str:
    raw = source.strip()
    if not (raw.startswith("{{") or raw.startswith("[[")):
        raw = "{{" + raw
    if not (raw.endswith("}}") or raw.endswith("]]")):
        raw = raw + "}}"
    # Drop dangling unclosed trailing tags (e.g. ...{{participar)
    raw = re.sub(r"\{\{[^{}]*$", "", raw)
    raw = re.sub(r"\[\[[^\[\]]*$", "", raw)
    return raw


def resolve_slot(slot: dict[str, Any], context: dict[str, Any]) -> str:
    source = str(slot.get("source") or "").strip()
    if source == "literal":
        raw = str(slot.get("value") or "")
        # Drop dangling unclosed tags from truncated admin inputs.
        raw = re.sub(r"\{\{[^{}]*$", "", raw)
        raw = re.sub(r"\[\[[^\[\]]*$", "", raw)
        rendered = interpolate_email_template(raw, context)
        if rendered.strip():
            return rendered
        # camp13 slot 4 style: [[error.*]][[api]][[provider]] can collapse to "" when
        # those fields are blank even though emergency.summary is present.
        if re.search(r"\{\{|\[\[", raw):
            return _salvage_empty_placeholder_literal(context)
        return rendered
    if source.startswith("expression:"):
        return source.removeprefix("expression:")
    # Admin used to save `{{a}}|{{b}}` as one source path via greedy regex — recover.
    if _is_corrupted_multi_mustache_source(source):
        rendered = interpolate_email_template(
            _rebuild_template_from_corrupted_source(source), context
        )
        if rendered.strip():
            return rendered
        return _salvage_empty_placeholder_literal(context)
    return _get_nested(context, _normalize_slot_source(source))


def _resolve_member_ref(ref: str, context: dict[str, Any]) -> str:
    """Map n8n-era `member.*` refs onto dispatch context."""
    key = ref.strip()
    if key.startswith("member."):
        field = key.removeprefix("member.")
        aliases = {
            "first_name": "user.first_name",
            "last_name": "user.last_name",
            "phone": "user.phone",
            "email": "user.email",
            "otp": "otp",
        }
        path = aliases.get(field, field)
        return _get_nested(context, path)
    return _get_nested(context, key)


def _resolve_legacy_component_slots(
    template_variables: list[Any],
    context: dict[str, Any],
) -> list[str]:
    """Legacy DB rows store Meta-style component lists with parameter refs."""
    values: list[str] = []
    for item in template_variables:
        if not isinstance(item, dict):
            continue
        params = item.get("parameters") or []
        if not isinstance(params, list):
            continue
        for param in params:
            if not isinstance(param, dict):
                continue
            ref = str(param.get("ref") or param.get("source") or "").strip()
            if ref:
                values.append(_resolve_member_ref(ref, context))
    return values


def resolve_slots(
    template_variables: dict[str, Any] | list[Any] | None,
    context: dict[str, Any],
) -> list[str]:
    if isinstance(template_variables, list):
        return _resolve_legacy_component_slots(template_variables, context)
    if not isinstance(template_variables, dict):
        return []
    slots = template_variables.get("slots") or []
    if not isinstance(slots, list):
        return []
    ordered = sorted(
        (s for s in slots if isinstance(s, dict)),
        key=lambda s: int(s.get("index") or 0),
    )
    return [resolve_slot(slot, context) for slot in ordered]


def _resolve_header_scalar(
    header: dict[str, Any],
    *,
    source_key: str,
    value_key: str,
    context: dict[str, Any],
) -> str | None:
    source = str(header.get(source_key) or "").strip()
    if source == "literal":
        raw = str(header.get(value_key) or "").strip()
        return interpolate_email_template(raw, context) or None
    if source:
        normalized = _normalize_slot_source(source)
        value = _get_nested(context, normalized)
        if value:
            return str(value).strip()
    return None


def resolve_header_link(
    template_variables: dict[str, Any] | None,
    context: dict[str, Any],
) -> str | None:
    if not isinstance(template_variables, dict):
        return None
    header = template_variables.get("header")
    if isinstance(header, dict):
        link = _resolve_header_scalar(
            header, source_key="source", value_key="value", context=context
        )
        if link:
            return link
    attachments = template_variables.get("attachments")
    if isinstance(attachments, dict):
        for key in ("pdflink", "medialink"):
            ref = attachments.get(key)
            if not isinstance(ref, str) or not ref.strip():
                continue
            if ref.strip().startswith("http"):
                return ref.strip()
            if "{{" in ref:
                source = ref.replace("{{", "").replace("}}", "").strip()
                inner = _expand_email_placeholder(source) if "." not in source else source
                value = _get_nested(context, inner) if "." in inner else str(context.get(inner) or "")
                if value:
                    return value
    return None


def resolve_header_filename(
    template_variables: dict[str, Any] | None,
    context: dict[str, Any],
) -> str | None:
    if not isinstance(template_variables, dict):
        return None
    header = template_variables.get("header")
    if not isinstance(header, dict):
        return None
    return _resolve_header_scalar(
        header,
        source_key="filename_source",
        value_key="filename_value",
        context=context,
    )


def build_legacy_message_csv(
    template_name: str,
    resolved_slots: list[str],
) -> str:
    parts = [template_name.strip(), *resolved_slots]
    return ",".join(parts)


def _expand_email_placeholder(path: str) -> str:
    key = path.strip()
    if key == "first_name":
        return "user.first_name"
    if key == "email":
        return "user.email"
    return key


def render_otp_digit_boxes_html(context: dict[str, Any]) -> str:
    """Six high-contrast digit cells for OTP emails (email client friendly)."""
    otp = str(_get_nested(context, "otp.otp") or "").strip()
    digits = [c for c in otp if c.isdigit()][:6]
    if not digits:
        return (
            '<span style="font-size:32px;font-weight:700;color:#ffffff;'
            'letter-spacing:6px;font-family:Consolas,Monaco,monospace;">'
            f"{otp}</span>"
        )
    cell = (
        'display:inline-block;min-width:40px;max-width:48px;padding:14px 6px;'
        "margin:0 3px;background-color:rgba(255,255,255,0.14);border-radius:10px;"
        "font-size:28px;font-weight:700;color:#ffffff;line-height:1;"
        'font-family:Consolas,Monaco,"Courier New",monospace;text-align:center;'
        "vertical-align:middle;"
    )
    return "".join(f'<span style="{cell}">{d}</span>' for d in digits)


def interpolate_email_template(text: str, context: dict[str, Any]) -> str:
    if not text:
        return text

    def replacer(match: re.Match[str]) -> str:
        raw = (match.group(1) or match.group(2) or "").strip()
        if raw == "otp.digit_boxes":
            return render_otp_digit_boxes_html(context)
        inner = _expand_email_placeholder(raw)
        return _get_nested(context, inner)

    # Support both {{path}} and mistaken [[path]] from the admin UI.
    return re.sub(r"\{\{([^}]+)\}\}|\[\[([^\]]+)\]\]", replacer, text)
