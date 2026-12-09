"""Serialize Bio-AI permanent-report creates per (user_id, engagement_id).

Uses an in-process asyncio lock (same worker) plus a PostgreSQL session-level
advisory lock held on a dedicated ``AsyncConnection`` from a **NullPool**
engine configured with ``isolation_level="AUTOCOMMIT"`` (never the shared API
pool — avoids leaking session GUCs such as ``statement_timeout``, and avoids
leaving the lock connection idle-in-transaction during Hostinger/S3 work).

Why AUTOCOMMIT is safe here
---------------------------
``pg_advisory_lock(k1, k2)`` / ``pg_advisory_unlock`` are **session-level**
locks (not ``pg_advisory_xact_lock``). They survive COMMIT/ROLLBACK and are
released only by unlock or backend disconnect. SQLAlchemy's AsyncConnection
with asyncpg otherwise begins an implicit transaction on ``execute()``; a
``pg_locks`` ownership check would then leave the session idle in that
transaction for the entire Hostinger/S3 window. AUTOCOMMIT runs each statement
outside a multi-statement transaction while keeping the same physical
connection — so verification does not open a lingering transaction, and the
session advisory lock remains held until cleanup unlocks or invalidates.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from core.config import (
    BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_DEFAULT,
    BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MAX,
    BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MIN,
)
from core.exceptions import AppError

logger = logging.getLogger(__name__)

PG_INT32_MIN = -2_147_483_648
PG_INT32_MAX = 2_147_483_647

BIOAI_REGISTER_LOCK_NS = 0x510A_1001  # 1359613953
assert PG_INT32_MIN <= BIOAI_REGISTER_LOCK_NS <= PG_INT32_MAX

# Two-key advisory locks appear in pg_locks with objsubid = 2 (single-key = 1).
BIOAI_ADVISORY_LOCK_OBJSUBID = 2

_BIOAI_LOCK_UNAVAILABLE = "BIO_AI_REGISTRATION_LOCK_UNAVAILABLE"
_BIOAI_IDENTITY_REQUIRED = "BIO_AI_REGISTRATION_IDENTITY_REQUIRED"
_BIOAI_LOCK_LOST = "BIO_AI_REGISTRATION_LOCK_LOST"

# Acquisition wait only (process + PG). Not a hold-time limit after acquire.
# Bounds live in core.config so API (clamp at use) and CLI (validate) agree.
_LOCK_TIMEOUT_MS_DEFAULT = BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_DEFAULT
_LOCK_TIMEOUT_MS_MIN = BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MIN
_LOCK_TIMEOUT_MS_MAX = BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MAX

_process_locks: dict[tuple[int, int], asyncio.Lock] = {}
_process_locks_guard = asyncio.Lock()

_lock_engine_override: AsyncEngine | None = None
_lock_engine: AsyncEngine | None = None
_lock_engine_init_guard = asyncio.Lock()
_process_lock_disabled_for_tests = False


def set_lock_engine_override(engine: AsyncEngine | None) -> None:
    """Test helper: force the advisory-lock connection source."""
    global _lock_engine_override
    _lock_engine_override = engine


def set_process_lock_disabled_for_tests(disabled: bool) -> None:
    """Test helper: bypass in-process lock so PostgreSQL is solely responsible."""
    global _process_lock_disabled_for_tests
    _process_lock_disabled_for_tests = bool(disabled)


def _registration_lock_timeout_ms() -> int:
    from core.config import effective_registration_lock_timeout_ms, settings

    return effective_registration_lock_timeout_ms(
        getattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", None)
    )


def _create_dedicated_lock_engine() -> AsyncEngine:
    """NullPool + AUTOCOMMIT engine: never shares connections with the API pool."""
    from core.config import settings

    return create_async_engine(
        settings.DATABASE_URL,
        echo=False,
        poolclass=NullPool,
        pool_pre_ping=True,
        isolation_level="AUTOCOMMIT",
        # Do not inherit API pool statement_timeout connect_args.
        connect_args={},
    )


async def get_lock_engine() -> AsyncEngine:
    if _lock_engine_override is not None:
        return _lock_engine_override
    global _lock_engine
    if _lock_engine is not None:
        return _lock_engine
    async with _lock_engine_init_guard:
        if _lock_engine is None:
            _lock_engine = _create_dedicated_lock_engine()
        return _lock_engine


async def dispose_lock_engine() -> None:
    """Dispose the dedicated NullPool lock engine (call on app shutdown)."""
    global _lock_engine
    engine = _lock_engine
    _lock_engine = None
    if engine is not None:
        await engine.dispose()


def advisory_participant_key(user_id: int, engagement_id: int) -> int:
    mixed = (int(user_id) * 1_000_003) ^ (int(engagement_id) * 97_331)
    return int(mixed % (PG_INT32_MAX + 1))


def _lock_lost_error(
    *,
    user_id: int,
    engagement_id: int,
    message: str,
    failure_class: str | None = None,
    extra: dict[str, Any] | None = None,
) -> AppError:
    details: dict[str, Any] = {
        "user_id": user_id,
        "engagement_id": engagement_id,
        "retryable": True,
        # Proven: verify_held runs only before Hostinger create is sent.
        "request_may_have_reached_hostinger": False,
    }
    if failure_class:
        details["failure_class"] = failure_class
    if extra:
        details.update(extra)
    return AppError(
        status_code=503,
        error_code=_BIOAI_LOCK_LOST,
        message=message,
        details=details,
    )


@dataclass(frozen=True)
class RegistrationLockHandle:
    """Dedicated lock connection plus the advisory key pair being held."""

    connection: AsyncConnection
    user_id: int
    engagement_id: int
    k1: int
    k2: int

    async def verify_held(self) -> None:
        """Abort before Hostinger create if this session no longer holds the lock.

        Ends any SQLAlchemy-begun transaction after the check (safe for
        session-level advisory locks) so the connection is not idle-in-transaction
        during Hostinger/S3 work. Prefer AUTOCOMMIT on the dedicated engine.
        """
        try:
            result = await self.connection.execute(
                text(
                    """
                    SELECT EXISTS (
                      SELECT 1
                      FROM pg_locks
                      WHERE locktype = 'advisory'
                        AND classid = :k1
                        AND objid = :k2
                        AND objsubid = :objsubid
                        AND granted
                        AND pid = pg_backend_pid()
                    )
                    """
                ),
                {
                    "k1": self.k1,
                    "k2": self.k2,
                    "objsubid": BIOAI_ADVISORY_LOCK_OBJSUBID,
                },
            )
            held = bool(result.scalar())
            # Finish any non-autocommit transaction without releasing session locks.
            await self.connection.commit()
        except AppError:
            raise
        except Exception as exc:
            try:
                await self.connection.commit()
            except Exception:
                logger.exception(
                    "commit after failed verify_held user_id=%s engagement_id=%s",
                    self.user_id,
                    self.engagement_id,
                )
            raise _lock_lost_error(
                user_id=self.user_id,
                engagement_id=self.engagement_id,
                message=(
                    "Bio-AI registration lock could not be verified before Hostinger "
                    "create. Aborting without sending the create request. Retry shortly."
                ),
                failure_class=type(exc).__name__,
            ) from exc
        if not held:
            raise _lock_lost_error(
                user_id=self.user_id,
                engagement_id=self.engagement_id,
                message=(
                    "Bio-AI registration lock is no longer held on the dedicated "
                    "connection. Aborting before Hostinger create. Retry shortly."
                ),
                extra={"k1": self.k1, "k2": self.k2},
            )


async def _process_lock_for(user_id: int, engagement_id: int) -> asyncio.Lock | None:
    if _process_lock_disabled_for_tests:
        return None
    key = (int(user_id), int(engagement_id))
    async with _process_locks_guard:
        lock = _process_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _process_locks[key] = lock
        return lock


def _require_participant_identity(
    user_id: int | None,
    engagement_id: int | None,
) -> tuple[int, int]:
    if user_id is None or engagement_id is None:
        raise AppError(
            status_code=503,
            error_code=_BIOAI_IDENTITY_REQUIRED,
            message=(
                "Bio-AI permanent report creation requires user_id and engagement_id "
                "for cross-worker registration locking. Retry once identity is known."
            ),
            details={
                "user_id": user_id,
                "engagement_id": engagement_id,
                "retryable": True,
            },
        )
    return int(user_id), int(engagement_id)


def _lock_unavailable(
    exc: BaseException | None = None,
    *,
    user_id: int,
    engagement_id: int,
    failure_class: str | None = None,
) -> AppError:
    return AppError(
        status_code=503,
        error_code=_BIOAI_LOCK_UNAVAILABLE,
        message=(
            "Bio-AI registration lock is temporarily unavailable. "
            "Automatic Hostinger create is blocked until the lock can be acquired. Retry shortly."
        ),
        details={
            "user_id": user_id,
            "engagement_id": engagement_id,
            "retryable": True,
            "failure_class": failure_class
            or (type(exc).__name__ if exc is not None else "lock_timeout"),
        },
    )


def _remaining_seconds(deadline: float) -> float:
    return max(0.001, deadline - time.monotonic())


async def _prepare_lock_connection(conn: AsyncConnection, *, lock_timeout_ms: int) -> None:
    """Bound advisory-lock wait only; do not alter shared-pool session GUCs.

    ``lock_timeout`` limits how long we wait to *acquire* the lock. It does not
    limit how long a holder may keep the lock during Hostinger/S3 work.

    PostgreSQL rejects bind parameters in ``SET`` (asyncpg sends ``SET
    lock_timeout = $1`` → syntax error), so use ``set_config`` with
    ``is_local=false``: session-scoped, on this same physical connection, and
    the value stays a bound parameter (no SQL string interpolation).
    """
    await conn.execute(
        text("SELECT set_config('lock_timeout', :timeout, false)"),
        {"timeout": f"{int(lock_timeout_ms)}ms"},
    )
    await conn.commit()


async def _pg_advisory_lock(conn: AsyncConnection, *, k1: int, k2: int) -> None:
    await conn.execute(
        text("SELECT pg_advisory_lock(:k1, :k2)"),
        {"k1": k1, "k2": k2},
    )
    await conn.commit()


async def _pg_advisory_unlock(conn: AsyncConnection, *, k1: int, k2: int) -> bool:
    result = await conn.execute(
        text("SELECT pg_advisory_unlock(:k1, :k2)"),
        {"k1": k1, "k2": k2},
    )
    unlocked = result.scalar()
    await conn.commit()
    return bool(unlocked)


async def _invalidate_lock_connection(
    conn: AsyncConnection,
    *,
    user_id: int,
    engagement_id: int,
    reason: str,
) -> None:
    logger.error(
        "Invalidating Bio-AI advisory lock connection user_id=%s engagement_id=%s reason=%s",
        user_id,
        engagement_id,
        reason,
    )
    saw_cancel = False
    try:
        await conn.invalidate()
    except asyncio.CancelledError:
        saw_cancel = True
        logger.exception(
            "conn.invalidate() cancelled user_id=%s engagement_id=%s reason=%s",
            user_id,
            engagement_id,
            reason,
        )
    except BaseException:
        logger.exception(
            "conn.invalidate() failed user_id=%s engagement_id=%s reason=%s",
            user_id,
            engagement_id,
            reason,
        )
    try:
        await conn.close()
    except asyncio.CancelledError:
        saw_cancel = True
        logger.exception(
            "conn.close() after invalidate cancelled user_id=%s engagement_id=%s reason=%s",
            user_id,
            engagement_id,
            reason,
        )
    except BaseException:
        logger.exception(
            "conn.close() after invalidate failed user_id=%s engagement_id=%s reason=%s",
            user_id,
            engagement_id,
            reason,
        )
    if saw_cancel:
        raise asyncio.CancelledError()


async def _cleanup_lock_connection(
    conn: AsyncConnection | None,
    *,
    k1: int,
    k2: int,
    pg_held: bool,
    acquisition_started: bool,
    user_id: int,
    engagement_id: int,
) -> None:
    if conn is None:
        return

    must_invalidate = False
    saw_cancel = False
    if pg_held:
        try:
            unlocked = await _pg_advisory_unlock(conn, k1=k1, k2=k2)
            if not unlocked:
                must_invalidate = True
                logger.error(
                    "pg_advisory_unlock returned false user_id=%s engagement_id=%s",
                    user_id,
                    engagement_id,
                )
        except asyncio.CancelledError:
            must_invalidate = True
            saw_cancel = True
            logger.exception(
                "pg_advisory_unlock cancelled user_id=%s engagement_id=%s",
                user_id,
                engagement_id,
            )
        except BaseException:
            must_invalidate = True
            logger.exception(
                "pg_advisory_unlock failed user_id=%s engagement_id=%s",
                user_id,
                engagement_id,
            )
    elif acquisition_started:
        must_invalidate = True
        logger.warning(
            "Ambiguous Bio-AI advisory lock acquisition; invalidating connection "
            "user_id=%s engagement_id=%s",
            user_id,
            engagement_id,
        )

    if must_invalidate:
        try:
            await _invalidate_lock_connection(
                conn,
                user_id=user_id,
                engagement_id=engagement_id,
                reason="unlock_failed_or_ambiguous_acquisition",
            )
        except asyncio.CancelledError:
            saw_cancel = True
        if saw_cancel:
            raise asyncio.CancelledError()
        return

    try:
        await conn.close()
    except asyncio.CancelledError:
        saw_cancel = True
        logger.exception(
            "Normal close cancelled; invalidating user_id=%s engagement_id=%s",
            user_id,
            engagement_id,
        )
        try:
            await _invalidate_lock_connection(
                conn,
                user_id=user_id,
                engagement_id=engagement_id,
                reason="close_cancelled_after_successful_unlock",
            )
        except asyncio.CancelledError:
            saw_cancel = True
    except BaseException:
        logger.exception(
            "Normal close failed; invalidating user_id=%s engagement_id=%s",
            user_id,
            engagement_id,
        )
        try:
            await _invalidate_lock_connection(
                conn,
                user_id=user_id,
                engagement_id=engagement_id,
                reason="close_failed_after_successful_unlock",
            )
        except asyncio.CancelledError:
            saw_cancel = True

    if saw_cancel:
        raise asyncio.CancelledError()


async def _await_cleanup_task(
    cleanup_task: asyncio.Task[None],
    *,
    user_id: int,
    engagement_id: int,
) -> bool:
    """Await one cleanup task through shield; tolerate repeated outer cancels.

    Returns True if the outer waiter observed CancelledError at least once.
    Creates no additional cleanup work — always awaits ``cleanup_task``.
    """
    observed_cancel = False
    while True:
        try:
            await asyncio.shield(cleanup_task)
            return observed_cancel
        except asyncio.CancelledError:
            observed_cancel = True
            if cleanup_task.done():
                return observed_cancel
            # Outer cancel interrupted the wait; re-await the same task.
            continue
        except BaseException:
            logger.exception(
                "Bio-AI lock connection cleanup raised unexpectedly "
                "user_id=%s engagement_id=%s",
                user_id,
                engagement_id,
            )
            return observed_cancel


@asynccontextmanager
async def bioai_registration_lock(
    db: Any = None,
    *,
    user_id: int | None,
    engagement_id: int | None,
) -> AsyncIterator[RegistrationLockHandle]:
    """Hold create serialization for one participant while the body runs."""
    del db
    uid, eid = _require_participant_identity(user_id, engagement_id)
    k1 = BIOAI_REGISTER_LOCK_NS
    k2 = advisory_participant_key(uid, eid)
    lock_timeout_ms = _registration_lock_timeout_ms()
    deadline = time.monotonic() + (lock_timeout_ms / 1000.0)

    process_lock = await _process_lock_for(uid, eid)
    if process_lock is not None:
        try:
            await asyncio.wait_for(
                process_lock.acquire(),
                timeout=_remaining_seconds(deadline),
            )
        except asyncio.TimeoutError as exc:
            raise _lock_unavailable(
                exc,
                user_id=uid,
                engagement_id=eid,
                failure_class="process_lock_timeout",
            ) from exc

    conn: AsyncConnection | None = None
    pg_held = False
    acquisition_started = False
    body_error: BaseException | None = None
    try:
        try:
            remaining_ms = max(1, int(_remaining_seconds(deadline) * 1000))
            engine = await get_lock_engine()
            conn = await engine.connect()
            acquisition_started = True
            await _prepare_lock_connection(conn, lock_timeout_ms=remaining_ms)
            await asyncio.wait_for(
                _pg_advisory_lock(conn, k1=k1, k2=k2),
                timeout=_remaining_seconds(deadline),
            )
            pg_held = True
        except AppError:
            raise
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            raise _lock_unavailable(
                exc,
                user_id=uid,
                engagement_id=eid,
                failure_class="pg_lock_timeout",
            ) from exc
        except Exception as exc:
            # PostgreSQL lock_timeout surfaces as a DB error / QueryCanceled.
            raise _lock_unavailable(exc, user_id=uid, engagement_id=eid) from exc

        try:
            yield RegistrationLockHandle(
                connection=conn,
                user_id=uid,
                engagement_id=eid,
                k1=k1,
                k2=k2,
            )
        except BaseException as exc:
            body_error = exc
            raise
    finally:
        # Exactly one cleanup task; repeated outer cancels re-await the same task.
        cleanup_task = asyncio.create_task(
            _cleanup_lock_connection(
                conn,
                k1=k1,
                k2=k2,
                pg_held=pg_held,
                acquisition_started=acquisition_started,
                user_id=uid,
                engagement_id=eid,
            )
        )
        cleanup_cancelled = await _await_cleanup_task(
            cleanup_task,
            user_id=uid,
            engagement_id=eid,
        )
        # Process lock released only after cleanup has actually finished.
        if process_lock is not None:
            process_lock.release()

        if cleanup_cancelled and body_error is None:
            raise asyncio.CancelledError()


def reset_process_locks_for_tests() -> None:
    _process_locks.clear()
    set_lock_engine_override(None)
    set_process_lock_disabled_for_tests(False)
