"""Schedule booking side-effects without blocking HTTP responses."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from modules.notifications.delivery_scheduler import get_delivery_scheduler

BookingWork = Callable[[AsyncSession], Awaitable[Any]]


async def schedule_booking_background(
    *,
    work: BookingWork,
    db: AsyncSession,
) -> None:
    scheduler = get_delivery_scheduler()
    await scheduler.invoke(work, db=db)