"""Cutover boundary for Bio-AI uncertain-registration auto-blocking.

Legacy ``integration_sync_logs`` rows written before this safeguard must not
freeze registration for every historical participant. Operators set
``BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT`` to an explicit UTC instant; only
audits at/after that instant participate in auto-block.

Rules for *creation*:
- Unset cutover → refuse create (``BIO_AI_REPORTS_CUTOVER_REQUIRED``).
- Malformed / timezone-naive cutover → refuse create
  (``BIO_AI_REPORTS_CUTOVER_INVALID``).
- Cutover still in the future vs PostgreSQL ``now()`` → refuse create
  (``BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE``).
- Existing-report reuse continues to work in both cases.

Safe deployment sequence
------------------------
1. Pause Bio-AI n8n triggers and cron jobs; wait for in-flight work to finish.
2. Stop all old API workers.
3. Choose a UTC cutover **no later than** the new workers' start time, verified
   against PostgreSQL ``SELECT now()`` (do not reuse obsolete timestamps).
4. Set ``BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT`` in the shared environment
   source **before** starting new workers.
5. Start the new code; verify cutover gate, lock, audit finalization, S3.
6. Re-enable jobs only after verification.
7. Preserve old uncertain audit rows for operator reconciliation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.exceptions import AppError

BIO_AI_REPORTS_CUTOVER_REQUIRED = "BIO_AI_REPORTS_CUTOVER_REQUIRED"
BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE = "BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE"
BIO_AI_REPORTS_CUTOVER_INVALID = "BIO_AI_REPORTS_CUTOVER_INVALID"


def parse_uncertain_audit_cutover(raw: str) -> datetime:
    """Parse a required non-empty cutover string into an aware UTC datetime.

    Raises ``ValueError`` for empty, malformed, or timezone-naive values.
    Callers that surface HTTP errors should use ``get_uncertain_audit_cutover`` /
    ``require_uncertain_audit_cutover_configured``, which map these to
    ``BIO_AI_REPORTS_CUTOVER_INVALID``.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        raise ValueError("cutover timestamp must be a non-empty ISO-8601 value")
    normalized = cleaned.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            "expected a timezone-aware ISO-8601 datetime (Z or explicit offset)"
        ) from exc
    if parsed.tzinfo is None:
        raise ValueError("cutover timestamp must include a timezone (Z or offset)")
    return parsed.astimezone(timezone.utc)


def _invalid_cutover_error(exc: ValueError) -> AppError:
    return AppError(
        status_code=503,
        error_code=BIO_AI_REPORTS_CUTOVER_INVALID,
        message=(
            "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT is malformed or missing a "
            "timezone. Bio-AI permanent report creation is blocked until a "
            "timezone-aware ISO-8601 UTC cutover is configured. Existing report "
            "URLs can still be reused."
        ),
        details={
            "retryable": False,
            "config_key": "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
            "reason": str(exc),
        },
    )


def get_uncertain_audit_cutover() -> datetime | None:
    """Return the configured cutover, or None when unset.

    Raises ``AppError`` (``BIO_AI_REPORTS_CUTOVER_INVALID``) when the value is
    set but malformed or timezone-naive.
    """
    raw = (settings.BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT or "").strip()
    if not raw:
        return None
    try:
        return parse_uncertain_audit_cutover(raw)
    except ValueError as exc:
        raise _invalid_cutover_error(exc) from exc


def require_uncertain_audit_cutover_configured() -> datetime:
    """Fail closed when create is attempted without a valid configured cutover."""
    cutover = get_uncertain_audit_cutover()
    if cutover is None:
        raise AppError(
            status_code=503,
            error_code=BIO_AI_REPORTS_CUTOVER_REQUIRED,
            message=(
                "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT is not configured. "
                "Bio-AI permanent report creation is blocked until a timezone-aware "
                "ISO-8601 cutover is set. Existing report URLs can still be reused."
            ),
            details={
                "retryable": False,
                "config_key": "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
            },
        )
    return cutover


async def fetch_database_utc_now(db: AsyncSession | None) -> datetime:
    """Return PostgreSQL ``now()`` as timezone-aware UTC.

    Uses the business session when available; otherwise a short-lived connection
    from the dedicated lock engine (never the shared API pool).
    """
    if db is not None:
        result = await db.execute(text("SELECT now()"))
        value = result.scalar_one()
    else:
        from modules.bioai_report.registration_lock import get_lock_engine

        engine = await get_lock_engine()
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT now()"))
            value = result.scalar_one()
            await conn.commit()

    if not isinstance(value, datetime):
        raise AppError(
            status_code=503,
            error_code=BIO_AI_REPORTS_CUTOVER_REQUIRED,
            message="PostgreSQL now() did not return a datetime",
            details={"retryable": True},
        )
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def require_uncertain_audit_cutover_for_create(
    db: AsyncSession | None,
) -> datetime:
    """Refuse Hostinger creates until cutover is configured and active vs DB time.

    Compares against PostgreSQL ``now()``, not the application clock.
    Cutover equal to DB time is active (``cutover <= db_now``).
    """
    cutover = require_uncertain_audit_cutover_configured()
    db_now = await fetch_database_utc_now(db)
    if cutover > db_now:
        raise AppError(
            status_code=503,
            error_code=BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE,
            message=(
                "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT is still in the future "
                "relative to PostgreSQL now(). Bio-AI permanent report creation is "
                "blocked until that instant. Existing report URLs can still be reused."
            ),
            details={
                "retryable": True,
                "config_key": "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
                "cutover_at": cutover.isoformat(),
                "database_now": db_now.isoformat(),
            },
        )
    return cutover


# Backwards-compatible alias used by older call sites/tests.
require_uncertain_audit_cutover_for_create_configured = (
    require_uncertain_audit_cutover_configured
)


def audit_created_at_is_post_cutover(created_at: Any) -> bool:
    """True when ``created_at`` is at/after the configured cutover.

    When the cutover env var is empty, returns False (create paths must still
    call ``require_uncertain_audit_cutover_for_create`` so unset/future cutover
    cannot silently allow Hostinger creates).

    Missing or non-datetime ``created_at`` values are treated as pre-cutover.
    Timezone-naive datetimes are interpreted as UTC, then compared.
    """
    cutover = get_uncertain_audit_cutover()
    if cutover is None:
        return False
    if created_at is None:
        return False
    if not isinstance(created_at, datetime):
        return False
    when = created_at
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    else:
        when = when.astimezone(timezone.utc)
    return when >= cutover
