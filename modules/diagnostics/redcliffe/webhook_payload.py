"""Parse Redcliffe webhook bodies and resolve local identity for sync logs."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.diagnostics.redcliffe.booking_helpers import extract_redcliffe_booking_id
from modules.engagements.blood_bookings_repository import BloodBookingsRepository
from modules.engagements.models import EngagementParticipant
from modules.users.models import User


def parse_redcliffe_webhook_body(raw_body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(
            status_code=400,
            error_code="INVALID_PAYLOAD",
            message="Invalid JSON webhook body",
        ) from exc
    if not isinstance(parsed, dict):
        raise AppError(
            status_code=400,
            error_code="INVALID_PAYLOAD",
            message="Webhook body must be a JSON object",
        )
    return parsed


def extract_webhook_type(body: dict[str, Any]) -> str | None:
    for key in ("webhook_type", "webhookType", "hook_type"):
        value = body.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    data = body.get("data")
    if isinstance(data, dict):
        nested = data.get("webhook_type") or data.get("type")
        if nested is not None and str(nested).strip():
            return str(nested).strip()
    return None


def _add_booking_key(keys: list[str], seen: set[str], raw: Any) -> None:
    if raw is None:
        return
    text = str(raw).strip()
    if text and text not in seen:
        seen.add(text)
        keys.append(text)


def _collect_from_mapping(mapping: dict[str, Any], keys: list[str], seen: set[str]) -> None:
    bid = extract_redcliffe_booking_id(mapping)
    if bid:
        _add_booking_key(keys, seen, bid)
    for key in ("booking_id", "order_id", "client_refid", "client_ref_id"):
        _add_booking_key(keys, seen, mapping.get(key))
    reference = mapping.get("reference_data")
    if reference is not None and str(reference).strip():
        _add_booking_key(keys, seen, reference)


def extract_booking_lookup_keys(body: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    _collect_from_mapping(body, keys, seen)

    data = body.get("data")
    if isinstance(data, dict):
        _collect_from_mapping(data, keys, seen)
        inner = data.get("data")
        if isinstance(inner, dict):
            _collect_from_mapping(inner, keys, seen)
            sample_status = inner.get("booking_sample_status")
            if isinstance(sample_status, dict):
                detail = sample_status.get("bookingDetail") or sample_status.get("booking_detail")
                if isinstance(detail, dict):
                    _collect_from_mapping(detail, keys, seen)

    return keys


def _parse_engagement_user_pair(text: str) -> tuple[int | None, int | None]:
    raw = (text or "").strip()
    if not raw or ":" not in raw:
        return None, None
    left, right = raw.split(":", 1)
    try:
        return int(left.strip()), int(right.strip())
    except ValueError:
        return None, None


def extract_reference_context(body: dict[str, Any]) -> tuple[int | None, int | None]:
    candidates: list[str] = []
    for block in (body, body.get("data") if isinstance(body.get("data"), dict) else None):
        if not isinstance(block, dict):
            continue
        for key in ("reference_data", "client_refid", "client_ref_id"):
            value = block.get(key)
            if value is not None and str(value).strip():
                candidates.append(str(value).strip())

    for candidate in candidates:
        engagement_id, user_id = _parse_engagement_user_pair(candidate)
        if engagement_id is not None and user_id is not None:
            return engagement_id, user_id
    return None, None


def build_sync_log_request_payload(*, body: dict[str, Any]) -> dict[str, Any]:
    webhook_type = extract_webhook_type(body)
    return {
        "direction": "inbound",
        "api_name": "redcliffe_inbound_webhook",
        "webhook_type": webhook_type,
        "body": body,
    }


async def resolve_webhook_engagement_context(
    db: AsyncSession,
    body: dict[str, Any],
) -> tuple[int | None, int | None]:
    """Best-effort engagement_id and user_id from PBB or reference_data."""
    blood_repo = BloodBookingsRepository()
    engagement_id: int | None = None
    user_id: int | None = None

    for booking_key in extract_booking_lookup_keys(body):
        row = await blood_repo.get_by_booking_id(db, booking_id=booking_key)
        if row is None:
            continue
        result = await db.execute(
            select(EngagementParticipant).where(
                EngagementParticipant.engagement_participant_id == row.engagement_participant_id
            )
        )
        participant = result.scalar_one_or_none()
        if participant is not None:
            return int(participant.engagement_id), int(participant.user_id)

    ref_engagement, ref_user = extract_reference_context(body)
    if ref_user is not None:
        exists = await db.execute(select(User.user_id).where(User.user_id == ref_user).limit(1))
        if exists.scalar_one_or_none() is not None:
            user_id = ref_user
            engagement_id = ref_engagement

    return engagement_id, user_id