"""Focused tests for Bio-AI PostgreSQL advisory registration locking.

Mocked tests are explicitly labeled. Genuine PostgreSQL coverage requires an
explicit ``TEST_DATABASE_URL`` and never falls back to production DATABASE_URL.
Skipped PostgreSQL tests are not claimed as integration coverage.
"""

from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from core.exceptions import AppError
from modules.bioai_report.registration_lock import (
    BIOAI_ADVISORY_LOCK_OBJSUBID,
    BIOAI_REGISTER_LOCK_NS,
    PG_INT32_MAX,
    PG_INT32_MIN,
    RegistrationLockHandle,
    _LOCK_TIMEOUT_MS_MAX,
    _cleanup_lock_connection,
    _create_dedicated_lock_engine,
    _process_locks,
    _registration_lock_timeout_ms,
    advisory_participant_key,
    bioai_registration_lock,
    reset_process_locks_for_tests,
    set_lock_engine_override,
    set_process_lock_disabled_for_tests,
)


@pytest.fixture(autouse=True)
def _reset_locks():
    reset_process_locks_for_tests()
    yield
    reset_process_locks_for_tests()


def test_namespace_is_within_postgres_signed_int32_range():
    assert PG_INT32_MIN <= BIOAI_REGISTER_LOCK_NS <= PG_INT32_MAX
    assert BIOAI_REGISTER_LOCK_NS != 0xB10A_1001
    assert BIOAI_ADVISORY_LOCK_OBJSUBID == 2


def test_advisory_participant_key_is_deterministic_and_in_range():
    a = advisory_participant_key(7, 42)
    b = advisory_participant_key(7, 42)
    c = advisory_participant_key(8, 42)
    assert a == b
    assert a != c
    assert PG_INT32_MIN <= a <= PG_INT32_MAX


def test_lock_timeout_clamped_to_defensible_maximum(monkeypatch):
    from core.config import settings

    monkeypatch.setattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", 999_999)
    assert _registration_lock_timeout_ms() == _LOCK_TIMEOUT_MS_MAX
    monkeypatch.setattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", 50)
    assert _registration_lock_timeout_ms() == 1_000


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 120_000),
        (0, 120_000),
        (-5, 1_000),
        (50, 1_000),
        (1_000, 1_000),
        (45_000, 45_000),
        (300_000, 300_000),
        (999_999, 300_000),
    ],
)
def test_cli_validate_and_api_clamp_agree(monkeypatch, raw, expected):
    """API clamps at use; CLI ``validate()`` must accept the same values (warn only)."""
    from core.config import Settings, effective_registration_lock_timeout_ms, settings

    assert effective_registration_lock_timeout_ms(raw) == expected
    monkeypatch.setattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", raw)
    assert _registration_lock_timeout_ms() == expected

    # validate() must not reject a value the API worker would run with.
    # Satisfy the earlier checks so validate() genuinely reaches the lock check.
    monkeypatch.setattr(Settings, "DATABASE_URL", "postgresql+asyncpg://u:p@127.0.0.1:1/x")
    monkeypatch.setattr(Settings, "JWT_SECRET_KEY", "audit-test-non-placeholder")
    monkeypatch.setattr(Settings, "DEBUG", False)
    monkeypatch.setattr(Settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "")
    monkeypatch.setattr(Settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", raw)
    Settings.validate()


@pytest.mark.asyncio
async def test_mocked_prepare_uses_bound_set_config_not_parameterized_set():
    """Regression: ``SET lock_timeout = $1`` is a PostgreSQL syntax error."""
    from modules.bioai_report.registration_lock import _prepare_lock_connection

    conn = MagicMock()
    executed: list = []

    async def execute(stmt, params=None):
        executed.append((str(stmt), params))
        return MagicMock()

    async def commit():
        return None

    conn.execute = execute
    conn.commit = commit
    await _prepare_lock_connection(conn, lock_timeout_ms=45_000)

    assert len(executed) == 1
    sql, params = executed[0]
    assert "SET lock_timeout" not in sql
    assert sql.strip() == "SELECT set_config('lock_timeout', :timeout, false)"
    assert params == {"timeout": "45000ms"}


def test_create_dedicated_lock_engine_uses_nullpool_and_autocommit(monkeypatch):
    """MOCKED construction: exercises real ``_create_dedicated_lock_engine``."""
    from core.config import settings

    monkeypatch.setattr(
        settings,
        "DATABASE_URL",
        "postgresql+asyncpg://lock-user:lock-pass@127.0.0.1:5432/lock_db",
    )
    captured: dict = {}

    def fake_create_async_engine(url, **kwargs):
        captured["url"] = url
        captured["kwargs"] = kwargs
        return MagicMock(name="lock-engine")

    with patch(
        "modules.bioai_report.registration_lock.create_async_engine",
        fake_create_async_engine,
    ):
        engine = _create_dedicated_lock_engine()

    assert engine is not None
    assert captured["url"] == settings.DATABASE_URL
    assert captured["kwargs"]["poolclass"] is NullPool
    assert captured["kwargs"]["isolation_level"] == "AUTOCOMMIT"
    assert captured["kwargs"]["connect_args"] == {}
    assert "server_settings" not in captured["kwargs"].get("connect_args", {})


def test_dedicated_lock_engine_does_not_copy_api_statement_timeout(monkeypatch):
    """Prove lock engine connect_args omit the API pool statement_timeout GUC."""
    from core.config import settings
    from db.engine import _connect_args

    monkeypatch.setattr(settings, "DATABASE_STATEMENT_TIMEOUT_MS", 30_000)
    api_args = _connect_args()
    assert api_args.get("server_settings", {}).get("statement_timeout") == "30000"

    monkeypatch.setattr(
        settings,
        "DATABASE_URL",
        "postgresql+asyncpg://lock-user:lock-pass@127.0.0.1:5432/lock_db",
    )
    captured: dict = {}

    def fake_create_async_engine(url, **kwargs):
        captured["kwargs"] = kwargs
        return MagicMock()

    with patch(
        "modules.bioai_report.registration_lock.create_async_engine",
        fake_create_async_engine,
    ):
        _create_dedicated_lock_engine()

    assert captured["kwargs"]["connect_args"] == {}
    assert captured["kwargs"]["connect_args"] != api_args


class _TrackingConn:
    """Minimal AsyncConnection stand-in for cleanup / lock lifecycle tests."""

    def __init__(
        self,
        *,
        unlock_result=True,
        unlock_error=None,
        invalidate_error=None,
        close_error=None,
        lock_held=True,
        in_transaction=False,
    ):
        self.calls: list[tuple[str, dict]] = []
        self.unlock_result = unlock_result
        self.unlock_error = unlock_error
        self.invalidate_error = invalidate_error
        self.close_error = close_error
        self.lock_held = lock_held
        self.invalidated = False
        self.closed = False
        self.in_transaction = in_transaction
        self.commit_count = 0

    async def execute(self, statement, params=None):
        sql = str(statement)
        params = dict(params or {})
        self.calls.append((sql, params))
        if not self.in_transaction and (
            "SELECT" in sql.upper() or "SET " in sql.upper()
        ):
            # Mimic non-autocommit engines that begin an implicit transaction.
            self.in_transaction = True
        if "pg_advisory_unlock" in sql:
            if self.unlock_error is not None:
                raise self.unlock_error
            result = MagicMock()
            result.scalar = MagicMock(return_value=self.unlock_result)
            return result
        if "pg_locks" in sql:
            assert params.get("objsubid") == BIOAI_ADVISORY_LOCK_OBJSUBID
            result = MagicMock()
            result.scalar = MagicMock(return_value=self.lock_held)
            return result
        if "pg_advisory_lock" in sql or "lock_timeout" in sql:
            return MagicMock()
        if "statement_timeout" in sql and "SHOW" not in sql.upper():
            raise AssertionError(
                "dedicated lock connection must not SET statement_timeout"
            )
        return MagicMock()

    async def commit(self):
        self.calls.append(("COMMIT", {}))
        self.commit_count += 1
        self.in_transaction = False

    async def invalidate(self):
        self.calls.append(("INVALIDATE", {}))
        if self.invalidate_error is not None:
            raise self.invalidate_error
        self.invalidated = True

    async def close(self):
        self.calls.append(("CLOSE", {}))
        if self.close_error is not None:
            raise self.close_error
        self.closed = True


def _fake_engine(conn: _TrackingConn) -> MagicMock:
    engine = MagicMock()

    async def connect():
        return conn

    engine.connect = connect
    return engine


@pytest.mark.asyncio
async def test_mocked_successful_cleanup_unlocks_and_closes_same_connection():
    """MOCKED: healthy unlock + close path; yields RegistrationLockHandle."""
    conn = _TrackingConn(unlock_result=True)
    set_lock_engine_override(_fake_engine(conn))

    async with bioai_registration_lock(user_id=1, engagement_id=2) as held:
        assert isinstance(held, RegistrationLockHandle)
        assert held.connection is conn
        assert held.k1 == BIOAI_REGISTER_LOCK_NS
        assert held.k2 == advisory_participant_key(1, 2)
        await held.verify_held()
        assert conn.in_transaction is False
        assert any(
            params.get("objsubid") == BIOAI_ADVISORY_LOCK_OBJSUBID
            for sql, params in conn.calls
            if "pg_locks" in sql
        )

    sqls = [c[0] for c in conn.calls]
    assert any("lock_timeout" in s for s in sqls)
    assert any("pg_advisory_lock" in s for s in sqls)
    assert any("pg_advisory_unlock" in s for s in sqls)
    assert "INVALIDATE" not in sqls
    assert sqls[-1] == "CLOSE"
    assert conn.invalidated is False


@pytest.mark.asyncio
async def test_mocked_verify_held_commits_and_leaves_no_open_transaction():
    """MOCKED: ownership verification must end the SQLAlchemy transaction."""
    conn = _TrackingConn(lock_held=True)
    set_lock_engine_override(_fake_engine(conn))

    async with bioai_registration_lock(user_id=1, engagement_id=2) as held:
        conn.in_transaction = True
        before = conn.commit_count
        await held.verify_held()
        assert conn.commit_count > before
        assert conn.in_transaction is False


@pytest.mark.asyncio
async def test_mocked_verify_held_fails_closed_when_lock_missing():
    """MOCKED: verify_held raises LOCK_LOST with safe-retry marker."""
    conn = _TrackingConn(lock_held=False)
    set_lock_engine_override(_fake_engine(conn))

    async with bioai_registration_lock(user_id=1, engagement_id=2) as held:
        with pytest.raises(AppError) as caught:
            await held.verify_held()
    assert caught.value.error_code == "BIO_AI_REGISTRATION_LOCK_LOST"
    assert caught.value.details.get("request_may_have_reached_hostinger") is False
    assert caught.value.details.get("retryable") is True


@pytest.mark.asyncio
async def test_mocked_unlock_raises_invalidates_connection():
    """MOCKED: unlock exception → invalidate, not a healthy pool return."""
    conn = _TrackingConn(unlock_error=RuntimeError("unlock boom"))
    set_lock_engine_override(_fake_engine(conn))

    async with bioai_registration_lock(user_id=1, engagement_id=2):
        pass

    sqls = [c[0] for c in conn.calls]
    assert "INVALIDATE" in sqls
    assert conn.invalidated is True


@pytest.mark.asyncio
async def test_mocked_unlock_false_invalidates_connection():
    """MOCKED: pg_advisory_unlock returned false → invalidate."""
    conn = _TrackingConn(unlock_result=False)
    set_lock_engine_override(_fake_engine(conn))

    async with bioai_registration_lock(user_id=1, engagement_id=2):
        pass

    assert any(s == "INVALIDATE" for s, _ in conn.calls)
    assert conn.invalidated is True


@pytest.mark.asyncio
async def test_mocked_cancellation_during_acquisition_invalidates():
    """MOCKED: cancel outer task during lock acquire after connect → invalidate."""
    conn = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn))
    import modules.bioai_report.registration_lock as lock_mod

    acquire_started = asyncio.Event()

    async def lock_then_block(c, *, k1, k2):
        await c.execute(text("SELECT pg_advisory_lock(:k1, :k2)"), {"k1": k1, "k2": k2})
        acquire_started.set()
        await asyncio.sleep(60)

    original = lock_mod._pg_advisory_lock
    lock_mod._pg_advisory_lock = lock_then_block
    try:

        async def runner():
            async with bioai_registration_lock(user_id=3, engagement_id=4):
                pass

        task = asyncio.create_task(runner())
        await acquire_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        lock_mod._pg_advisory_lock = original

    assert conn.invalidated is True


@pytest.mark.asyncio
async def test_mocked_cancellation_during_body_propagates_and_releases():
    """MOCKED: CancelledError in registration body propagates after cleanup."""
    conn = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn))

    async def runner():
        async with bioai_registration_lock(user_id=11, engagement_id=12):
            await asyncio.sleep(60)

    task = asyncio.create_task(runner())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert any("pg_advisory_unlock" in s for s, _ in conn.calls)

    conn2 = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn2))
    async with bioai_registration_lock(user_id=11, engagement_id=12):
        pass


@pytest.mark.asyncio
async def test_mocked_repeated_outer_cancellation_during_cleanup_runs_once():
    """MOCKED: cancel outer task twice while cleanup runs — cleanup once only."""
    conn = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn))
    import modules.bioai_report.registration_lock as lock_mod

    cleanup_started = asyncio.Event()
    cleanup_continue = asyncio.Event()
    cleanup_calls = {"n": 0}
    original_cleanup = lock_mod._cleanup_lock_connection

    async def blocked_cleanup(*args, **kwargs):
        cleanup_calls["n"] += 1
        cleanup_started.set()
        await cleanup_continue.wait()
        return await original_cleanup(*args, **kwargs)

    lock_mod._cleanup_lock_connection = blocked_cleanup
    try:
        body_entered = asyncio.Event()

        async def runner():
            async with bioai_registration_lock(user_id=70, engagement_id=71):
                body_entered.set()
                await asyncio.sleep(60)

        task = asyncio.create_task(runner())
        await body_entered.wait()
        task.cancel()
        await cleanup_started.wait()

        process_lock = _process_locks[(70, 71)]
        assert process_lock.locked()
        assert cleanup_calls["n"] == 1

        # Second outer cancel while the same cleanup task is still running.
        task.cancel()
        await asyncio.sleep(0.02)
        assert cleanup_calls["n"] == 1
        assert process_lock.locked()

        cleanup_continue.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert cleanup_calls["n"] == 1
        assert not process_lock.locked()
    finally:
        cleanup_continue.set()
        lock_mod._cleanup_lock_connection = original_cleanup

    conn2 = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn2))
    async with bioai_registration_lock(user_id=70, engagement_id=71):
        pass


@pytest.mark.asyncio
async def test_mocked_body_exception_surfaces_when_cleanup_also_fails():
    """MOCKED: original body error is not replaced by cleanup failure."""
    conn = _TrackingConn(unlock_error=RuntimeError("unlock boom"))
    set_lock_engine_override(_fake_engine(conn))

    with pytest.raises(RuntimeError, match="body failed"):
        async with bioai_registration_lock(user_id=5, engagement_id=6):
            raise RuntimeError("body failed")


@pytest.mark.asyncio
async def test_mocked_process_lock_released_when_invalidate_raises():
    """MOCKED: invalidate failure must not skip process_lock.release()."""
    conn = _TrackingConn(
        unlock_error=RuntimeError("unlock boom"),
        invalidate_error=RuntimeError("invalidate boom"),
    )
    set_lock_engine_override(_fake_engine(conn))

    async with bioai_registration_lock(user_id=9, engagement_id=8):
        pass

    conn2 = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn2))
    async with bioai_registration_lock(user_id=9, engagement_id=8):
        pass


@pytest.mark.asyncio
async def test_mocked_pg_acquisition_failure_prevents_body_and_releases_process_lock():
    """MOCKED: fail-closed — body never runs; process lock released."""
    engine = MagicMock()

    async def connect_fail():
        raise RuntimeError("connection refused")

    engine.connect = connect_fail
    set_lock_engine_override(engine)

    body_ran = {"yes": False}
    with pytest.raises(AppError) as caught:
        async with bioai_registration_lock(user_id=9, engagement_id=8):
            body_ran["yes"] = True
    assert body_ran["yes"] is False
    assert caught.value.error_code == "BIO_AI_REGISTRATION_LOCK_UNAVAILABLE"

    conn = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn))
    async with bioai_registration_lock(user_id=9, engagement_id=8):
        pass


@pytest.mark.asyncio
async def test_mocked_process_lock_timeout_fails_closed(monkeypatch):
    """MOCKED: bounded in-process wait fails closed with 503."""
    monkeypatch.setattr(
        "modules.bioai_report.registration_lock._registration_lock_timeout_ms",
        lambda: 50,
    )
    conn = _TrackingConn()
    set_lock_engine_override(_fake_engine(conn))

    started = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with bioai_registration_lock(user_id=50, engagement_id=51):
            started.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await started.wait()
    with pytest.raises(AppError) as caught:
        async with bioai_registration_lock(user_id=50, engagement_id=51):
            pass
    assert caught.value.error_code == "BIO_AI_REGISTRATION_LOCK_UNAVAILABLE"
    assert caught.value.details.get("failure_class") == "process_lock_timeout"
    release.set()
    await task


@pytest.mark.asyncio
async def test_cleanup_helper_invalidates_on_unlock_false():
    """MOCKED: direct cleanup helper coverage."""
    conn = _TrackingConn(unlock_result=False)
    await _cleanup_lock_connection(
        conn,
        k1=BIOAI_REGISTER_LOCK_NS,
        k2=1,
        pg_held=True,
        acquisition_started=True,
        user_id=1,
        engagement_id=2,
    )
    assert conn.invalidated is True


@pytest.mark.asyncio
async def test_missing_participant_identity_fails_closed():
    with pytest.raises(AppError) as caught:
        async with bioai_registration_lock(user_id=None, engagement_id=1):
            pass
    assert caught.value.error_code == "BIO_AI_REGISTRATION_IDENTITY_REQUIRED"


def _explicit_test_database_url() -> str | None:
    """Only an explicit TEST_DATABASE_URL is allowed for real PG proofs."""
    return (os.getenv("TEST_DATABASE_URL") or "").strip() or None


def _cross_process_lock_holder(
    db_url: str,
    ready_ev: mp.synchronize.Event,
    release_ev: mp.synchronize.Event,
    key1: int,
    key2: int,
) -> None:
    async def _run() -> None:
        eng = create_async_engine(
            db_url,
            echo=False,
            poolclass=NullPool,
            isolation_level="AUTOCOMMIT",
        )
        conn = await eng.connect()
        try:
            await conn.execute(text("SET lock_timeout = '30s'"))
            await conn.execute(
                text("SELECT pg_advisory_lock(:k1, :k2)"),
                {"k1": key1, "k2": key2},
            )
            ready_ev.set()
            release_ev.wait(timeout=30)
            await conn.execute(
                text("SELECT pg_advisory_unlock(:k1, :k2)"),
                {"k1": key1, "k2": key2},
            )
        finally:
            await conn.close()
            await eng.dispose()

    asyncio.run(_run())


async def _use_production_lock_engine(monkeypatch, url: str) -> None:
    """Point the *production* lock-engine factory at the explicit test DB only."""
    from core.config import settings
    from modules.bioai_report.registration_lock import dispose_lock_engine

    set_lock_engine_override(None)
    await dispose_lock_engine()  # drop any engine cached with another URL
    monkeypatch.setattr(settings, "DATABASE_URL", url)


async def _pg_setting_ms(conn, name: str) -> int:
    """``pg_settings.setting`` for time GUCs is an integer in ms (unit-free)."""
    row = await conn.execute(
        text("SELECT setting, unit FROM pg_settings WHERE name = :n"), {"n": name}
    )
    setting, unit = row.one()
    assert unit == "ms", f"unexpected unit for {name}: {unit!r}"
    return int(setting)


async def _backend_state(probe_engine, pid: int) -> str | None:
    async with probe_engine.connect() as c:
        row = await c.execute(
            text("SELECT state FROM pg_stat_activity WHERE pid = :p"), {"p": pid}
        )
        return row.scalar()


async def _backend_exists(probe_engine, pid: int) -> bool:
    return (await _backend_state(probe_engine, pid)) is not None


async def _wait_backend_gone(probe_engine, pid: int, timeout_s: float = 5.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if not await _backend_exists(probe_engine, pid):
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.asyncio
async def test_integration_prepare_lock_connection_sets_session_lock_timeout(monkeypatch):
    """INTEGRATION: real ``_prepare_lock_connection`` on the production lock engine.

    Regression for ``SET lock_timeout = $1`` (PostgreSQL syntax error under
    asyncpg). Proves the value is applied, is session-scoped (survives later
    statements on the same connection) and does not appear on other sessions.
    """
    url = _explicit_test_database_url()
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL not set; skipping real _prepare_lock_connection proof"
        )
    from modules.bioai_report.registration_lock import (
        _prepare_lock_connection,
        dispose_lock_engine,
        get_lock_engine,
    )

    await _use_production_lock_engine(monkeypatch, url)
    try:
        engine = await get_lock_engine()
        assert isinstance(engine.sync_engine.pool, NullPool)
        conn = await engine.connect()
        try:
            assert await _pg_setting_ms(conn, "lock_timeout") == 0
            await _prepare_lock_connection(conn, lock_timeout_ms=45_000)
            # Session-scoped (is_local=false): still set on later statements.
            await conn.execute(text("SELECT 1"))
            assert await _pg_setting_ms(conn, "lock_timeout") == 45_000

            other = await engine.connect()
            try:
                assert await _pg_setting_ms(other, "lock_timeout") == 0
            finally:
                await other.close()
        finally:
            await conn.close()
    finally:
        await dispose_lock_engine()


@pytest.mark.asyncio
async def test_integration_pg_production_lock_two_connections(monkeypatch):
    """INTEGRATION: production lock engine + ``bioai_registration_lock`` vs a second PG session."""
    url = _explicit_test_database_url()
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL not set; refusing to use DATABASE_URL/.env for "
            "PostgreSQL advisory-lock integration evidence"
        )
    from core.config import settings
    from modules.bioai_report.registration_lock import dispose_lock_engine

    await _use_production_lock_engine(monkeypatch, url)
    monkeypatch.setattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", 45_000)
    set_process_lock_disabled_for_tests(True)
    uid, eid = 9001, 9002
    k1 = BIOAI_REGISTER_LOCK_NS
    k2 = advisory_participant_key(uid, eid)
    probe_engine = create_async_engine(
        url, echo=False, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with bioai_registration_lock(user_id=uid, engagement_id=eid) as handle:
            assert handle.k1 == k1
            assert handle.k2 == k2
            lock_pid = (
                await handle.connection.execute(text("SELECT pg_backend_pid()"))
            ).scalar()

            # lock_timeout was applied on this same physical connection, from
            # the shared deadline (slightly under the configured 45s).
            applied = await _pg_setting_ms(handle.connection, "lock_timeout")
            assert 40_000 < applied <= 45_000

            await handle.verify_held()

            # Ownership verification must not leave the session idle in transaction.
            assert await _backend_state(probe_engine, lock_pid) == "idle"

            async with probe_engine.connect() as probe:
                held_by = await probe.execute(
                    text(
                        "SELECT pid FROM pg_locks WHERE locktype = 'advisory' "
                        "AND classid = :k1 AND objid = :k2 AND objsubid = 2 AND granted"
                    ),
                    {"k1": k1, "k2": k2},
                )
                assert [r[0] for r in held_by] == [lock_pid]
                try_b = await probe.execute(
                    text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                    {"k1": k1, "k2": k2},
                )
                assert try_b.scalar() is False

        # Released: NullPool closed the session and another session can lock.
        assert await _wait_backend_gone(probe_engine, lock_pid)
        async with probe_engine.connect() as probe2:
            try_b2 = await probe2.execute(
                text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                {"k1": k1, "k2": k2},
            )
            assert try_b2.scalar() is True
            await probe2.execute(
                text("SELECT pg_advisory_unlock(:k1, :k2)"),
                {"k1": k1, "k2": k2},
            )
    finally:
        await dispose_lock_engine()
        await probe_engine.dispose()
        set_process_lock_disabled_for_tests(False)


@pytest.mark.asyncio
async def test_integration_lock_cannot_contaminate_shared_pool_session_settings(monkeypatch):
    """INTEGRATION: production lock-engine factory vs production API engine factory.

    Uses ``db.engine.create_api_engine`` (pool of exactly one connection, so any
    sharing would reuse the same backend) and the real ``get_lock_engine``.
    Detects regressions where the lock engine shares/pools connections with the
    API pool or where lock preparation leaks ``lock_timeout`` /
    ``statement_timeout`` into a pooled API session.
    """
    url = _explicit_test_database_url()
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL not set; skipping shared-pool contamination proof"
        )
    from core.config import settings
    from db.engine import create_api_engine
    from modules.bioai_report.registration_lock import dispose_lock_engine

    await _use_production_lock_engine(monkeypatch, url)
    monkeypatch.setattr(settings, "DATABASE_POOL_SIZE", 1)
    monkeypatch.setattr(settings, "DATABASE_MAX_OVERFLOW", 0)
    monkeypatch.setattr(settings, "DATABASE_STATEMENT_TIMEOUT_MS", 30_000)
    set_process_lock_disabled_for_tests(True)

    api_engine = create_api_engine()
    probe_engine = create_async_engine(
        url, echo=False, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with api_engine.connect() as api_conn:
            api_pid = (await api_conn.execute(text("SELECT pg_backend_pid()"))).scalar()
            assert await _pg_setting_ms(api_conn, "statement_timeout") == 30_000
            assert await _pg_setting_ms(api_conn, "lock_timeout") == 0

        async with bioai_registration_lock(user_id=9100, engagement_id=9101) as handle:
            await handle.verify_held()
            lock_pid = (
                await handle.connection.execute(text("SELECT pg_backend_pid()"))
            ).scalar()
            assert lock_pid != api_pid
            # Lock session must not inherit the API statement_timeout GUC.
            assert await _pg_setting_ms(handle.connection, "statement_timeout") == 0
            assert await _pg_setting_ms(handle.connection, "lock_timeout") > 0

            # API pool still serves its own (only) connection, untouched.
            async with api_engine.connect() as api_conn:
                assert (
                    await api_conn.execute(text("SELECT pg_backend_pid()"))
                ).scalar() == api_pid
                assert await _pg_setting_ms(api_conn, "lock_timeout") == 0

        # Lock connection was physically closed (NullPool), never pooled.
        assert await _wait_backend_gone(probe_engine, lock_pid)

        async with api_engine.connect() as api_conn:
            assert (
                await api_conn.execute(text("SELECT pg_backend_pid()"))
            ).scalar() == api_pid
            assert await _pg_setting_ms(api_conn, "statement_timeout") == 30_000
            assert await _pg_setting_ms(api_conn, "lock_timeout") == 0
            # No advisory lock left on the API session.
            leftover = await api_conn.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid()"
                )
            )
            assert leftover.scalar() == 0
    finally:
        await dispose_lock_engine()
        await api_engine.dispose()
        await probe_engine.dispose()
        set_process_lock_disabled_for_tests(False)


@pytest.mark.asyncio
async def test_integration_cross_process_advisory_lock_optional():
    """INTEGRATION (optional cross-process): module-scope target for spawn/forkserver."""
    url = _explicit_test_database_url()
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL not set; skipping cross-process PostgreSQL lock test"
        )

    k1 = BIOAI_REGISTER_LOCK_NS
    k2 = advisory_participant_key(9101, 9102)
    ctx = mp.get_context("spawn")
    ready = ctx.Event()
    release = ctx.Event()

    proc = ctx.Process(
        target=_cross_process_lock_holder,
        args=(url, ready, release, k1, k2),
    )
    proc.start()
    try:
        assert ready.wait(timeout=30), "child did not acquire lock"
        engine = create_async_engine(
            url, echo=False, poolclass=NullPool, isolation_level="AUTOCOMMIT"
        )
        conn = await engine.connect()
        try:
            blocked = await conn.execute(
                text("SELECT pg_try_advisory_lock(:k1, :k2)"),
                {"k1": k1, "k2": k2},
            )
            assert blocked.scalar() is False
        finally:
            await conn.close()
            await engine.dispose()
        release.set()
        proc.join(timeout=30)
        assert proc.exitcode == 0
    finally:
        if proc.is_alive():
            release.set()
            proc.terminate()
            proc.join(timeout=5)
