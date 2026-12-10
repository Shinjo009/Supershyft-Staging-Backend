"""Family-onboard gift card URL helpers for payments.completed WhatsApp headers."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.audit.cron_sync_logging import tracked_integration_call
from modules.bioai_report.client import BioAiReportsClient, extract_gift_card_url
from modules.bioai_report.pdf_registration import bioreport_gift_card_endpoint
from modules.notifications.onboarding_notify import detail_or_hyphen

if TYPE_CHECKING:
    from modules.users.models import User

logger = logging.getLogger(__name__)

GIFT_URL = "https://app.supershyft.com"
DEFAULT_GIFT_CARD_MESSAGE = "Wishing you joy and light."

OCCASION_BY_DISCOUNT_CODE: dict[str, str] = {
    "SUPERDIWALI": "diwali",
    "SUPERCHRISTMAS": "christmas",
}


def occasion_for_discount_code(discount_code: str | None) -> str | None:
    """Return bio-ai-reports ``occasion`` when the coupon maps to a gift card; else None."""
    normalized = (discount_code or "").strip().upper()
    if not normalized:
        return None
    return OCCASION_BY_DISCOUNT_CODE.get(normalized)


def _display_name(user: User) -> str:
    first = (getattr(user, "first_name", None) or "").strip()
    last = (getattr(user, "last_name", None) or "").strip()
    name = f"{first} {last}".strip()
    return name if name else "there"


def _format_relationship(relation: str | None) -> str:
    raw = (relation or "").strip().replace("_", " ")
    if not raw:
        return "-"
    return raw.title()


def _participant_details(
    *,
    booker: User,
    recipient: User,
    relationship: str | None,
    gift_url: str = GIFT_URL,
) -> dict[str, str]:
    return {
        "booker_name": detail_or_hyphen(_display_name(booker)),
        "booker_phone": detail_or_hyphen((getattr(booker, "phone", None) or "").strip()),
        "recipient_name": detail_or_hyphen(_display_name(recipient)),
        "relationship": detail_or_hyphen(_format_relationship(relationship)),
        "gift_url": gift_url,
    }


def _gift_card_message(booker_message: str | None) -> str:
    text = (booker_message or "").strip()
    return text if text else DEFAULT_GIFT_CARD_MESSAGE


def _gift_card_url_cache(db: AsyncSession) -> dict[str, str]:
    """Request/session-scoped cache so payments.completed emits share one bio-ai gift card."""
    cache = db.info.get("_family_gift_card_urls")
    if not isinstance(cache, dict):
        cache = {}
        db.info["_family_gift_card_urls"] = cache
    return cache


def _gift_card_cache_key(*, engagement_id: int, recipient_user_id: int) -> str:
    return f"{int(engagement_id)}:{int(recipient_user_id)}"


async def _resolve_receiver_gift_card_url(
    db: AsyncSession,
    *,
    booker: User,
    recipient: User,
    engagement_id: int,
    relationship: str | None,
    booker_message: str | None = None,
    discount_code: str | None = None,
    bio_ai_reports_client: BioAiReportsClient | None = None,
) -> str:
    """Resolve gift-card URL for occasion coupons; reuse within the same DB session.

    ``payments.completed`` WhatsApp bindings read ``gift.gift_card_url`` from emit
    context. Caching on ``db.info`` avoids duplicate bio-ai card creation per onboard.
    """
    eid = int(engagement_id)
    recipient_id = int(recipient.user_id)
    cache = _gift_card_url_cache(db)
    cache_key = _gift_card_cache_key(engagement_id=eid, recipient_user_id=recipient_id)
    cached = cache.get(cache_key)
    if cached:
        return cached

    occasion = occasion_for_discount_code(discount_code)
    if occasion is None:
        cache[cache_key] = GIFT_URL
        return GIFT_URL

    client = bio_ai_reports_client or BioAiReportsClient()
    payload = {
        "sender_name": _display_name(booker),
        "receiver_name": _display_name(recipient),
        "relation": _format_relationship(relationship),
        "message": _gift_card_message(booker_message),
        "occasion": occasion,
    }
    try:
        response = await tracked_integration_call(
            db,
            provider="bio_ai_reports",
            api_url=bioreport_gift_card_endpoint(),
            engagement_id=eid,
            user_id=recipient_id,
            request_payload=payload,
            operation=lambda: client.create_gift_card(payload),
            reraise=True,
        )
        if not isinstance(response, dict):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="bio-ai-reports returned an invalid response",
            )
        url = extract_gift_card_url(response)
        cache[cache_key] = url
        return url
    except AppError as exc:
        logger.warning(
            "Family onboard gift card URL fallback: booker=%s recipient=%s: %s",
            getattr(booker, "user_id", None),
            getattr(recipient, "user_id", None),
            exc,
        )
        cache[cache_key] = GIFT_URL
        return GIFT_URL
    except Exception as exc:
        logger.warning(
            "Family onboard gift card URL fallback: booker=%s recipient=%s: %s",
            getattr(booker, "user_id", None),
            getattr(recipient, "user_id", None),
            exc,
        )
        cache[cache_key] = GIFT_URL
        return GIFT_URL


__all__ = [
    "DEFAULT_GIFT_CARD_MESSAGE",
    "OCCASION_BY_DISCOUNT_CODE",
    "GIFT_URL",
    "occasion_for_discount_code",
    "_participant_details",
    "_resolve_receiver_gift_card_url",
]