"""Audit repository.

Only database writes live here.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, Integer, cast, func, or_, select, update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from core.presigned_redaction import redact_presigned_urls
from modules.audit.models import DataAuditLog, IntegrationSyncLog
from modules.audit.payload_search import PayloadSearchCriteria


class AuditRepository:
    """Audit database operations."""

    async def create_log(self, db: AsyncSession, log: DataAuditLog) -> None:
        db.add(log)

    async def create_sync_log(self, db: AsyncSession, log: IntegrationSyncLog) -> IntegrationSyncLog:
        # Temporary S3 presigned URLs must never be persisted. Redacted copies
        # replace the attributes; the caller's (outbound) objects are untouched.
        for attr in ("api_endpoint_url", "request_payload", "response_payload", "error_message"):
            current = getattr(log, attr, None)
            if current is not None:
                setattr(log, attr, redact_presigned_urls(current))
        db.add(log)
        await db.flush()
        return log

    async def update_sync_log_status(
        self,
        db: AsyncSession,
        *,
        sync_log_id: int,
        status: str,
        response_payload: dict | None = None,
        error_message: str | None = None,
        api_endpoint_url: str | None = None,
        request_payload: dict | None = None,
    ) -> None:
        values: dict = {"status": status}
        if response_payload is not None:
            values["response_payload"] = response_payload
        if error_message is not None:
            values["error_message"] = error_message
        if api_endpoint_url is not None:
            values["api_endpoint_url"] = api_endpoint_url
        if request_payload is not None:
            values["request_payload"] = request_payload
        # Temporary S3 presigned URLs must never be persisted (see create_sync_log).
        values = {key: redact_presigned_urls(value) for key, value in values.items()}

        query = (
            sql_update(IntegrationSyncLog)
            .where(IntegrationSyncLog.sync_log_id == sync_log_id)
            .values(**values)
        )
        # Never downgrade an independently committed success to failed (e.g. caller
        # business-transaction commit failed after the external call succeeded).
        if (status or "").strip().lower() == "failed":
            query = query.where(
                or_(
                    IntegrationSyncLog.status.is_(None),
                    IntegrationSyncLog.status != "success",
                )
            )

        await db.execute(query)
        await db.flush()

    def _apply_sync_log_filters(
        self,
        query,
        *,
        provider: str | None = None,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        search: str | None = None,
        payload_search: PayloadSearchCriteria | None = None,
    ):
        if provider is not None:
            query = query.where(IntegrationSyncLog.provider == provider)
        if search:
            query = query.where(IntegrationSyncLog.api_endpoint_url.ilike(f"%{search}%"))
        if payload_search and payload_search.is_active:
            query = query.where(IntegrationSyncLog.request_payload.isnot(None))
            if payload_search.contains:
                query = query.where(IntegrationSyncLog.request_payload.contains(payload_search.contains))
            for key in payload_search.keys:
                query = query.where(IntegrationSyncLog.request_payload.has_key(key))
        if statuses:
            query = query.where(IntegrationSyncLog.status.in_(statuses))
        if user_id is not None:
            query = query.where(IntegrationSyncLog.user_id == user_id)
        if engagement_id is not None:
            query = query.where(IntegrationSyncLog.engagement_id == engagement_id)
        if created_from is not None:
            query = query.where(IntegrationSyncLog.created_at >= created_from)
        if created_to is not None:
            query = query.where(IntegrationSyncLog.created_at <= created_to)
        return query

    async def list_sync_logs(
        self,
        db: AsyncSession,
        *,
        page: int,
        limit: int,
        provider: str | None = None,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        search: str | None = None,
        payload_search: PayloadSearchCriteria | None = None,
    ) -> list[IntegrationSyncLog]:
        offset = (page - 1) * limit
        query = (
            select(IntegrationSyncLog)
            .order_by(IntegrationSyncLog.sync_log_id.desc())
            .offset(offset)
            .limit(limit)
        )
        query = self._apply_sync_log_filters(
            query,
            provider=provider,
            statuses=statuses,
            user_id=user_id,
            engagement_id=engagement_id,
            created_from=created_from,
            created_to=created_to,
            search=search,
            payload_search=payload_search,
        )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def count_sync_logs(
        self,
        db: AsyncSession,
        *,
        provider: str | None = None,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        search: str | None = None,
        payload_search: PayloadSearchCriteria | None = None,
    ) -> int:
        query = select(func.count()).select_from(IntegrationSyncLog)
        query = self._apply_sync_log_filters(
            query,
            provider=provider,
            statuses=statuses,
            user_id=user_id,
            engagement_id=engagement_id,
            created_from=created_from,
            created_to=created_to,
            search=search,
            payload_search=payload_search,
        )
        result = await db.execute(query)
        return int(result.scalar_one())

    async def list_successful_get_booking_report_logs(
        self,
        db: AsyncSession,
        *,
        user_ids: list[int] | None = None,
        engagement_ids: list[int] | None = None,
        booking_ids: list[str] | None = None,
    ) -> list[IntegrationSyncLog]:
        """Return successful getBookingReport logs newest-first for participant matching."""
        query = (
            select(IntegrationSyncLog)
            .where(
                IntegrationSyncLog.status == "success",
                IntegrationSyncLog.api_endpoint_url.ilike("%getBookingReport%"),
                IntegrationSyncLog.response_payload.isnot(None),
            )
            .order_by(IntegrationSyncLog.sync_log_id.desc())
        )
        if user_ids:
            query = query.where(IntegrationSyncLog.user_id.in_(user_ids))
        if engagement_ids:
            query = query.where(IntegrationSyncLog.engagement_id.in_(engagement_ids))
        if booking_ids:
            normalized_booking_ids = [str(booking_id).strip() for booking_id in booking_ids]
            normalized_booking_ids = [booking_id for booking_id in normalized_booking_ids if booking_id]
            booking_filters = []
            if normalized_booking_ids:
                booking_filters.append(
                    IntegrationSyncLog.request_payload["booking_id"].astext.in_(normalized_booking_ids)
                )
                numeric_booking_ids = [
                    int(booking_id) for booking_id in normalized_booking_ids if booking_id.isdigit()
                ]
                if numeric_booking_ids:
                    booking_filters.append(
                        cast(IntegrationSyncLog.request_payload["booking_id"], Integer).in_(
                            numeric_booking_ids
                        )
                    )
            if booking_filters:
                query = query.where(
                    IntegrationSyncLog.request_payload.isnot(None),
                    or_(*booking_filters),
                )
        result = await db.execute(query)
        return list(result.scalars().all())

    async def list_create_booking_dates_for_engagement(
        self,
        db: AsyncSession,
        *,
        engagement_id: int,
    ) -> list[tuple[date, int]]:
        """Distinct IST calendar dates and user_ids from successful createBooking_v3 logs."""
        booking_date = cast(
            func.timezone("Asia/Kolkata", IntegrationSyncLog.created_at),
            Date,
        )
        query = (
            select(booking_date, IntegrationSyncLog.user_id)
            .where(
                IntegrationSyncLog.engagement_id == engagement_id,
                IntegrationSyncLog.status == "success",
                IntegrationSyncLog.user_id.is_not(None),
                IntegrationSyncLog.api_endpoint_url.ilike("%createBooking_v3%"),
            )
            .distinct()
            .order_by(booking_date.desc(), IntegrationSyncLog.user_id.asc())
        )
        result = await db.execute(query)
        return [(row[0], int(row[1])) for row in result.all()]
