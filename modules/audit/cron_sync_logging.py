"""Integration sync logging for cron job external API calls."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from db.session import AsyncSessionLocal
from modules.audit.models import IntegrationSyncLog
from modules.audit.repository import AuditRepository

T = TypeVar("T")

logger = logging.getLogger(__name__)

# Only these AppError.details keys are persisted for any provider.
_SAFE_DETAIL_KEYS = frozenset(
    {
        "request_may_have_reached_hostinger",
        "upstream_status",
        "failure_class",
        "observed_report_slug",
        "observed_report_url",
        "sync_log_id",
        "audit_status",
        "api_endpoint_url",
        "assessment_instance_id",
        "user_id",
        "engagement_id",
        "preserved_report_url",
        "operator_action",
        "http_status",
        "status_code",
        "retry_after",
        "provider_code",
    }
)

_BLOCKED_DETAIL_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "api_key",
    "apikey",
    "otp",
    "cookie",
    "credential",
    "private_key",
    "access_key",
    "session_id",
    "phone",
    "email",
    "dob",
    "ssn",
    "pan",
)


def sanitize_error_details(details: Any) -> dict[str, Any] | None:
    """Strip credentials/PII from AppError.details before audit persistence."""
    if not isinstance(details, dict) or not details:
        return None
    cleaned: dict[str, Any] = {}
    for key, value in details.items():
        if not isinstance(key, str):
            continue
        lowered = key.lower()
        if any(fragment in lowered for fragment in _BLOCKED_DETAIL_KEY_FRAGMENTS):
            continue
        if key not in _SAFE_DETAIL_KEYS:
            # Unknown keys are dropped rather than logged (may contain PII).
            continue
        if isinstance(value, bool) or value is None:
            cleaned[key] = value
        elif isinstance(value, int) and not isinstance(value, bool):
            cleaned[key] = value
        elif isinstance(value, float):
            cleaned[key] = value
        elif isinstance(value, str):
            cleaned[key] = value[:500]
        # Nested structures are omitted.
    return cleaned or None


def sanitize_response_payload(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        return {"data": value}
    return {"data": value}


def failure_response_payload(exc: BaseException) -> dict[str, Any]:
    """Structured failure payload for integration_sync_logs (safe for JSON)."""
    payload: dict[str, Any] = {"integration_error": str(exc)[:2000]}
    status_code = getattr(exc, "status_code", None)
    error_code = getattr(exc, "error_code", None)
    details = getattr(exc, "details", None)
    if isinstance(error_code, str) and error_code:
        payload["error_code"] = error_code
    if isinstance(status_code, int):
        payload["status_code"] = status_code
    safe_details = sanitize_error_details(details)
    if safe_details:
        payload["details"] = safe_details
    return payload


async def log_integration_call(
    db: AsyncSession,
    *,
    provider: str,
    api_url: str,
    engagement_id: int | None = None,
    user_id: int | None = None,
    request_payload: dict | None = None,
    status: str = "pending",
) -> IntegrationSyncLog:
    audit_repo = AuditRepository()
    return await audit_repo.create_sync_log(
        db,
        IntegrationSyncLog(
            engagement_id=engagement_id,
            user_id=user_id,
            provider=provider,
            api_endpoint_url=api_url,
            request_payload=request_payload,
            status=status,
        ),
    )


async def finalize_integration_call(
    db: AsyncSession,
    *,
    sync_log_id: int,
    status: str,
    response_payload: dict | None = None,
    error_message: str | None = None,
) -> None:
    audit_repo = AuditRepository()
    await audit_repo.update_sync_log_status(
        db,
        sync_log_id=sync_log_id,
        status=status,
        response_payload=response_payload,
        error_message=error_message,
    )


async def persist_integration_sync_log_isolated(
    *,
    provider: str,
    api_url: str,
    engagement_id: int | None = None,
    user_id: int | None = None,
    request_payload: dict | None = None,
    status: str = "pending",
) -> int:
    """Write integration sync log on its own session so pending rows do not pin caller transactions."""
    audit_repo = AuditRepository()
    async with AsyncSessionLocal() as audit_db:
        sync_log = await audit_repo.create_sync_log(
            audit_db,
            IntegrationSyncLog(
                engagement_id=engagement_id,
                user_id=user_id,
                provider=provider,
                api_endpoint_url=api_url,
                request_payload=request_payload,
                status=status,
            ),
        )
        await audit_db.commit()
        return int(sync_log.sync_log_id)


async def finalize_integration_sync_log_isolated(
    *,
    sync_log_id: int,
    status: str,
    response_payload: dict | None = None,
    error_message: str | None = None,
    api_endpoint_url: str | None = None,
    request_payload: dict | None = None,
) -> None:
    audit_repo = AuditRepository()
    async with AsyncSessionLocal() as audit_db:
        await audit_repo.update_sync_log_status(
            audit_db,
            sync_log_id=sync_log_id,
            status=status,
            response_payload=response_payload,
            error_message=error_message,
            api_endpoint_url=api_endpoint_url,
            request_payload=request_payload,
        )
        await audit_db.commit()


async def tracked_integration_call(
    db: AsyncSession,
    *,
    provider: str,
    api_url: str,
    engagement_id: int | None,
    user_id: int | None,
    request_payload: dict | None,
    operation: Callable[[], Awaitable[T]],
    reraise: bool = True,
    persist: bool = True,
) -> T | None:
    """Execute an external API call and record it in integration_sync_logs.

    The integration audit row is committed on an isolated session. A later
    failure of the caller's business ``db.commit()`` must not rewrite a
    successful audit row to failed.
    """
    sync_log_id = await persist_integration_sync_log_isolated(
        provider=provider,
        api_url=api_url,
        engagement_id=engagement_id,
        user_id=user_id,
        request_payload=request_payload,
    )
    try:
        result = await operation()
    except asyncio.CancelledError as exc:
        try:
            await finalize_integration_sync_log_isolated(
                sync_log_id=sync_log_id,
                status="failed",
                response_payload={
                    "error_code": "CANCELLED",
                    "details": {
                        "failure_class": "cancelled",
                        "request_may_have_reached_hostinger": True,
                    },
                },
                error_message="operation cancelled",
            )
        except Exception:
            logger.exception(
                "Failed to finalize cancelled integration audit (sync_log_id=%s)",
                sync_log_id,
            )
        raise exc
    except Exception as exc:
        await finalize_integration_sync_log_isolated(
            sync_log_id=sync_log_id,
            status="failed",
            response_payload=failure_response_payload(exc),
            error_message=str(exc)[:2000],
        )
        if persist:
            try:
                await db.commit()
            except Exception:
                logger.exception(
                    "Caller commit failed after integration failure finalize "
                    "(sync_log_id=%s); audit failure status was already isolated",
                    sync_log_id,
                )
                raise
        if reraise:
            raise
        return None

    try:
        await finalize_integration_sync_log_isolated(
            sync_log_id=sync_log_id,
            status="success",
            response_payload=sanitize_response_payload(result),
        )
    except Exception:
        # Never rewrite success→failed; leave pending only if finalize cannot commit.
        logger.critical(
            "Failed to finalize successful integration audit "
            "(sync_log_id=%s); leaving row unchanged rather than marking failed",
            sync_log_id,
            exc_info=True,
        )
        raise

    if persist:
        try:
            await db.commit()
        except Exception:
            # Audit success is already committed independently — do not mark it failed.
            logger.exception(
                "Caller business commit failed after successful integration "
                "(sync_log_id=%s); leaving audit status=success intact",
                sync_log_id,
            )
            raise
    return result
