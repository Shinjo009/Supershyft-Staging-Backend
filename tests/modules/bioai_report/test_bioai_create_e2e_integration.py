"""M5: end-to-end Bio-AI create path on real PostgreSQL.

Runs ``register_permanent_bio_ai_report_url`` with the production advisory lock,
the production uncertain-audit cutover check, real ``integration_sync_logs``
rows written on isolated sessions, and real IHR persistence through the same
helper production callers use.

Faked: the Hostinger HTTP client, the boto3 S3 upload, and the report-content
engine (``BioReportService`` / trend embedding), which only builds the JSON body.

Requires an explicit disposable ``TEST_DATABASE_URL`` (the project conftest
migrates and seeds it). Skipped otherwise; never falls back to ``DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import os
import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from core.config import settings
from core.exceptions import AppError

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="needs an explicit disposable TEST_DATABASE_URL (no fallback)",
)

BASE_URL = "https://bio-ai-reports.supershyft.com"
ENGAGEMENT_ID = 1  # created by _ensure_test_engagement
PDF_BYTES = b"%PDF-1.7\n" + b"0" * 2048


# ── fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
async def e2e(monkeypatch, test_db_session):
    from modules.bioai_report import pdf_registration, registration_lock, uncertain_cutover

    test_url = os.environ["TEST_DATABASE_URL"]
    # The production lock engine and isolated audit sessions read DATABASE_URL,
    # which the conftest set from TEST_DATABASE_URL. Refuse anything else.
    assert settings.DATABASE_URL == test_url

    # Real implementations must be wired in (the test is meaningless with fakes).
    assert pdf_registration.bioai_registration_lock is registration_lock.bioai_registration_lock
    assert (
        pdf_registration.require_uncertain_audit_cutover_for_create
        is uncertain_cutover.require_uncertain_audit_cutover_for_create
    )

    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", BASE_URL)
    monkeypatch.setattr(
        settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "2020-01-01T00:00:00+00:00"
    )
    monkeypatch.setattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", 120_000)

    class _Trend:
        async def embed_for_assessment_instance(self, db, *, assessment_instance_id, report_payload):
            return []

    monkeypatch.setattr(
        "modules.bioai_report.report_engine.api.dependencies.get_bioai_trend_service",
        lambda: _Trend(),
    )

    registration_lock.set_lock_engine_override(None)
    registration_lock.set_process_lock_disabled_for_tests(False)
    registration_lock.reset_process_locks_for_tests()
    await registration_lock.dispose_lock_engine()

    probe = create_async_engine(test_url, poolclass=NullPool)
    s3 = _FakeS3()
    monkeypatch.setattr("modules.reports.report_s3_storage.upload_report_pdf", s3.upload)
    try:
        yield _Env(test_db_session, probe, s3)
    finally:
        s3.release.set()
        registration_lock.set_process_lock_disabled_for_tests(False)
        registration_lock.reset_process_locks_for_tests()
        await registration_lock.dispose_lock_engine()
        await probe.dispose()


class _FakeS3:
    """Stands in for the boto3 put_object (runs in the worker thread)."""

    def __init__(self) -> None:
        self.fail = False
        self.block = False
        self.started = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.uploads: list[str] = []

    def upload(self, payload: bytes, key: str) -> str:
        from modules.reports.report_s3_storage import ReportS3StorageError

        self.started.set()
        if self.block:
            self.release.wait(10)
        try:
            if self.fail:
                raise ReportS3StorageError("simulated S3 outage")
            self.uploads.append(key)
            return key
        finally:
            self.finished.set()


class _FakeHostinger:
    def __init__(self, slug: str) -> None:
        self.slug = slug
        self.calls = 0
        self.gate: asyncio.Event | None = None
        self.entered = asyncio.Event()
        self.error: Exception | None = None

    async def register_report_pdf(self, payload):
        from modules.bioai_report.client import BioAiPdfResult

        self.calls += 1
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return BioAiPdfResult(pdf_bytes=PDF_BYTES, slug=self.slug, report_url=None)

    async def register_report(self, payload):
        raise AssertionError("JSON create must not run when the PDF route works")


class _ReportEngine:
    async def generate_for_assessment_instance(self, *, assessment_instance_id, db):
        class _Report:
            def to_dict(self):
                return {"patient": {"name": "E2E"}, "report_metadata": {"record_id": "R-E2E"}}

        return _Report()


class _Env:
    def __init__(self, db, probe, s3) -> None:
        self.db = db
        self.probe = probe
        self.s3 = s3

    async def seed(self, *, user_id: int, instance_id: int) -> None:
        from modules.assessments.models import AssessmentInstance, AssessmentPackage
        from modules.users.models import User
        from tests.modules.questionnaire.test_questionnaire_user_routes import _ensure_test_engagement

        await _ensure_test_engagement(self.db)
        await self.db.merge(
            AssessmentPackage(
                package_id=9950,
                package_code="e2e-bioai",
                display_name="E2E MetSights Pro",
                assessment_type_code="2",
                status="active",
            )
        )
        await self.db.merge(
            User(
                user_id=user_id,
                age=30,
                phone=f"{user_id}00000"[:15],
                email=f"e2e{user_id}@example.com",
                first_name="E2E",
                last_name="BioAI",
                gender="female",
                status="active",
                is_participant=True,
            )
        )
        await self.db.merge(
            AssessmentInstance(
                assessment_instance_id=instance_id,
                user_id=user_id,
                package_id=9950,
                engagement_id=ENGAGEMENT_ID,
                status="completed",
            )
        )
        await self.db.commit()

    async def register(self, hostinger, *, user_id: int, instance_id: int, db=None):
        from modules.bioai_report.pdf_registration import register_permanent_bio_ai_report_url

        return await register_permanent_bio_ai_report_url(
            db or self.db,
            assessment_instance_id=instance_id,
            engagement_id=ENGAGEMENT_ID,
            user_id=user_id,
            bio_report_service=_ReportEngine(),
            bio_ai_reports_client=hostinger,
        )

    async def persist(self, result, *, user_id: int, instance_id: int) -> None:
        """What production callers do after a successful register."""
        from modules.reports.report_timestamps import apply_bioai_permanent_report_result
        from modules.reports.repository import ReportsRepository

        repo = ReportsRepository()
        ihr = await repo.get_or_create_individual_report_by_assessment(
            self.db,
            user_id=user_id,
            engagement_id=ENGAGEMENT_ID,
            assessment_instance_id=instance_id,
        )
        apply_bioai_permanent_report_result(ihr, result)
        await repo.update_individual_report(self.db, ihr)
        await self.db.commit()

    async def ihr_row(self, instance_id: int):
        async with self.probe.connect() as conn:
            row = await conn.execute(
                text(
                    "SELECT report_url, report_s3_key FROM individual_health_report "
                    "WHERE assessment_instance_id = :i"
                ),
                {"i": instance_id},
            )
            return row.one_or_none()

    async def audits(self, user_id: int) -> list[tuple[str, str]]:
        from modules.audit.models import IntegrationSyncLog

        # Through the model column so the stored status code is decoded.
        async with self.probe.connect() as conn:
            rows = await conn.execute(
                select(IntegrationSyncLog.api_endpoint_url, IntegrationSyncLog.status)
                .where(IntegrationSyncLog.provider == "bio_ai_reports")
                .where(IntegrationSyncLog.user_id == user_id)
                .order_by(IntegrationSyncLog.sync_log_id)
            )
            return [(r[0], r[1]) for r in rows.all()]

    async def lock_rows(self, user_id: int) -> list[tuple[int, bool]]:
        from modules.bioai_report.registration_lock import (
            BIOAI_REGISTER_LOCK_NS,
            advisory_participant_key,
        )

        key = advisory_participant_key(user_id, ENGAGEMENT_ID)
        async with self.probe.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT pid, granted FROM pg_locks WHERE locktype = 'advisory' "
                    "AND classid = :ns AND objid = :key AND objsubid = 2"
                ),
                {"ns": BIOAI_REGISTER_LOCK_NS, "key": key},
            )
            return [(int(r[0]), bool(r[1])) for r in rows.all()]

    async def try_lock_from_other_connection(self, user_id: int) -> bool:
        from modules.bioai_report.registration_lock import (
            BIOAI_REGISTER_LOCK_NS,
            advisory_participant_key,
        )

        key = advisory_participant_key(user_id, ENGAGEMENT_ID)
        async with self.probe.connect() as conn:
            got = (
                await conn.execute(
                    text("SELECT pg_try_advisory_lock(:ns, :key)"),
                    {"ns": BIOAI_REGISTER_LOCK_NS, "key": key},
                )
            ).scalar()
            if got:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:ns, :key)"),
                    {"ns": BIOAI_REGISTER_LOCK_NS, "key": key},
                )
            return bool(got)

    async def assert_lock_released(self, user_id: int) -> None:
        for _ in range(50):
            if not await self.lock_rows(user_id):
                break
            await asyncio.sleep(0.05)
        assert await self.lock_rows(user_id) == []
        assert await self.try_lock_from_other_connection(user_id) is True


def _register_pdf_endpoint() -> str:
    from modules.bioai_report.pdf_registration import bioreport_register_pdf_endpoint

    return bioreport_register_pdf_endpoint()


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)


# ── 6. success persists URL, S3 key and success audit; lock released ───────


@pytest.mark.asyncio
async def test_create_success_persists_url_key_and_audit(e2e):
    uid, iid = 99501, 99502
    await e2e.seed(user_id=uid, instance_id=iid)
    hostinger = _FakeHostinger("e2e-ok")

    result = await e2e.register(hostinger, user_id=uid, instance_id=iid)
    await e2e.persist(result, user_id=uid, instance_id=iid)

    assert hostinger.calls == 1
    assert result.report_url == f"{BASE_URL}/r/e2e-ok"
    assert result.s3_key == "bioai/e2e-ok.pdf" and result.s3_refreshed is True
    assert e2e.s3.uploads == ["bioai/e2e-ok.pdf"]
    assert tuple(await e2e.ihr_row(iid)) == (f"{BASE_URL}/r/e2e-ok", "bioai/e2e-ok.pdf")
    audits = await e2e.audits(uid)
    assert (_register_pdf_endpoint(), "success") in audits
    assert all(status == "success" for _, status in audits)
    await e2e.assert_lock_released(uid)


# ── 7. S3 failure keeps legacy URL; no duplicate Hostinger create ──────────


@pytest.mark.asyncio
async def test_s3_failure_keeps_legacy_url_and_never_creates_twice(e2e):
    uid, iid = 99511, 99512
    await e2e.seed(user_id=uid, instance_id=iid)
    e2e.s3.fail = True
    hostinger = _FakeHostinger("e2e-s3down")

    result = await e2e.register(hostinger, user_id=uid, instance_id=iid)
    await e2e.persist(result, user_id=uid, instance_id=iid)
    assert result.report_url == f"{BASE_URL}/r/e2e-s3down"
    assert result.s3_key is None and result.s3_refreshed is False
    assert tuple(await e2e.ihr_row(iid)) == (f"{BASE_URL}/r/e2e-s3down", None)
    await e2e.assert_lock_released(uid)

    # A later attempt reuses the registered report instead of creating another.
    e2e.s3.fail = False
    again = await e2e.register(hostinger, user_id=uid, instance_id=iid)
    assert again.report_url == f"{BASE_URL}/r/e2e-s3down"
    assert hostinger.calls == 1
    register_rows = [a for a in await e2e.audits(uid) if a[0] == _register_pdf_endpoint()]
    assert register_rows == [(_register_pdf_endpoint(), "success")]


# ── 8. uncertain / pending audit rows block another create ─────────────────


async def _insert_register_audit(e2e, *, user_id: int, status: str, created_at=None, response=None):
    from modules.audit.models import IntegrationSyncLog

    row = IntegrationSyncLog(
        provider="bio_ai_reports",
        api_endpoint_url=_register_pdf_endpoint(),
        user_id=user_id,
        engagement_id=ENGAGEMENT_ID,
        status=status,
        request_payload={"note": "prior attempt"},
        response_payload=response,
    )
    if created_at is not None:
        row.created_at = created_at
    e2e.db.add(row)
    await e2e.db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "response"),
    [
        ("pending", None),
        (
            "failed",
            {"error_code": "BIO_AI_REPORTS_ERROR", "details": {"request_may_have_reached_hostinger": True}},
        ),
    ],
)
async def test_uncertain_prior_attempt_blocks_create(e2e, status, response):
    from modules.bioai_report.pdf_registration import BIO_AI_REPORTS_RECONCILIATION_REQUIRED

    uid, iid = 99521, 99522
    await e2e.seed(user_id=uid, instance_id=iid)
    await _insert_register_audit(e2e, user_id=uid, status=status, response=response)
    hostinger = _FakeHostinger("e2e-blocked")

    with pytest.raises(AppError) as excinfo:
        await e2e.register(hostinger, user_id=uid, instance_id=iid)
    assert excinfo.value.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED
    assert hostinger.calls == 0
    assert await e2e.ihr_row(iid) is None
    await e2e.assert_lock_released(uid)


@pytest.mark.asyncio
async def test_pre_cutover_pending_row_does_not_block_but_post_cutover_does(e2e, monkeypatch):
    """Uses the real cutover comparison: same row, two cutover settings."""
    from modules.bioai_report.pdf_registration import BIO_AI_REPORTS_RECONCILIATION_REQUIRED

    uid, iid = 99531, 99532
    await e2e.seed(user_id=uid, instance_id=iid)
    await _insert_register_audit(
        e2e, user_id=uid, status="pending", created_at=datetime(2019, 6, 1, tzinfo=timezone.utc)
    )
    monkeypatch.setattr(
        settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "2019-01-01T00:00:00+00:00"
    )
    with pytest.raises(AppError) as excinfo:
        await e2e.register(_FakeHostinger("x"), user_id=uid, instance_id=iid)
    assert excinfo.value.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED

    monkeypatch.setattr(
        settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "2020-01-01T00:00:00+00:00"
    )
    hostinger = _FakeHostinger("e2e-legacy-ok")
    result = await e2e.register(hostinger, user_id=uid, instance_id=iid)
    assert hostinger.calls == 1 and result.report_url.endswith("/r/e2e-legacy-ok")


@pytest.mark.asyncio
async def test_future_cutover_blocks_create_against_database_now(e2e, monkeypatch):
    from modules.bioai_report.uncertain_cutover import BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE

    uid, iid = 99541, 99542
    await e2e.seed(user_id=uid, instance_id=iid)
    monkeypatch.setattr(
        settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "2999-01-01T00:00:00+00:00"
    )
    hostinger = _FakeHostinger("never")
    with pytest.raises(AppError) as excinfo:
        await e2e.register(hostinger, user_id=uid, instance_id=iid)
    assert excinfo.value.error_code == BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE
    assert hostinger.calls == 0
    await e2e.assert_lock_released(uid)


# ── 9. a second connection cannot enter the participant critical section ───


@pytest.mark.asyncio
async def test_second_connection_waits_then_reuses_first_report(e2e):
    from db.session import AsyncSessionLocal
    from modules.bioai_report import registration_lock

    uid, iid = 99551, 99552
    await e2e.seed(user_id=uid, instance_id=iid)
    # PostgreSQL alone must serialise: no in-process lock help.
    registration_lock.set_process_lock_disabled_for_tests(True)
    hostinger = _FakeHostinger("e2e-first")
    hostinger.gate = asyncio.Event()

    async def run(session_factory):
        async with session_factory() as session:
            return await e2e.register(hostinger, user_id=uid, instance_id=iid, db=session)

    first = asyncio.create_task(run(AsyncSessionLocal))
    await asyncio.wait_for(hostinger.entered.wait(), 10)

    # Inside the critical section: one granted advisory lock on a backend that
    # is not ours, and no other connection can take it.
    held = await e2e.lock_rows(uid)
    assert len([r for r in held if r[1]]) == 1
    assert await e2e.try_lock_from_other_connection(uid) is False

    second = asyncio.create_task(run(AsyncSessionLocal))
    for _ in range(100):  # second must be queued on PostgreSQL, not running
        if any(not granted for _, granted in await e2e.lock_rows(uid)):
            break
        await asyncio.sleep(0.05)
    assert any(not granted for _, granted in await e2e.lock_rows(uid))
    assert hostinger.calls == 1 and not second.done()

    hostinger.gate.set()
    first_result = await asyncio.wait_for(first, 15)
    second_result = await asyncio.wait_for(second, 15)
    assert first_result.report_url == second_result.report_url == f"{BASE_URL}/r/e2e-first"
    assert hostinger.calls == 1  # second saw the committed success audit and reused it
    await e2e.assert_lock_released(uid)


@pytest.mark.asyncio
async def test_lock_timeout_when_other_connection_holds_lock(e2e, monkeypatch):
    from modules.bioai_report.registration_lock import (
        BIOAI_REGISTER_LOCK_NS,
        advisory_participant_key,
    )

    uid, iid = 99561, 99562
    await e2e.seed(user_id=uid, instance_id=iid)
    monkeypatch.setattr(settings, "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", 1000)
    key = advisory_participant_key(uid, ENGAGEMENT_ID)
    holder = await e2e.probe.connect()
    try:
        await holder.execute(text("SELECT pg_advisory_lock(:ns, :k)"), {"ns": BIOAI_REGISTER_LOCK_NS, "k": key})
        hostinger = _FakeHostinger("never")
        with pytest.raises(AppError) as excinfo:
            await e2e.register(hostinger, user_id=uid, instance_id=iid)
        assert excinfo.value.status_code == 503
        assert excinfo.value.error_code == "BIO_AI_REGISTRATION_LOCK_UNAVAILABLE"
        assert hostinger.calls == 0
        assert await e2e.audits(uid) == []  # nothing ran inside the section
    finally:
        await holder.execute(text("SELECT pg_advisory_unlock_all()"))
        await holder.close()
    await e2e.assert_lock_released(uid)


# ── 10. lock cleanup after failure and cancellation ─────────────────────────


@pytest.mark.asyncio
async def test_lock_released_after_hostinger_failure_and_retry_blocked(e2e):
    from modules.bioai_report.pdf_registration import BIO_AI_REPORTS_RECONCILIATION_REQUIRED

    uid, iid = 99571, 99572
    await e2e.seed(user_id=uid, instance_id=iid)
    hostinger = _FakeHostinger("e2e-fail")
    hostinger.error = AppError(
        status_code=502,
        error_code="BIO_AI_REPORTS_ERROR",
        message="upstream 500",
        details={"upstream_status": 500, "request_may_have_reached_hostinger": True},
    )
    with pytest.raises(AppError):
        await e2e.register(hostinger, user_id=uid, instance_id=iid)
    await e2e.assert_lock_released(uid)
    assert (_register_pdf_endpoint(), "failed") in await e2e.audits(uid)

    # The failed attempt may exist remotely: the next automatic create is blocked.
    hostinger.error = None
    with pytest.raises(AppError) as excinfo:
        await e2e.register(hostinger, user_id=uid, instance_id=iid)
    assert excinfo.value.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED
    assert hostinger.calls == 1


@pytest.mark.asyncio
async def test_lock_released_after_cancellation_during_hostinger_call(e2e):
    uid, iid = 99581, 99582
    await e2e.seed(user_id=uid, instance_id=iid)
    hostinger = _FakeHostinger("e2e-cancel")
    hostinger.gate = asyncio.Event()
    task = asyncio.create_task(e2e.register(hostinger, user_id=uid, instance_id=iid))
    await asyncio.wait_for(hostinger.entered.wait(), 10)
    assert len(await e2e.lock_rows(uid)) == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await e2e.assert_lock_released(uid)
    # Cancelled create is recorded as possibly reaching Hostinger.
    assert (_register_pdf_endpoint(), "failed") in await e2e.audits(uid)


@pytest.mark.asyncio
async def test_cancel_during_s3_upload_holds_lock_until_upload_finishes(e2e):
    uid, iid = 99591, 99592
    await e2e.seed(user_id=uid, instance_id=iid)
    e2e.s3.block = True
    hostinger = _FakeHostinger("e2e-upload-cancel")
    task = asyncio.create_task(e2e.register(hostinger, user_id=uid, instance_id=iid))
    await _wait_for(e2e.s3.started.is_set, 10)

    task.cancel()
    await asyncio.sleep(0.3)
    # The upload worker is still writing: the lock must still be held.
    assert not e2e.s3.finished.is_set()
    assert len([r for r in await e2e.lock_rows(uid) if r[1]]) == 1
    assert await e2e.try_lock_from_other_connection(uid) is False

    e2e.s3.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 15)
    assert e2e.s3.finished.is_set()
    await e2e.assert_lock_released(uid)
