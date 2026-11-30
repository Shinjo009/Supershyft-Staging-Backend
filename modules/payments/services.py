"""Payments business logic: bookings, Razorpay orders, verify, failures, status."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core.config import settings
from modules.diagnostics.models import DiagnosticPackage
from modules.experts.models import Expert
from modules.payments.models import Booking, Order, OrderBooking, Payment
from modules.payments.razorpay_client import get_razorpay_client
from modules.users.models import User

logger = logging.getLogger(__name__)


def rupees_from_paise(amount_paise: int) -> float:
    """UI display only — never persist derived rupees."""
    return round(amount_paise / 100.0, 2)


def _price_to_paise(price: Decimal | float | int | None) -> int:
    if price is None:
        raise ValueError("Price is missing")
    d = price if isinstance(price, Decimal) else Decimal(str(price))
    return int((d * 100).to_integral_value())


def _verify_razorpay_signature(*, order_id: str, payment_id: str, signature: str) -> bool:
    message = f"{order_id}|{payment_id}"
    generated = hmac.new(
        key=settings.RAZORPAY_KEY_SECRET.encode(),
        msg=message.encode(),
        digestmod=hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(generated, signature)


def _create_razorpay_order_sync(*, amount_paise: int, receipt: str) -> dict[str, Any]:
    client = get_razorpay_client()
    return client.order.create(
        {
            "amount": amount_paise,
            "currency": "INR",
            "receipt": receipt,
        }
    )


async def _booking_ids_for_order(db: AsyncSession, order_row: Order) -> list[int]:
    ob_result = await db.execute(
        select(OrderBooking.booking_id).where(OrderBooking.order_id == order_row.order_id)
    )
    ids = {row[0] for row in ob_result.all()}
    ids.add(order_row.booking_id)
    return sorted(ids)


@dataclass(frozen=True)
class FulfillmentResult:
    booking_id: int
    engagement_id: int
    engagement_participant_id: int
    booking_type: str
    status: str = "completed"


def _fulfillment_already_done(meta: dict | None) -> bool:
    return (meta or {}).get("fulfillment", {}).get("status") == "completed"


def _fulfillment_from_metadata(booking: Booking) -> FulfillmentResult | None:
    meta = booking.metadata_ or {}
    fulfillment = meta.get("fulfillment") or {}
    if fulfillment.get("status") != "completed":
        return None
    engagement_id = fulfillment.get("engagement_id")
    participant_id = fulfillment.get("engagement_participant_id")
    booking_type = (fulfillment.get("booking_type") or booking.booking_type or "").strip()
    if engagement_id is None or participant_id is None or not booking_type:
        return None
    return FulfillmentResult(
        booking_id=int(booking.booking_id),
        engagement_id=int(engagement_id),
        engagement_participant_id=int(participant_id),
        booking_type=booking_type,
    )


def _persist_fulfillment_metadata(booking: Booking, result: FulfillmentResult) -> None:
    meta = dict(booking.metadata_ or {})
    meta["fulfillment"] = {
        "status": result.status,
        "engagement_id": result.engagement_id,
        "engagement_participant_id": result.engagement_participant_id,
        "booking_type": result.booking_type,
    }
    booking.metadata_ = meta


async def _user_may_access_order(
    db: AsyncSession,
    *,
    order: Order,
    authenticated_user_id: int,
) -> bool:
    """Return True when the authenticated user may act on the payer's order."""
    payer_user_id = order.user_id
    if payer_user_id == authenticated_user_id:
        return True

    payer_result = await db.execute(select(User).where(User.user_id == payer_user_id))
    payer_user = payer_result.scalar_one_or_none()
    if payer_user is None:
        return False

    auth_result = await db.execute(select(User).where(User.user_id == authenticated_user_id))
    auth_user = auth_result.scalar_one_or_none()
    if auth_user is None:
        return False

    return (
        payer_user.parent_id == authenticated_user_id
        or auth_user.parent_id == payer_user_id
    )


async def _same_order_has_typed_booking(
    db: AsyncSession,
    *,
    order_id: int,
    exclude_booking_id: int,
) -> bool:
    booking_ids_result = await db.execute(
        select(OrderBooking.booking_id).where(OrderBooking.order_id == order_id)
    )
    booking_ids = {row[0] for row in booking_ids_result.all()}
    order_row = await db.execute(select(Order).where(Order.order_id == order_id))
    order = order_row.scalar_one_or_none()
    if order is not None:
        booking_ids.add(order.booking_id)

    if not booking_ids:
        return False

    typed_result = await db.execute(
        select(Booking.booking_id)
        .where(Booking.booking_id.in_(booking_ids))
        .where(Booking.booking_id != exclude_booking_id)
        .where(Booking.booking_type.isnot(None))
        .where(Booking.booking_type != "")
        .limit(1)
    )
    return typed_result.scalar_one_or_none() is not None


async def _resolve_line_pricing(
    db: AsyncSession, *, entity_type: str, entity_id: int
) -> tuple[int, str] | dict[str, Any]:
    if entity_type == "diagnostic_package":
        pkg_result = await db.execute(
            select(DiagnosticPackage).where(
                DiagnosticPackage.diagnostic_package_id == entity_id,
                DiagnosticPackage.status == "active",
            )
        )
        package = pkg_result.scalar_one_or_none()
        if package is None:
            return {"_error": (400, "Diagnostic package not found or not active")}
        rupee_price = package.price if package.price is not None else package.original_price
        if rupee_price is None:
            return {
                "_error": (
                    400,
                    "Diagnostic package has no price (set price or original_price in the database)",
                ),
            }
        return (_price_to_paise(rupee_price), package.package_name or "")
    if entity_type == "expert":
        expert_result = await db.execute(
            select(Expert).where(Expert.expert_id == entity_id)
        )
        expert = expert_result.scalar_one_or_none()
        if expert is None:
            return {"_error": (400, "Expert not found")}
        if (expert.status or "").strip().lower() != "active":
            return {"_error": (400, "Expert is not active")}
        fee = expert.appointment_fee_paise
        if fee is None or int(fee) <= 0:
            return {"_error": (400, "Expert has no appointment fee configured")}
        name = (expert.specialization or "").strip() or f"Expert {entity_id}"
        return (int(fee), name)
    return {"_error": (400, f"Unsupported entity_type: {entity_type}")}


# (order_id, booking_id) pairs: Razorpay order row + junction (multi-line) + legacy single booking
_booking_order_link = (
    union_all(
        select(Order.order_id.label("oid"), Order.booking_id.label("bid")),
        select(OrderBooking.order_id.label("oid"), OrderBooking.booking_id.label("bid")),
    )
).subquery("bol")


class PaymentsService:
    async def create_order(
        self,
        db: AsyncSession,
        *,
        payer_user_id: int,
        items: list[tuple[int, str, int]],
        authenticated_user_id: int,
        booking_type: str | None = None,
        metadata_by_user: dict[int, dict] | None = None,
        discount_code: str | None = None,
        discount_context: dict | None = None,
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        try:
            payer_result = await db.execute(select(User).where(User.user_id == payer_user_id))
            payer_user = payer_result.scalar_one_or_none()
            if payer_user is None:
                return {"_error": (400, "User not found")}

            is_self = payer_user_id == authenticated_user_id
            is_family = (
                payer_user.parent_id == authenticated_user_id
                or (payer_user.parent_id is None and False)
            )
            if not is_self:
                auth_result = await db.execute(select(User).where(User.user_id == authenticated_user_id))
                auth_user = auth_result.scalar_one_or_none()
                is_family = (
                    (payer_user.parent_id == authenticated_user_id)
                    or (auth_user is not None and auth_user.parent_id == payer_user_id)
                )
            if not is_self and not is_family:
                return {"_error": (403, "Not authorized to create orders for this user")}

            # ── Idempotency: reuse an order from THIS session only ──
            # Only reuse orders that:
            #   1. Have status = "created"   (never attempted — not failed/dismissed)
            #   2. Were created within the last 10 minutes  (same user session)
            # This prevents stale orders from old sessions being permanently recycled,
            # while still deduplicating the rapid bio-ai → payments/create-order
            # double-call that SapnaShyft makes within milliseconds.
            requested_lines = frozenset(
                (uid, etype.strip(), eid) for uid, etype, eid in items
            )
            session_cutoff = datetime.now(timezone.utc) - timedelta(minutes=10)
            fresh_orders_result = await db.execute(
                select(Order)
                .where(
                    Order.user_id == payer_user_id,
                    Order.status == "created",          # never attempted
                    Order.created_at >= session_cutoff,  # within this session
                )
                .order_by(Order.order_id.desc())
                .limit(5)
            )
            fresh_orders = list(fresh_orders_result.scalars().all())

            for existing_order in fresh_orders:
                linked_booking_ids = await _booking_ids_for_order(db, existing_order)
                linked_bookings_result = await db.execute(
                    select(Booking).where(Booking.booking_id.in_(linked_booking_ids))
                )
                linked_bookings = list(linked_bookings_result.scalars().all())

                # Only reuse if every booking is still pending.
                if not all(b.status == "pending" for b in linked_bookings):
                    continue

                # Exact match on (user_id, entity_type, entity_id) set.
                existing_lines = frozenset(
                    (b.user_id, (b.entity_type or "").strip(), b.entity_id)
                    for b in linked_bookings
                )
                if existing_lines == requested_lines and not discount_code:
                    logger.info(
                        "create_order: reusing order_id=%s (razorpay=%s) "
                        "for payer_user_id=%s — same session, same items",
                        existing_order.order_id,
                        existing_order.razorpay_order_id,
                        payer_user_id,
                    )
                    sorted_ids = sorted(b.booking_id for b in linked_bookings)
                    return {
                        "success": True,
                        "booking_ids": sorted_ids,
                        "booking_id": sorted_ids[0],
                        "razorpay_order_id": existing_order.razorpay_order_id,
                        "amount_paise": existing_order.amount_paise,
                        "amount_rupees": rupees_from_paise(existing_order.amount_paise),
                        "currency": existing_order.currency or "INR",
                        "key_id": settings.RAZORPAY_KEY_ID,
                    }
            # ── No reusable session order — create fresh bookings + Razorpay order ──

            bookings_created: list[Booking] = []
            total_paise = 0
            line_paise_list: list[int] = []

            for member_user_id, entity_type, entity_id in items:
                member_result = await db.execute(select(User).where(User.user_id == member_user_id))
                if member_result.scalar_one_or_none() is None:
                    await db.rollback()
                    return {"_error": (400, f"User not found for line (user_id={member_user_id})")}

                if (entity_type or "").strip() == "diagnostic_package":
                    pkg_result = await db.execute(
                        select(DiagnosticPackage).where(
                            DiagnosticPackage.diagnostic_package_id == entity_id,
                        )
                    )
                    pkg_row = pkg_result.scalar_one_or_none()
                    if pkg_row is not None:
                        from modules.diagnostics.package_access import assert_custom_package_bookable

                        try:
                            await assert_custom_package_bookable(
                                db,
                                pkg_row,
                                caller_user_id=authenticated_user_id,
                                member_user_id=member_user_id,
                            )
                        except Exception as exc:
                            from core.exceptions import AppError

                            if isinstance(exc, AppError):
                                await db.rollback()
                                return {"_error": (exc.status_code, exc.message)}
                            raise

                resolved = await _resolve_line_pricing(db, entity_type=entity_type, entity_id=entity_id)
                if isinstance(resolved, dict) and resolved.get("_error"):
                    await db.rollback()
                    return resolved
                assert isinstance(resolved, tuple)
                line_paise, entity_name = resolved
                total_paise += line_paise
                line_paise_list.append(line_paise)

                member_meta = (metadata_by_user or {}).get(member_user_id)
                booking = Booking(
                    user_id=member_user_id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    entity_name=entity_name,
                    booking_type=booking_type,
                    metadata_=member_meta,
                    amount_paise=line_paise,
                    currency="INR",
                    status="pending",
                )
                db.add(booking)
                await db.flush()
                bookings_created.append(booking)

            if not bookings_created:
                await db.rollback()
                return {"_error": (400, "No booking lines")}

            discount_meta: dict[str, Any] = {}
            charge_paise = total_paise
            eval_result = None
            if discount_code:
                from modules.discounts.schemas import CartLine, CheckoutContext
                from modules.discounts.service import DiscountService
                from modules.discounts import abuse as discount_abuse

                try:
                    await discount_abuse.assert_not_locked(
                        db, user_id=payer_user_id, client_ip=client_ip
                    )
                    await discount_abuse.assert_discounted_create_cap(
                        db, user_id=payer_user_id, client_ip=client_ip
                    )
                except discount_abuse.AbuseError as exc:
                    await db.rollback()
                    return {"_error": (exc.status_code, exc.message)}

                ctx_data = discount_context or {}
                context = CheckoutContext(
                    organization_id=ctx_data.get("organization_id"),
                    camp_no=str(ctx_data["camp_no"]) if ctx_data.get("camp_no") is not None else None,
                    engagement_id=ctx_data.get("engagement_id"),
                    city=ctx_data.get("city"),
                )
                cart_items = [
                    CartLine(
                        user_id=uid,
                        entity_type=etype,
                        entity_id=eid,
                        amount_paise=line_paise_list[idx],
                    )
                    for idx, (uid, etype, eid) in enumerate(items)
                ]
                discount_service = DiscountService()
                eval_result = await discount_service.engine.evaluate(
                    db,
                    code=discount_code,
                    user_id=payer_user_id,
                    items=cart_items,
                    context=context,
                    lock_code=True,
                )
                if not eval_result.ok:
                    await discount_abuse.record_attempt(
                        db,
                        user_id=payer_user_id,
                        client_ip=client_ip,
                        code_submitted=discount_code,
                        outcome=discount_abuse.map_engine_outcome(False, eval_result.reason),
                        endpoint="/payments/create-order",
                        detail=eval_result.reason,
                    )
                    await db.rollback()
                    return {
                        "_error": (
                            400,
                            eval_result.public_message or "This code is not valid for this order",
                        )
                    }
                charge_paise = max(0, eval_result.final_paise)
                for i, line_idx in enumerate(eval_result.eligible_line_indexes):
                    if 0 <= line_idx < len(bookings_created):
                        off = (
                            eval_result.line_discounts_paise[i]
                            if i < len(eval_result.line_discounts_paise)
                            else 0
                        )
                        bookings_created[line_idx].amount_paise = max(
                            0, bookings_created[line_idx].amount_paise - off
                        )
                discount_meta = {
                    "discount_code": eval_result.code,
                    "discount_paise": eval_result.discount_paise,
                    "original_paise": eval_result.original_paise,
                }

            if charge_paise <= 0:
                await db.rollback()
                return {"_error": (400, "Order amount must be greater than zero")}

            anchor_booking_id = bookings_created[0].booking_id
            receipt = f"checkout_{anchor_booking_id}"

            try:
                rz_order = await asyncio.to_thread(
                    _create_razorpay_order_sync,
                    amount_paise=charge_paise,
                    receipt=receipt,
                )
            except Exception as exc:
                logger.exception("Razorpay order creation failed: %s", exc)
                await db.rollback()
                detail = str(exc).strip() or type(exc).__name__
                # Unique prefix so Postman can confirm this code path is hit.
                return {"_error": (502, f"Razorpay error: {detail}")}

            razorpay_order_id = rz_order.get("id")
            if not razorpay_order_id:
                await db.rollback()
                return {"_error": (502, "Razorpay error: missing order id")}

            order_row = Order(
                booking_id=anchor_booking_id,
                user_id=payer_user_id,
                razorpay_order_id=razorpay_order_id,
                amount_paise=charge_paise,
                currency="INR",
                status="created",
            )
            db.add(order_row)
            await db.flush()

            for b in bookings_created:
                db.add(OrderBooking(order_id=order_row.order_id, booking_id=b.booking_id))

            await db.flush()

            if discount_code and eval_result is not None and eval_result.discount_code_id:
                from modules.discounts.models import DiscountUsage
                from modules.discounts.repository import DiscountRepository
                from modules.discounts import abuse as discount_abuse
                from modules.discounts.schemas import CheckoutContext

                ctx_data = discount_context or {}
                repo = DiscountRepository()
                existing = await repo.find_open_reservation(
                    db, user_id=payer_user_id, discount_code_id=eval_result.discount_code_id
                )
                if existing is not None:
                    existing.status = "released"
                usage = DiscountUsage(
                    discount_code_id=eval_result.discount_code_id,
                    instance_id=eval_result.instance_id,
                    user_id=payer_user_id,
                    order_id=order_row.order_id,
                    booking_ids=[b.booking_id for b in bookings_created],
                    original_paise=eval_result.original_paise,
                    discount_paise=eval_result.discount_paise,
                    final_paise=eval_result.final_paise,
                    organization_id=ctx_data.get("organization_id"),
                    camp_no=str(ctx_data["camp_no"]) if ctx_data.get("camp_no") is not None else None,
                    engagement_id=ctx_data.get("engagement_id"),
                    status="reserved",
                )
                db.add(usage)
                await db.flush()
                await discount_abuse.record_attempt(
                    db,
                    user_id=payer_user_id,
                    client_ip=client_ip,
                    code_submitted=eval_result.code,
                    outcome="ok",
                    endpoint="/payments/create-order",
                )
                discount_meta["usage_id"] = usage.usage_id

            booking_ids = [b.booking_id for b in bookings_created]
            payload = {
                "success": True,
                "booking_ids": booking_ids,
                "booking_id": booking_ids[0],
                "razorpay_order_id": razorpay_order_id,
                "amount_paise": charge_paise,
                "amount_rupees": rupees_from_paise(charge_paise),
                "currency": "INR",
                "key_id": settings.RAZORPAY_KEY_ID,
            }
            if discount_meta:
                payload["discount"] = discount_meta
            return payload
        except Exception as exc:
            logger.exception("create_order failed: %s", exc)
            await db.rollback()
            return {"_error": (500, "Internal server error")}


    async def verify_payment(
        self,
        db: AsyncSession,
        *,
        razorpay_payment_id: str,
        razorpay_order_id: str,
        razorpay_signature: str,
        authenticated_user_id: int,
        skip_fulfillment: bool = False,
    ) -> dict[str, Any]:
        try:
            if not _verify_razorpay_signature(
                order_id=razorpay_order_id,
                payment_id=razorpay_payment_id,
                signature=razorpay_signature,
            ):
                return {"_signature_invalid": True}

            order_result = await db.execute(
                select(Order).where(Order.razorpay_order_id == razorpay_order_id)
            )
            order_row = order_result.scalar_one_or_none()
            if order_row is None:
                return {"_error": (404, "Order not found")}

            if not await _user_may_access_order(
                db, order=order_row, authenticated_user_id=authenticated_user_id
            ):
                return {"_error": (403, "Not authorized to verify payment for this order")}

            booking_ids = await _booking_ids_for_order(db, order_row)
            bookings_result = await db.execute(
                select(Booking).where(Booking.booking_id.in_(booking_ids))
            )
            bookings = list(bookings_result.scalars().all())
            if len(bookings) != len(booking_ids):
                return {"_error": (404, "Booking not found")}

            if order_row.status == "paid":
                pay_result = await db.execute(
                    select(Payment)
                    .where(
                        Payment.order_id == order_row.order_id,
                        Payment.status == "success",
                    )
                    .order_by(Payment.payment_id.desc())
                    .limit(1)
                )
                existing = pay_result.scalar_one_or_none()
                if existing is not None:
                    fulfillment = []
                    if not skip_fulfillment:
                        fulfillment = [
                            asdict(item)
                            for b in bookings
                            if (item := _fulfillment_from_metadata(b)) is not None
                        ]
                    return {
                        "success": True,
                        "message": "Payment verified. Booking confirmed.",
                        "booking_ids": booking_ids,
                        "booking_id": booking_ids[0] if booking_ids else order_row.booking_id,
                        "payment_id": existing.razorpay_payment_id or razorpay_payment_id,
                        "fulfillment": fulfillment,
                        "bookings": bookings,
                    }
                return {"_error": (422, "Order marked paid but no payment record")}

            for b in bookings:
                if b.status != "pending":
                    return {
                        "_error": (
                            422,
                            "One or more bookings are not pending; cannot complete payment",
                        ),
                    }

            now = datetime.now(timezone.utc)
            payment_row = Payment(
                order_id=order_row.order_id,
                booking_id=order_row.booking_id,
                user_id=order_row.user_id,
                razorpay_payment_id=razorpay_payment_id,
                razorpay_order_id=razorpay_order_id,
                razorpay_signature=razorpay_signature,
                amount_paise=order_row.amount_paise,
                currency=order_row.currency or "INR",
                status="success",
                payment_method=None,
                signature_verified=True,
                failure_reason=None,
                paid_at=now,
            )
            db.add(payment_row)

            order_row.status = "paid"
            order_row.updated_at = now

            for booking in bookings:
                booking.status = "confirmed"
                booking.updated_at = now
                if booking.entity_type == "diagnostic_package":
                    await db.execute(
                        update(DiagnosticPackage)
                        .where(DiagnosticPackage.diagnostic_package_id == booking.entity_id)
                        .values(bookings_count=DiagnosticPackage.bookings_count + 1)
                    )

            await db.flush()

            try:
                from modules.discounts.service import DiscountService

                await DiscountService().commit_for_order(db, order_row.order_id)
            except Exception:
                logger.exception("discount commit_for_order failed order_id=%s", order_row.order_id)

            fulfillment_results: list[FulfillmentResult] = []
            if not skip_fulfillment:
                fulfillment_results = await self._run_post_payment_fulfillment(
                    db,
                    bookings=bookings,
                    order_id=order_row.order_id,
                    booked_by_user_id=authenticated_user_id,
                )
                await db.flush()

            sorted_ids = sorted(booking_ids)
            if not skip_fulfillment:
                from modules.notifications.payment_emit_context import (
                    try_emit_payments_completed_after_verify,
                )

                await try_emit_payments_completed_after_verify(
                    db,
                    razorpay_order_id=razorpay_order_id,
                    payer_user_id=authenticated_user_id,
                    bookings=bookings,
                    razorpay_payment_id=razorpay_payment_id,
                )
            return {
                "success": True,
                "message": "Payment verified. Booking confirmed.",
                "booking_ids": sorted_ids,
                "booking_id": sorted_ids[0],
                "payment_id": razorpay_payment_id,
                "fulfillment": [asdict(item) for item in fulfillment_results],
                "bookings": bookings,
            }
        except ValueError as exc:
            logger.warning("verify_payment validation failed: %s", exc)
            await db.rollback()
            return {"_error": (422, str(exc))}
        except Exception as exc:
            logger.exception("verify_payment failed: %s", exc)
            await db.rollback()
            return {"_error": (500, "Internal server error")}

    async def record_failure(
        self,
        db: AsyncSession,
        *,
        razorpay_order_id: str,
        failure_reason: str | None,
        authenticated_user_id: int,
    ) -> dict[str, Any]:
        try:
            order_result = await db.execute(
                select(Order).where(Order.razorpay_order_id == razorpay_order_id)
            )
            order_row = order_result.scalar_one_or_none()
            if order_row is None:
                return {"_error": (404, "Order not found")}

            if not await _user_may_access_order(
                db, order=order_row, authenticated_user_id=authenticated_user_id
            ):
                return {"_error": (403, "Not authorized to record failure for this order")}

            reason = failure_reason if failure_reason and failure_reason.strip() else "Unknown"

            payment_row = Payment(
                order_id=order_row.order_id,
                booking_id=order_row.booking_id,
                user_id=order_row.user_id,
                razorpay_payment_id=None,
                razorpay_order_id=razorpay_order_id,
                razorpay_signature=None,
                amount_paise=order_row.amount_paise,
                currency=order_row.currency or "INR",
                status="failed",
                payment_method=None,
                signature_verified=False,
                failure_reason=reason,
                paid_at=None,
            )
            db.add(payment_row)

            order_row.status = "attempted"
            now_ts = datetime.now(timezone.utc)
            order_row.updated_at = now_ts

            # Mark all linked pending bookings as "failed" so the idempotency
            # check in create_order does NOT reuse them on the next attempt.
            # This ensures every new booking session after a failure creates a
            # fresh booking row (visible as Pending → Awaiting in the admin).
            failed_booking_ids = await _booking_ids_for_order(db, order_row)
            if failed_booking_ids:
                await db.execute(
                    update(Booking)
                    .where(Booking.booking_id.in_(failed_booking_ids))
                    .where(Booking.status == "pending")
                    .values(status="failed", updated_at=now_ts)
                )
                logger.info(
                    "record_failure: marked %d booking(s) as failed for order_id=%s",
                    len(failed_booking_ids),
                    order_row.order_id,
                )

            try:
                from modules.discounts.service import DiscountService

                await DiscountService().release_for_order(db, order_row.order_id)
            except Exception:
                logger.exception("discount release_for_order failed order_id=%s", order_row.order_id)

            try:
                from modules.bookings.service import release_consultation_checkout_on_payment_failure

                await release_consultation_checkout_on_payment_failure(db, failed_booking_ids)
            except Exception:
                logger.exception(
                    "release_consultation_checkout_on_payment_failure failed order_id=%s",
                    order_row.order_id,
                )

            await db.flush()

            return {
                "success": False,
                "message": "Payment failure recorded. You can retry.",
            }
        except Exception as exc:
            logger.exception("record_failure failed: %s", exc)
            await db.rollback()
            return {"_error": (500, "Internal server error")}

    async def _run_post_payment_fulfillment(
        self,
        db: AsyncSession,
        *,
        bookings: list[Booking],
        order_id: int,
        booked_by_user_id: int,
    ) -> list[FulfillmentResult]:
        """Execute post-payment fulfillment for bookings.

        When a booking has no booking_type (legacy /payments/create-order-only checkout),
        a companion booking with metadata may be used. Bookings on the same order that
        already have a typed sibling cannot use companion lookup.
        """
        from modules.users.dependencies import get_users_service

        users_service = get_users_service()
        results: list[FulfillmentResult] = []

        for booking in bookings:
            cached = _fulfillment_from_metadata(booking)
            if cached is not None:
                results.append(cached)
                continue

            bt = (booking.booking_type or "").strip()
            effective_booking = booking

            if not bt and booking.entity_type == "diagnostic_package":
                if await _same_order_has_typed_booking(
                    db, order_id=order_id, exclude_booking_id=booking.booking_id
                ):
                    raise ValueError(
                        f"Booking {booking.booking_id} is missing booking_type for fulfillment"
                    )

                companion_result = await db.execute(
                    select(Booking)
                    .where(
                        Booking.user_id == booking.user_id,
                        Booking.entity_type == "diagnostic_package",
                        Booking.entity_id == booking.entity_id,
                        Booking.booking_type.isnot(None),
                        Booking.booking_type != "",
                        Booking.booking_id != booking.booking_id,
                    )
                    .order_by(Booking.booking_id.desc())
                    .limit(1)
                )
                companion = companion_result.scalar_one_or_none()
                if companion is not None:
                    companion_meta = companion.metadata_ or {}
                    if companion_meta.get("blood_collection_date"):
                        resolved_bt = (companion.booking_type or "").strip()
                        logger.info(
                            "post_payment_fulfillment: booking_id=%s has no booking_type; "
                            "using companion booking_id=%s (bt=%r)",
                            booking.booking_id,
                            companion.booking_id,
                            resolved_bt,
                        )

                        class _BookingProxy:
                            """Proxy that overrides booking_type and metadata_ only."""

                            def __init__(self, base: Booking, booking_type: str, metadata_: dict) -> None:
                                self._base = base
                                self.booking_type = booking_type
                                self.metadata_ = metadata_

                            def __getattr__(self, name: str):  # type: ignore[override]
                                return getattr(self._base, name)

                        effective_booking = _BookingProxy(booking, resolved_bt, companion_meta)  # type: ignore[assignment]
                        bt = resolved_bt

            if not bt:
                meta = booking.metadata_ or {}
                if meta.get("engagement_id") is not None:
                    continue
                raise ValueError(
                    f"Booking {booking.booking_id} has no booking_type and no companion booking with metadata"
                )

            if bt == "bio_ai":
                onboard = await users_service.fulfill_bio_ai_booking(
                    db, booking=effective_booking, booked_by_user_id=booked_by_user_id
                )
                if onboard is None:
                    raise RuntimeError(f"Bio AI fulfillment failed for booking_id={booking.booking_id}")
                result = FulfillmentResult(
                    booking_id=int(booking.booking_id),
                    engagement_id=int(onboard.engagement_id),
                    engagement_participant_id=int(onboard.engagement_participant_id),
                    booking_type=bt,
                )
            elif bt == "blood_test":
                blood_result = await users_service.fulfill_blood_test_booking(
                    db, booking=effective_booking, booked_by_user_id=booked_by_user_id
                )
                if blood_result is None:
                    raise RuntimeError(f"Blood test fulfillment failed for booking_id={booking.booking_id}")
                result = FulfillmentResult(
                    booking_id=int(booking.booking_id),
                    engagement_id=int(blood_result["engagement_id"]),
                    engagement_participant_id=int(blood_result["engagement_participant_id"]),
                    booking_type=bt,
                )
            else:
                raise ValueError(f"Unknown booking_type={bt!r} for booking_id={booking.booking_id}")

            _persist_fulfillment_metadata(booking, result)
            results.append(result)

        return results

    async def get_booking_status(
        self,
        db: AsyncSession,
        *,
        booking_id: int,
        include_user_detail: bool = False,
        requesting_user_id: int | None = None,
        is_employee: bool = False,
    ) -> dict[str, Any] | None:
        booking_result = await db.execute(select(Booking).where(Booking.booking_id == booking_id))
        booking = booking_result.scalar_one_or_none()
        if booking is None:
            return None

        if not is_employee and requesting_user_id is not None:
            if booking.user_id != requesting_user_id:
                order_link_res = await db.execute(
                    select(_booking_order_link.c.oid).where(_booking_order_link.c.bid == booking_id).limit(1)
                )
                oid = order_link_res.scalar_one_or_none()
                is_payer = False
                if oid is not None:
                    order_res = await db.execute(select(Order).where(Order.order_id == oid))
                    order = order_res.scalar_one_or_none()
                    is_payer = order is not None and order.user_id == requesting_user_id
                if not is_payer:
                    return None

        order_ids_sq = select(_booking_order_link.c.oid).where(_booking_order_link.c.bid == booking_id)
        pay_result = await db.execute(
            select(Payment)
            .where(
                or_(
                    Payment.booking_id == booking_id,
                    Payment.order_id.in_(order_ids_sq),
                )
            )
            .order_by(Payment.payment_id.desc())
            .limit(1)
        )
        payment_row = pay_result.scalar_one_or_none()

        paid_at_str: str | None = None
        if payment_row and payment_row.paid_at is not None:
            ts = payment_row.paid_at
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            paid_at_str = ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        base: dict[str, Any] = {
            "booking_id": booking.booking_id,
            "entity_type": booking.entity_type,
            "entity_name": booking.entity_name,
            "amount_paise": booking.amount_paise,
            "amount_rupees": rupees_from_paise(booking.amount_paise),
            "currency": booking.currency or "INR",
            "booking_status": booking.status,
            "payment_status": payment_row.status if payment_row else None,
            "payment_method": payment_row.payment_method if payment_row else None,
            "razorpay_payment_id": payment_row.razorpay_payment_id if payment_row else None,
            "signature_verified": payment_row.signature_verified if payment_row else False,
            "paid_at": paid_at_str,
        }

        if include_user_detail:
            user_result = await db.execute(select(User).where(User.user_id == booking.user_id))
            user_row = user_result.scalar_one_or_none()
            user_name = (
                " ".join(x for x in [user_row.first_name, user_row.last_name] if x)
                if user_row
                else ""
            )
            booked_ts = booking.booked_at
            if booked_ts is not None and booked_ts.tzinfo is None:
                booked_ts = booked_ts.replace(tzinfo=timezone.utc)
            booked_at_str = booked_ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if booked_ts else ""
            base.update(
                {
                    "user_id": booking.user_id,
                    "user_name": user_name or "—",
                    "booked_at": booked_at_str,
                    "failure_reason": payment_row.failure_reason if payment_row else None,
                    "signature_verified": payment_row.signature_verified if payment_row else None,
                }
            )

            oid_res = await db.execute(
                select(_booking_order_link.c.oid)
                .where(_booking_order_link.c.bid == booking_id)
                .limit(1)
            )
            first_oid = oid_res.scalar_one_or_none()
            if first_oid is not None:
                o_res = await db.execute(select(Order).where(Order.order_id == first_oid))
                order_row = o_res.scalar_one_or_none()
                if order_row is not None:
                    sib_ids = await _booking_ids_for_order(db, order_row)
                    sib_bookings = await db.execute(
                        select(Booking).where(Booking.booking_id.in_(sib_ids))
                    )
                    sib_list = list(sib_bookings.scalars().all())
                    lines_out: list[dict[str, Any]] = []
                    for sb in sorted(sib_list, key=lambda x: x.booking_id):
                        u_r = await db.execute(select(User).where(User.user_id == sb.user_id))
                        u = u_r.scalar_one_or_none()
                        nm = (
                            " ".join(x for x in [u.first_name, u.last_name] if x)
                            if u
                            else ""
                        )
                        lines_out.append(
                            {
                                "booking_id": sb.booking_id,
                                "user_id": sb.user_id,
                                "user_name": nm or "—",
                                "entity_name": sb.entity_name,
                                "amount_paise": sb.amount_paise,
                                "amount_rupees": rupees_from_paise(sb.amount_paise),
                                "booking_status": sb.status,
                            }
                        )
                    ob_cnt = await db.execute(
                        select(func.count())
                        .select_from(OrderBooking)
                        .where(OrderBooking.order_id == order_row.order_id)
                    )
                    junction_count = int(ob_cnt.scalar_one() or 0)
                    line_count = junction_count if junction_count > 0 else 1
                    payer_res = await db.execute(
                        select(User).where(User.user_id == order_row.user_id)
                    )
                    payer_u = payer_res.scalar_one_or_none()
                    payer_nm = (
                        " ".join(x for x in [payer_u.first_name, payer_u.last_name] if x)
                        if payer_u
                        else ""
                    )
                    base["checkout"] = {
                        "order_id": order_row.order_id,
                        "razorpay_order_id": order_row.razorpay_order_id,
                        "order_amount_paise": order_row.amount_paise,
                        "order_amount_rupees": rupees_from_paise(order_row.amount_paise),
                        "checkout_line_count": line_count,
                        "payer_user_id": order_row.user_id,
                        "payer_user_name": payer_nm or "—",
                        "lines": lines_out,
                    }

        return base

    async def list_bookings_admin(
        self,
        db: AsyncSession,
        *,
        page: int,
        limit: int,
        search: str | None,
        status: str | None,
        sort_key: str,
        sort_dir: str,
    ) -> dict[str, Any]:
        member_user = aliased(User)
        payer_user = aliased(User)

        # Explicit FROM + correlate(Booking): otherwise SQLAlchemy strips bol FROM
        # inside JOIN ON scalar subqueries ("no FROM clauses due to auto-correlation").
        order_ids_for_booking_sq = (
            select(_booking_order_link.c.oid)
            .select_from(_booking_order_link)
            .where(_booking_order_link.c.bid == Booking.booking_id)
            .correlate(Booking)
            .scalar_subquery()
        )

        latest_payment_id_sq = (
            select(func.max(Payment.payment_id))
            .where(
                or_(
                    Payment.booking_id == Booking.booking_id,
                    Payment.order_id.in_(order_ids_for_booking_sq),
                )
            )
            .correlate(Booking)
            .scalar_subquery()
        )

        booking_primary_order_sq = (
            select(_booking_order_link.c.oid)
            .select_from(_booking_order_link)
            .where(_booking_order_link.c.bid == Booking.booking_id)
            .limit(1)
            .correlate(Booking)
            .scalar_subquery()
        )

        filters = []
        if status:
            filters.append(Booking.status == status)
        if search and search.strip():
            q = f"%{search.strip()}%"
            user_full = func.trim(
                func.concat(
                    func.coalesce(member_user.first_name, ""),
                    " ",
                    func.coalesce(member_user.last_name, ""),
                )
            )
            filters.append(or_(Booking.entity_name.ilike(q), user_full.ilike(q)))

        count_stmt = (
            select(func.count()).select_from(Booking).join(member_user, member_user.user_id == Booking.user_id)
        )
        if filters:
            count_stmt = count_stmt.where(*filters)
        total_result = await db.execute(count_stmt)
        total = int(total_result.scalar_one() or 0)

        order_fn = Booking.booking_id.desc() if sort_dir.lower() == "desc" else Booking.booking_id.asc()

        list_stmt = (
            select(Booking, member_user, Payment, Order, payer_user)
            .select_from(Booking)
            .join(member_user, member_user.user_id == Booking.user_id)
            .outerjoin(Order, Order.order_id == booking_primary_order_sq)
            .outerjoin(payer_user, payer_user.user_id == Order.user_id)
            .outerjoin(Payment, Payment.payment_id == latest_payment_id_sq)
        )
        if filters:
            list_stmt = list_stmt.where(*filters)
        list_stmt = list_stmt.order_by(order_fn).offset((page - 1) * limit).limit(limit)
        rows = await db.execute(list_stmt)
        row_tuples = rows.all()
        order_ids_needed = {
            order_row.order_id
            for (_, _, _, order_row, _) in row_tuples
            if order_row is not None
        }
        counts_map: dict[int, int] = {}
        if order_ids_needed:
            cnt_res = await db.execute(
                select(OrderBooking.order_id, func.count(OrderBooking.booking_id))
                .where(OrderBooking.order_id.in_(order_ids_needed))
                .group_by(OrderBooking.order_id)
            )
            for oid, c in cnt_res.all():
                counts_map[int(oid)] = int(c)

        items: list[dict[str, Any]] = []
        for booking, user_row, pay, order_row, payer_row in row_tuples:
            user_name = " ".join(x for x in [user_row.first_name, user_row.last_name] if x) or "—"
            payer_user_id: int | None = None
            payer_user_name: str | None = None
            if order_row is not None:
                payer_user_id = order_row.user_id
                if payer_row is not None:
                    payer_user_name = (
                        " ".join(x for x in [payer_row.first_name, payer_row.last_name] if x) or "—"
                    )
                else:
                    payer_user_name = "—"
            booked_ts = booking.booked_at
            if booked_ts is not None and booked_ts.tzinfo is None:
                booked_ts = booked_ts.replace(tzinfo=timezone.utc)
            booked_at_str = (
                booked_ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if booked_ts else ""
            )
            checkout_line_count: int | None = None
            order_id: int | None = None
            razorpay_order_id: str | None = None
            order_amount_paise: int | None = None
            if order_row is not None:
                order_id = order_row.order_id
                razorpay_order_id = order_row.razorpay_order_id
                order_amount_paise = order_row.amount_paise
                raw_c = counts_map.get(order_row.order_id, 0)
                checkout_line_count = raw_c if raw_c > 0 else 1

            items.append(
                {
                    "booking_id": booking.booking_id,
                    "user_id": booking.user_id,
                    "user_name": user_name,
                    "entity_type": booking.entity_type,
                    "entity_name": booking.entity_name,
                    "amount_paise": booking.amount_paise,
                    "currency": booking.currency or "INR",
                    "status": booking.status,
                    "payment_status": pay.status if pay else None,
                    "payment_method": pay.payment_method if pay else None,
                    "booked_at": booked_at_str,
                    "order_id": order_id,
                    "razorpay_order_id": razorpay_order_id,
                    "order_amount_paise": order_amount_paise,
                    "checkout_line_count": checkout_line_count,
                    "payer_user_id": payer_user_id,
                    "payer_user_name": payer_user_name,
                }
            )

        return {"items": items, "total": total}
