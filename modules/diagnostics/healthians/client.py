"""HTTP client for the Healthians Bridge API."""

from __future__ import annotations

import json
import logging
import time

import httpx

from core.config import settings
from modules.diagnostics.healthians.checksum import generate_checksum

logger = logging.getLogger(__name__)

_cached_token: str | None = None
_cached_token_at: float = 0.0
_TOKEN_TTL_SECONDS = 4 * 60  # Healthians tokens are short-lived; refresh before expiry.

_cached_active_zipcodes: set[str] | None = None
_cached_active_zipcodes_at: float = 0.0
_ACTIVE_ZIPCODES_TTL_SECONDS = 6 * 60 * 60


def clear_access_token_cache() -> None:
    """Drop the in-process Healthians token cache (e.g. after auth failures)."""
    global _cached_token, _cached_token_at
    _cached_token = None
    _cached_token_at = 0.0


def clear_active_zipcodes_cache() -> None:
    """Drop the in-process active zipcodes cache."""
    global _cached_active_zipcodes, _cached_active_zipcodes_at
    _cached_active_zipcodes = None
    _cached_active_zipcodes_at = 0.0


def _parse_active_zipcodes_payload(data: dict) -> set[str]:
    zips: set[str] = set()
    for key, value in data.items():
        if key == "code":
            continue
        if not isinstance(value, dict):
            continue
        raw = value.get("zipcode")
        if raw is None:
            continue
        text = str(raw).strip()
        if text:
            zips.add(text)
    return zips


async def get_active_zipcodes(access_token: str) -> set[str]:
    """Fetch Healthians active serviceable zipcodes (cached in-process)."""
    global _cached_active_zipcodes, _cached_active_zipcodes_at

    if _cached_active_zipcodes is not None and (
        time.monotonic() - _cached_active_zipcodes_at
    ) < _ACTIVE_ZIPCODES_TTL_SECONDS:
        return _cached_active_zipcodes

    url = f"{settings.HEALTHIANS_BASE_URL}/getActiveZipcodes"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"Healthians getActiveZipcodes unexpected response: {data!r}")

    zips = _parse_active_zipcodes_payload(data)
    _cached_active_zipcodes = zips
    _cached_active_zipcodes_at = time.monotonic()
    return zips


async def get_access_token() -> str:
    """Authenticate with Healthians and return an access token (cached in-process)."""
    global _cached_token, _cached_token_at

    if _cached_token and (time.monotonic() - _cached_token_at) < _TOKEN_TTL_SECONDS:
        return _cached_token

    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/getAccessToken"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            url,
            auth=(settings.HEALTHIANS_API_KEY, settings.HEALTHIANS_SECRET_KEY),
        )
        if resp.status_code == 403:
            logger.error(
                "Healthians returned 403 Forbidden for %s – "
                "the server IP may be blocked by their CloudFront/WAF. "
                "Contact Healthians to whitelist this IP. "
                "Response body: %s",
                url,
                resp.text[:300],
            )
            raise RuntimeError(
                "Healthians blocked the request (403 Forbidden). "
                "The server IP is likely not whitelisted in their WAF/CDN. "
                "Contact Healthians to whitelist your server IP."
            )
        resp.raise_for_status()
        data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"Healthians auth failed: {data}")
    _cached_token = data["access_token"]
    _cached_token_at = time.monotonic()
    return _cached_token


async def get_booking_digital_value(access_token: str, booking_id: str) -> dict:
    """Fetch digital blood report values for a Healthians booking."""
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{settings.HEALTHIANS_BASE_URL}/toast4health/getBookingDigitalValue",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"booking_id": str(booking_id)},
        )
        resp.raise_for_status()
        data = resp.json()
    if not data.get("status"):
        raise RuntimeError(f"Healthians getBookingDigitalValue failed: {data}")
    return data


async def get_booking_report(access_token: str, booking_id: str) -> dict:
    """Fetch signed PDF report URLs for a Healthians booking."""
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{settings.HEALTHIANS_BASE_URL}/toast4health/getBookingReport",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"booking_id": str(booking_id)},
        )
        resp.raise_for_status()
        data = resp.json()
    if not data.get("status"):
        raise RuntimeError(f"Healthians getBookingReport failed: {data}")
    return data


_cached_product_details: dict[tuple[str, int], tuple[float, dict]] = {}
_PRODUCT_DETAILS_TTL_SECONDS = 15 * 60


def clear_product_details_cache() -> None:
    """Drop the in-process getProductDetails cache."""
    _cached_product_details.clear()


async def get_product_details(access_token: str, deal_type_id: int, *, deal_type: str = "package") -> dict:
    """Fetch product details including constituents (short TTL in-process cache)."""
    cache_key = (str(deal_type or "package").strip().lower(), int(deal_type_id))
    cached = _cached_product_details.get(cache_key)
    if cached is not None:
        cached_at, payload = cached
        if (time.monotonic() - cached_at) < _PRODUCT_DETAILS_TTL_SECONDS:
            return payload

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"{settings.HEALTHIANS_BASE_URL}/toast4health/getProductDetails",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"deal_type": deal_type, "deal_type_id": deal_type_id},
        )
        resp.raise_for_status()
        data = resp.json()
    if not data.get("status"):
        raise RuntimeError(f"Healthians product details failed: {data}")
    product = data["data"]
    _cached_product_details[cache_key] = (time.monotonic(), product)
    return product


async def check_serviceability_by_location_v2(
    access_token: str,
    *,
    lat: str,
    long: str,
    zipcode: str,
    is_ppmc_booking: int = 0,
) -> dict:
    """Check whether a location is serviceable for Healthians home collection."""
    payload = {
        "lat": lat,
        "long": long,
        "zipcode": zipcode,
        "is_ppmc_booking": is_ppmc_booking,
    }
    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/checkServiceabilityByLocation_v2"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def get_slots_by_location(
    access_token: str,
    payload: dict,
) -> dict:
    """Fetch available slots by location from Healthians."""
    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/getSlotsByLocation"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def freeze_slot_v1(
    access_token: str,
    *,
    slot_id: str,
    vendor_billing_user_id: str,
) -> dict:
    """Freeze (lock) a slot on Healthians."""
    payload = {
        "slot_id": slot_id,
        "vendor_billing_user_id": vendor_billing_user_id,
    }
    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/freezeSlot_v1"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def create_booking_v3(
    access_token: str,
    payload: dict,
    *,
    checksum_key: str,
) -> dict:
    """Create a Healthians booking with HMAC checksum header."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    checksum = generate_checksum(body, checksum_key)
    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/createBooking_v3"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Checksum": checksum,
                "Content-Type": "application/json",
            },
            content=body.encode("utf-8"),
        )
        resp.raise_for_status()
        return resp.json()


async def cancel_booking(
    access_token: str,
    *,
    booking_id: str,
    vendor_billing_user_id: str,
    vendor_customer_id: str,
    remarks: str,
) -> dict:
    """Cancel a Healthians booking."""
    payload = {
        "booking_id": booking_id,
        "vendor_billing_user_id": vendor_billing_user_id,
        "vendor_customer_id": vendor_customer_id,
        "remarks": remarks,
    }
    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/cancelBooking"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def reschedule_booking_by_customer_v1(
    access_token: str,
    payload: dict,
    *,
    checksum_key: str,
) -> dict:
    """Reschedule a Healthians booking to a new slot (customer-initiated)."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    checksum = generate_checksum(body, checksum_key)
    url = f"{settings.HEALTHIANS_BASE_URL}/toast4health/rescheduleBookingByCustomer_v1"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "X-Checksum": checksum,
                "Content-Type": "application/json",
            },
            content=body.encode("utf-8"),
        )
        resp.raise_for_status()
        return resp.json()
