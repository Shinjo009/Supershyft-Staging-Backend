"""Platform emergency and auto-booking-failed notification helpers."""

from __future__ import annotations

import hashlib
import logging
import re
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, AsyncIterator, Awaitable, Callable, TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings
from db.session import AsyncSessionLocal
from modules.engagements.models import Engagement, EngagementParticipant
from modules.notifications.engine import get_notification_engine
from modules.users.models import User

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_DEDUP_TTL = timedelta(minutes=10)
_AUTO_BOOKING_DEDUP: dict[str, datetime] = {}
_EMERGENCY_DEDUP: dict[str, datetime] = {}

_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[\w\-\.]+"),
    re.compile(r"(?i)(api[_-]?key\s*[=:]\s*)[\w\-]+"),
    re.compile(r"(?i)(token\s*[=:]\s*)[\w\-]+"),
    re.compile(r"(?i)(password\s*[=:]\s*)[^\s]+"),
)

_T = TypeVar("_T", bound=Callable[..., Any])


def settings_environment_label() -> str:
    env = (Settings.APP_ENVIRONMENT or "development").lower()
    if env == "production":
        return "production"
    if env in ("staging", "stage"):
        return "staging"
    return env


def _now_ist() -> datetime:
    return datetime.now(_IST)


def _ist_parts(dt: datetime | None = None) -> tuple[str, str, str]:
    when = dt or _now_ist()
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(_IST)
    return (
        when.isoformat(timespec="seconds"),
        when.strftime("%Y-%m-%d"),
        when.strftime("%H:%M"),
    )


def sanitize_error_message(message: str | None, *, max_len: int = 500) -> str:
    text = str(message or "").strip()
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1[redacted]", text)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text or ""


def format_traceback_summary(exc: BaseException | None, *, max_len: int = 800) -> str:
    if exc is None:
        return ""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    tail = frames[-3:] if len(frames) > 3 else frames
    lines = [f"{f.name} ({f.filename}:{f.lineno})" for f in tail]
    summary = " | ".join(lines)
    if len(summary) > max_len:
        return summary[: max_len - 3] + "..."
    return summary


def _empty_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() == "none" else text


def _dedupe_key(
    *,
    event_code: str,
    source: str,
    engagement_id: int | None,
    fingerprint: str,
    store: dict[str, datetime],
) -> bool:
    """Return True if this emit should proceed; False if suppressed."""
    key = f"{event_code}|{source}|{engagement_id or 0}|{fingerprint}"
    now = datetime.now(timezone.utc)
    expired = [k for k, t in store.items() if now - t > _DEDUP_TTL]
    for k in expired:
        store.pop(k, None)
    if key in store:
        logger.info("Notification dedupe suppressed event=%s source=%s", event_code, source)
        return False
    store[key] = now
    return True


def _error_fingerprint(message: str, exc: BaseException | None) -> str:
    base = sanitize_error_message(message, max_len=200)
    if exc:
        base = f"{type(exc).__name__}:{base}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]


def _participant_block(user: User | None) -> dict[str, str]:
    if user is None:
        return {
            "user_id": "",
            "name": "",
            "first_name": "",
            "last_name": "",
            "phone": "",
            "email": "",
        }
    first = _empty_str(user.first_name)
    last = _empty_str(user.last_name)
    name = f"{first} {last}".strip()
    return {
        "user_id": _empty_str(user.user_id),
        "name": name,
        "first_name": first,
        "last_name": last,
        "phone": _empty_str(user.phone),
        "email": _empty_str(user.email),
    }


def _engagement_block(engagement: Engagement | None) -> dict[str, str]:
    if engagement is None:
        return {
            "engagement_id": "",
            "engagement_code": "",
            "engagement_name": "",
            "engagement_type": "",
        }
    return {
        "engagement_id": _empty_str(engagement.engagement_id),
        "engagement_code": _empty_str(engagement.engagement_code),
        "engagement_name": _empty_str(engagement.engagement_name),
        "engagement_type": _empty_str(engagement.engagement_type),
    }


async def _safe_emit(
    *,
    event_code: str,
    context: dict[str, Any],
    engagement_id: int | None,
    db: AsyncSession | None,
) -> None:
    async def _run(session: AsyncSession) -> None:
        await get_notification_engine().emit(
            session,
            event_code=event_code,
            context=context,
            engagement_id=engagement_id,
        )
        await session.commit()

    try:
        if db is not None:
            try:
                await _run(db)
                return
            except Exception:
                await db.rollback()
        async with AsyncSessionLocal() as fresh:
            await _run(fresh)
    except Exception:
        logger.exception("Failed to emit notification event=%s", event_code)


async def raise_emergency(
    *,
    title: str,
    source: str,
    summary: str,
    severity: str = "high",
    exc: BaseException | None = None,
    engagement_id: int | None = None,
    participant_user_id: int | None = None,
    provider: str | None = None,
    provider_operation: str | None = None,
    provider_status_code: str | None = None,
    provider_response_summary: str | None = None,
    action_needed: str | None = None,
    reference: str | None = None,
    extra: dict[str, Any] | None = None,
    db: AsyncSession | None = None,
    api_path: str | None = None,
) -> None:
    """Emit system.emergency; never raises to callers."""
    occurred_at, occurred_date, occurred_time = _ist_parts()
    msg = sanitize_error_message(summary if not exc else str(exc))
    fingerprint = _error_fingerprint(msg, exc)
    if not _dedupe_key(
        event_code="system.emergency",
        source=source,
        engagement_id=engagement_id,
        fingerprint=fingerprint,
        store=_EMERGENCY_DEDUP,
    ):
        return

    engagement: Engagement | None = None
    user: User | None = None
    if db is not None:
        if engagement_id is not None:
            res = await db.execute(
                select(Engagement).where(Engagement.engagement_id == engagement_id)
            )
            engagement = res.scalar_one_or_none()
        if participant_user_id is not None:
            res = await db.execute(select(User).where(User.user_id == participant_user_id))
            user = res.scalar_one_or_none()

    participant = _participant_block(user)
    engagement_block = _engagement_block(engagement)
    context: dict[str, Any] = {
        "engagement_id": engagement_id,
        "user_id": participant_user_id,
        "participant_user_id": participant_user_id,
        "emergency": {
            "title": _empty_str(title),
            "severity": _empty_str(severity) or "high",
            "source": _empty_str(source),
            "summary": sanitize_error_message(summary),
            "occurred_at": occurred_at,
            "occurred_date": occurred_date,
            "occurred_time": occurred_time,
            "environment": settings_environment_label(),
            "action_needed": _empty_str(action_needed),
            "reference": _empty_str(reference),
        },
        "error": {
            "error_type": type(exc).__name__ if exc else "",
            "error_message": msg,
            "api_path": _empty_str(api_path),
            "traceback_summary": format_traceback_summary(exc),
        },
        "provider": {
            "name": _empty_str(provider),
            "operation": _empty_str(provider_operation),
            "status_code": _empty_str(provider_status_code),
            "response_summary": sanitize_error_message(provider_response_summary, max_len=300),
        },
        "engagement": engagement_block,
        "participant": participant,
        "user": dict(participant),
        "participant_details": {
            "user": dict(participant),
            "name": participant["name"],
            "phone": participant["phone"],
            "email": participant["email"],
            "engagement_name": engagement_block.get("engagement_name", ""),
            "engagement_code": engagement_block.get("engagement_code", ""),
        },
    }
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and key in context and isinstance(context[key], dict):
                context[key].update(value)
            else:
                context[key] = value

    await _safe_emit(
        event_code="system.emergency",
        context=context,
        engagement_id=engagement_id,
        db=db,
    )


async def emit_auto_booking_failed(
    db: AsyncSession | None,
    *,
    engagement_id: int | None,
    user_id: int | None,
    provider: str | None = None,
    package_name: str | None = None,
    exc_or_message: BaseException | str | None = None,
    collection_date: str | None = None,
    collection_time: str | None = None,
    slot_id: str | None = None,
    attempt_number: int | None = None,
    payment_id: str | None = None,
    order_id: str | None = None,
    amount: str | None = None,
    booking_status: str = "failed",
    provider_status_code: str | None = None,
    provider_response_summary: str | None = None,
    operation: str = "create_booking",
) -> None:
    """Emit system.auto_booking_failed with a consistent context shape."""
    prov = _empty_str(provider)
    fingerprint = f"{engagement_id or 0}:{user_id or 0}:{prov}"
    if not _dedupe_key(
        event_code="system.auto_booking_failed",
        source="bookings.auto_booking",
        engagement_id=engagement_id,
        fingerprint=fingerprint,
        store=_AUTO_BOOKING_DEDUP,
    ):
        return

    exc = exc_or_message if isinstance(exc_or_message, BaseException) else None
    message = (
        str(exc_or_message)
        if isinstance(exc_or_message, BaseException)
        else sanitize_error_message(str(exc_or_message or "Provider booking failed"))
    )

    engagement: Engagement | None = None
    participant: EngagementParticipant | None = None
    user: User | None = None
    if db is not None and engagement_id is not None:
        res = await db.execute(select(Engagement).where(Engagement.engagement_id == engagement_id))
        engagement = res.scalar_one_or_none()
        if user_id is not None:
            res = await db.execute(
                select(EngagementParticipant)
                .where(EngagementParticipant.engagement_id == engagement_id)
                .where(EngagementParticipant.user_id == user_id)
                .order_by(EngagementParticipant.engagement_participant_id.desc())
                .limit(1)
            )
            participant = res.scalar_one_or_none()
            res = await db.execute(select(User).where(User.user_id == user_id))
            user = res.scalar_one_or_none()

    failed_at, failed_date, failed_time = _ist_parts()
    participant_block = _participant_block(user)
    engagement_block = _engagement_block(engagement)

    booking_id = ""
    if participant is not None and db is not None:
        from modules.engagements.blood_bookings_access import get_current_row, read_schedule_from_row

        try:
            schedule = read_schedule_from_row(await get_current_row(db, participant))
        except Exception:
            logger.exception(
                "Failed to load blood booking schedule for auto_booking_failed engagement_id=%s user_id=%s",
                engagement_id,
                user_id,
            )
            schedule = {}
        if not collection_date:
            coll_date = schedule.get("engagement_date")
            collection_date = coll_date.isoformat() if coll_date is not None else ""
        if not collection_time:
            coll_time = schedule.get("slot_start_time")
            collection_time = coll_time.isoformat() if coll_time is not None else ""
        booking_id = _empty_str(schedule.get("booking_id"))

    context: dict[str, Any] = {
        "engagement_id": engagement_id,
        "user_id": user_id,
        "participant_user_id": user_id,
        "emergency": {
            "title": "Auto booking failed",
            "severity": "high",
            "source": "bookings.auto_booking",
            "summary": message,
            "occurred_at": failed_at,
            "occurred_date": failed_date,
            "occurred_time": failed_time,
            "environment": settings_environment_label(),
            "action_needed": "Check provider booking and participant payment status",
            "reference": booking_id,
        },
        "error": {
            "error_type": type(exc).__name__ if exc else "",
            "error_message": sanitize_error_message(message),
            "api_path": "",
            "traceback_summary": format_traceback_summary(exc),
        },
        "provider": {
            "name": prov,
            "operation": _empty_str(operation),
            "status_code": _empty_str(provider_status_code),
            "response_summary": sanitize_error_message(provider_response_summary, max_len=300),
        },
        "booking": {
            "booking_id": booking_id,
            "vendor_booking_id": "",
            "provider": prov,
            "package_name": _empty_str(package_name),
            "collection_date": _empty_str(collection_date),
            "collection_time": _empty_str(collection_time),
            "slot_id": _empty_str(slot_id),
            "attempt_number": _empty_str(attempt_number),
            "payment_id": _empty_str(payment_id),
            "order_id": _empty_str(order_id),
            "amount": _empty_str(amount),
            "booking_status": _empty_str(booking_status) or "failed",
            "failed_at": failed_at,
            "failed_date": failed_date,
            "failed_time": failed_time,
        },
        "engagement": engagement_block,
        "participant": participant_block,
        "user": dict(participant_block),
        "participant_details": {
            "user": dict(participant_block),
            "name": participant_block["name"],
            "phone": participant_block["phone"],
            "email": participant_block["email"],
            "engagement_name": engagement_block.get("engagement_name", ""),
            "engagement_code": engagement_block.get("engagement_code", ""),
            "collection_date": _empty_str(collection_date),
            "collection_time": _empty_str(collection_time),
        },
    }

    await _safe_emit(
        event_code="system.auto_booking_failed",
        context=context,
        engagement_id=engagement_id,
        db=db,
    )


@asynccontextmanager
async def emergency_guard(
    source: str,
    *,
    title: str | None = None,
    engagement_id: int | None = None,
) -> AsyncIterator[None]:
    try:
        yield
    except Exception as exc:
        await raise_emergency(
            title=title or f"Job failed: {source}",
            source=source,
            summary=str(exc),
            severity="critical",
            exc=exc,
            engagement_id=engagement_id,
        )
        raise


def emergency_guard_sync(source: str, *, title: str | None = None) -> Callable[[_T], _T]:
    """Decorator for sync db/jobs main() entry points."""

    def decorator(fn: _T) -> _T:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                import asyncio

                asyncio.run(
                    raise_emergency(
                        title=title or f"Job failed: {source}",
                        source=source,
                        summary=str(exc),
                        severity="critical",
                        exc=exc,
                    )
                )
                raise

        return wrapper  # type: ignore[return-value]

    return decorator