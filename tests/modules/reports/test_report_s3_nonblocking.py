"""H2: S3 operations must not block the asyncio event loop.

Proves the shared boto3 client has bounded timeouts/retries, that every async
S3 path runs boto3 in a worker thread while other coroutines keep running,
that existing fallbacks are unchanged, and that the Bio-AI registration lock is
still held during the upload and released on S3 failure or cancellation.

Mocked tests use no network. The PostgreSQL lock test runs only with an
explicit ``TEST_DATABASE_URL`` and is otherwise skipped (not counted as evidence).
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.config import settings
from core.exceptions import AppError
from modules.bioai_report.client import BioAiPdfResult
from modules.bioai_report.registration_lock import (
    BIOAI_REGISTER_LOCK_NS,
    _process_locks,
    advisory_participant_key,
    reset_process_locks_for_tests,
    set_lock_engine_override,
)
from modules.reports import report_s3_storage as storage
from modules.reports.report_s3_storage import ReportS3StorageError

PDF = b"%PDF-1.7\nnon-blocking test"
SLUG = "h2-nonblocking-slug"
BASE = "https://bio-ai-reports.supershyft.com"
LEGACY_URL = f"{BASE}/r/{SLUG}"
BLOCK_SECONDS = 0.3


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _Ticker:
    """Counts event-loop ticks; a blocked loop produces no ticks."""

    def __init__(self) -> None:
        self.count = 0
        self._task: asyncio.Task | None = None

    async def _run(self) -> None:
        while True:
            self.count += 1
            await asyncio.sleep(0.005)

    def __enter__(self) -> "_Ticker":
        self._task = asyncio.get_running_loop().create_task(self._run())
        return self

    def __exit__(self, *exc) -> None:
        assert self._task is not None
        self._task.cancel()


class _BlockingCall:
    """Sync stand-in for a slow boto3 call; records thread and loop progress."""

    def __init__(self, ticker: _Ticker | None = None, *, result=None, error=None):
        self.ticker = ticker
        self.result = result
        self.error = error
        self.thread_id: int | None = None
        self.ticks_during: int | None = None
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.thread_id = threading.get_ident()
        start = self.ticker.count if self.ticker else 0
        time.sleep(BLOCK_SECONDS)  # deliberately blocking, like a stalled socket
        if self.ticker is not None:
            self.ticks_during = self.ticker.count - start
        if self.error is not None:
            raise self.error
        return self.result


def _assert_ran_off_loop(call: _BlockingCall, loop_thread_id: int) -> None:
    assert call.calls == 1
    assert call.thread_id is not None
    assert call.thread_id != loop_thread_id, "boto3 call ran on the event-loop thread"
    # ~60 ticks are possible in 0.3s; a blocked loop would give 0.
    assert call.ticks_during is not None and call.ticks_during >= 5, (
        f"event loop made no progress during S3 call (ticks={call.ticks_during})"
    )


@pytest.fixture(autouse=True)
def _reset_lock_state():
    reset_process_locks_for_tests()
    yield
    reset_process_locks_for_tests()


# ---------------------------------------------------------------------------
# 1. boto3 client configuration
# ---------------------------------------------------------------------------


class _FakeSession:
    created = 0
    client_kwargs: list[dict] = []

    def __init__(self) -> None:
        type(self).created += 1

    def client(self, service, **kwargs):
        time.sleep(0.02)  # widen the race window for concurrent creation
        type(self).client_kwargs.append({"service": service, **kwargs})
        return object()


@pytest.fixture
def fake_boto_session(monkeypatch):
    import boto3

    _FakeSession.created = 0
    _FakeSession.client_kwargs = []
    monkeypatch.setattr(storage, "_s3_client", None)
    monkeypatch.setattr(boto3.session, "Session", _FakeSession)
    monkeypatch.setattr(settings, "REPORTS_S3_REGION", "ap-south-1")
    return _FakeSession


def test_s3_client_uses_bounded_timeouts_and_standard_retries(fake_boto_session):
    client = storage._get_s3_client()
    assert storage._get_s3_client() is client  # cached

    assert fake_boto_session.created == 1
    kwargs = fake_boto_session.client_kwargs[0]
    assert kwargs["service"] == "s3"
    assert kwargs["region_name"] == "ap-south-1"
    config = kwargs["config"]
    assert config.connect_timeout == 5
    assert config.read_timeout == 15
    assert config.retries == {"mode": "standard", "total_max_attempts": 3}
    # No static credentials are passed (IAM role / default chain only).
    assert "aws_access_key_id" not in kwargs
    assert "aws_secret_access_key" not in kwargs


def test_s3_client_creation_is_thread_safe(fake_boto_session):
    results: list = []
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait()
        results.append(storage._get_s3_client())

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert fake_boto_session.created == 1
    assert len(results) == 12
    assert all(r is results[0] for r in results)


# ---------------------------------------------------------------------------
# 2. Storage async wrappers
# ---------------------------------------------------------------------------


@pytest.fixture
def s3_settings(monkeypatch):
    monkeypatch.setattr(settings, "REPORTS_S3_BUCKET", "test-private-reports")
    monkeypatch.setattr(settings, "REPORTS_S3_MAX_PDF_MB", 25)


@pytest.mark.asyncio
async def test_upload_async_runs_off_loop_and_loop_progresses(monkeypatch, s3_settings):
    loop_thread = threading.get_ident()
    client = MagicMock()
    with _Ticker() as ticker:
        client.put_object = _BlockingCall(ticker)
        monkeypatch.setattr(storage, "_get_s3_client", lambda: client)
        key = await storage.upload_report_pdf_async(PDF, "blood/abc.pdf")

    assert key == "blood/abc.pdf"
    _assert_ran_off_loop(client.put_object, loop_thread)


@pytest.mark.asyncio
async def test_download_async_runs_off_loop_and_loop_progresses(monkeypatch, s3_settings):
    loop_thread = threading.get_ident()
    body = MagicMock()
    client = MagicMock()
    with _Ticker() as ticker:
        body.read = _BlockingCall(ticker, result=PDF)
        client.get_object = MagicMock(return_value={"Body": body})
        monkeypatch.setattr(storage, "_get_s3_client", lambda: client)
        payload = await storage.download_report_pdf_async("bioai/abc.pdf")

    assert payload == PDF
    _assert_ran_off_loop(body.read, loop_thread)


@pytest.mark.asyncio
async def test_async_wrappers_preserve_storage_errors(monkeypatch, s3_settings):
    client = MagicMock()
    client.put_object = _BlockingCall(error=RuntimeError("s3 down"))
    client.get_object = _BlockingCall(error=RuntimeError("s3 down"))
    monkeypatch.setattr(storage, "_get_s3_client", lambda: client)

    with pytest.raises(ReportS3StorageError):
        await storage.upload_report_pdf_async(PDF, "blood/abc.pdf")
    with pytest.raises(ReportS3StorageError):
        await storage.download_report_pdf_async("blood/abc.pdf")
    # Validation errors still surface unchanged (no S3 call made).
    with pytest.raises(ValueError):
        await storage.upload_report_pdf_async(PDF, "other/abc.pdf")


# ---------------------------------------------------------------------------
# 3. Blood archival
# ---------------------------------------------------------------------------


@pytest.fixture
def blood_archive_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "BLOOD_REPORTS_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "BLOOD_REPORTS_BASE_URL", "https://supershyft.com/reports")
    monkeypatch.setattr(settings, "BLOOD_REPORTS_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(settings, "BLOOD_REPORTS_MAX_MB", 5)

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=PDF)

    transport = httpx.MockTransport(_handler)
    original_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return original_client(*args, **kwargs)

    monkeypatch.setattr("modules.reports.blood_report_archival.httpx.AsyncClient", _client)
    return tmp_path


@pytest.mark.asyncio
async def test_blood_archival_s3_upload_off_loop(monkeypatch, blood_archive_env):
    from modules.reports.blood_report_archival import archive_blood_report_pdf_with_s3

    loop_thread = threading.get_ident()
    with _Ticker() as ticker:
        upload = _BlockingCall(ticker, result="blood/stub.pdf")
        monkeypatch.setattr(storage, "upload_report_pdf", upload)
        result = await archive_blood_report_pdf_with_s3(
            "https://healthians.example/report.pdf", assessment_instance_id=7
        )

    _assert_ran_off_loop(upload, loop_thread)
    assert result.s3_key == "blood/stub.pdf"
    assert result.url.startswith("https://supershyft.com/reports/")


@pytest.mark.asyncio
async def test_blood_archival_s3_failure_keeps_local_archive_and_legacy_url(
    monkeypatch, blood_archive_env
):
    from modules.reports.blood_report_archival import archive_blood_report_pdf_with_s3

    upload = _BlockingCall(error=ReportS3StorageError("s3 down"))
    monkeypatch.setattr(storage, "upload_report_pdf", upload)
    result = await archive_blood_report_pdf_with_s3(
        "https://healthians.example/report.pdf", assessment_instance_id=8
    )

    assert upload.calls == 1
    assert result.s3_key is None
    filename = result.url.rsplit("/", 1)[-1]
    assert (blood_archive_env / filename).read_bytes() == PDF


# ---------------------------------------------------------------------------
# 4. Email attachments
# ---------------------------------------------------------------------------


@pytest.fixture
def email_dispatch(monkeypatch):
    async def fake_persist(**kwargs):
        return 1

    async def fake_finalize(**kwargs):
        return None

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.persist_integration_sync_log_isolated",
        fake_persist,
    )
    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.finalize_integration_sync_log_isolated",
        fake_finalize,
    )
    captured: dict = {}

    async def fake_send_email(**kwargs):
        captured.update(kwargs)
        return {"status": "sent"}

    monkeypatch.setattr("modules.notifications.direct_dispatch.send_email", fake_send_email)
    return captured


def _email_member(legacy: str, key: str) -> dict:
    from modules.notifications.email_report_attachments import MEMBER_ATTACHMENT_SPECS_KEY

    return {
        "first_name": "Asha",
        "email": "asha@example.com",
        "blood_report_url": legacy,
        MEMBER_ATTACHMENT_SPECS_KEY: [
            {"s3_key": key, "filename": "blood-report.pdf", "legacy_url": legacy},
        ],
    }


def _email_service():
    from modules.notifications.models import NotificationService

    return NotificationService(
        service_key="blood-email",
        display_name="Blood Email",
        channel="email",
        email_subject="Blood report",
        email_body="URL: {{report.blood_report_url}}",
        is_active=True,
    )


LEGACY_BLOOD = "https://supershyft.com/reports/AaAaAaAaAaAaAaAa.pdf"
KEY_BLOOD = "blood/AaAaAaAaAaAaAaAa.pdf"


@pytest.mark.asyncio
async def test_email_attachment_download_off_loop(monkeypatch, email_dispatch):
    from modules.notifications.direct_dispatch import DirectNotificationDispatch

    loop_thread = threading.get_ident()
    with _Ticker() as ticker:
        download = _BlockingCall(ticker, result=PDF)
        monkeypatch.setattr(
            "modules.notifications.email_report_attachments.download_report_pdf", download
        )
        result = await DirectNotificationDispatch().deliver_batch(
            svc=_email_service(),
            notification_id=1,
            members=[_email_member(LEGACY_BLOOD, KEY_BLOOD)],
        )

    _assert_ran_off_loop(download, loop_thread)
    assert result.status == "sent"
    assert [a.content for a in email_dispatch["attachments"]] == [PDF]
    assert LEGACY_BLOOD not in email_dispatch["body_text"]


@pytest.mark.asyncio
async def test_email_attachment_s3_failure_keeps_legacy_url(monkeypatch, email_dispatch):
    from modules.notifications.direct_dispatch import DirectNotificationDispatch

    download = _BlockingCall(error=ReportS3StorageError("s3 down"))
    monkeypatch.setattr(
        "modules.notifications.email_report_attachments.download_report_pdf", download
    )
    result = await DirectNotificationDispatch().deliver_batch(
        svc=_email_service(),
        notification_id=2,
        members=[_email_member(LEGACY_BLOOD, KEY_BLOOD)],
    )

    assert download.calls == 1
    assert result.status == "sent"
    assert email_dispatch["attachments"] == []
    assert LEGACY_BLOOD in email_dispatch["body_text"]


@pytest.mark.asyncio
async def test_email_without_attachment_specs_does_not_use_thread(monkeypatch):
    from modules.notifications import email_report_attachments as mod

    def _fail(*args, **kwargs):
        raise AssertionError("to_thread must not be used without attachment specs")

    monkeypatch.setattr(mod.asyncio, "to_thread", _fail)
    result = await mod.resolve_email_report_attachments_async(None)
    assert result.attachments == []


# ---------------------------------------------------------------------------
# 5. Bio-AI registration: upload inside the real lock, off the loop
# ---------------------------------------------------------------------------


class _LockConn:
    """Fake dedicated lock connection for the real ``bioai_registration_lock``."""

    def __init__(self) -> None:
        self.sql: list[str] = []
        self.closed = False
        self.invalidated = False

    async def execute(self, stmt, params=None):
        self.sql.append(str(stmt))
        result = MagicMock()
        result.scalar = MagicMock(return_value=True)  # lock held / unlock ok
        return result

    async def commit(self):
        return None

    async def close(self):
        self.closed = True

    async def invalidate(self):
        self.invalidated = True

    def unlocked(self) -> bool:
        return any("pg_advisory_unlock" in s for s in self.sql)


def _lock_engine(conn: _LockConn):
    engine = MagicMock()

    async def connect():
        return conn

    engine.connect = connect
    return engine


@pytest.fixture
def register_env(monkeypatch):
    """Patch everything except the lock and the S3 upload thread hop."""
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL", BASE
    )
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", BASE)
    monkeypatch.setattr(settings, "REPORTS_S3_BUCKET", "test-private-reports")
    monkeypatch.setattr(settings, "REPORTS_S3_MAX_PDF_MB", 25)
    monkeypatch.setattr(
        settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "2026-05-08T12:00:00+00:00"
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.require_uncertain_audit_cutover_for_create",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._generate_bioreport_payload",
        AsyncMock(return_value={"patient": {"name": "Jane"}, "report_metadata": {}}),
    )
    for name in (
        "lookup_existing_bio_ai_report_url",
        "lookup_existing_bio_ai_report_s3_key",
        "raise_if_uncertain_bio_ai_registration",
    ):
        monkeypatch.setattr(
            f"modules.bioai_report.pdf_registration.{name}", AsyncMock(return_value=None)
        )

    async def passthrough(db, *, operation, **kwargs):
        return await operation()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.tracked_integration_call", passthrough
    )


class _PdfClient:
    def __init__(self) -> None:
        self.json_calls = 0

    async def register_report_pdf(self, payload):
        return BioAiPdfResult(pdf_bytes=PDF, slug=SLUG, report_url=LEGACY_URL)

    async def register_report(self, payload):
        self.json_calls += 1
        raise AssertionError("JSON create must not run after a successful PDF create")


async def _register(**overrides):
    from modules.bioai_report.pdf_registration import register_permanent_bio_ai_report_url

    return await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=1,
        engagement_id=overrides.get("engagement_id", 2),
        user_id=overrides.get("user_id", 3),
        bio_report_service=object(),
        bio_ai_reports_client=overrides.get("client") or _PdfClient(),
    )


@pytest.mark.asyncio
async def test_bioai_upload_runs_off_loop_while_lock_still_held(monkeypatch, register_env):
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    loop_thread = threading.get_ident()
    seen_at_upload: dict = {}

    with _Ticker() as ticker:
        upload = _BlockingCall(ticker, result=f"bioai/{SLUG}.pdf")

        def recording_upload(payload, key):
            seen_at_upload["unlocked"] = conn.unlocked()
            seen_at_upload["process_locked"] = _process_locks[(3, 2)].locked()
            return upload(payload, key)

        monkeypatch.setattr(storage, "upload_report_pdf", recording_upload)
        result = await _register()

    _assert_ran_off_loop(upload, loop_thread)
    # Upload happened inside the lock: not yet unlocked, process lock held.
    assert seen_at_upload == {"unlocked": False, "process_locked": True}
    # Released afterwards.
    assert conn.unlocked() and conn.closed and not conn.invalidated
    assert not _process_locks[(3, 2)].locked()
    assert result.s3_key == f"bioai/{SLUG}.pdf"
    assert result.s3_refreshed is True
    assert result.report_url == LEGACY_URL


@pytest.mark.asyncio
async def test_bioai_upload_failure_falls_back_and_releases_lock(monkeypatch, register_env):
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    upload = _BlockingCall(error=ReportS3StorageError("s3 down"))
    monkeypatch.setattr(storage, "upload_report_pdf", upload)
    client = _PdfClient()

    result = await _register(client=client)

    assert upload.calls == 1
    assert result.report_url == LEGACY_URL  # legacy URL still returned
    assert result.s3_key is None and result.s3_refreshed is False
    assert client.json_calls == 0  # no second Hostinger create
    assert conn.unlocked() and conn.closed
    assert not _process_locks[(3, 2)].locked()


@pytest.mark.asyncio
async def test_bioai_unexpected_upload_exception_still_releases_lock(monkeypatch, register_env):
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    # _upload_bioai_pdf_bytes itself raising (e.g. thread hop failure) must not
    # leave the lock held.
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._upload_bioai_pdf_bytes",
        MagicMock(side_effect=KeyError("boom")),
    )
    with pytest.raises(KeyError):
        await _register()

    assert conn.unlocked() and conn.closed
    assert not _process_locks[(3, 2)].locked()


@pytest.fixture
def regen_env(monkeypatch, register_env):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_original_bio_ai_assessment_date",
        AsyncMock(return_value=None),
    )
    # These tests pass db=None; the pre-regenerate key clear (H1) issues SQL on
    # the caller's session, so stub it here (covered in test_bioai_regenerate_key_clear).
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._clear_bioai_s3_key_before_regenerate",
        AsyncMock(return_value=None),
    )


class _RegenClient:
    """Records Hostinger regenerate calls in a shared ordered event log."""

    def __init__(self, label: str, events: list[str]) -> None:
        self.label = label
        self.events = events

    async def regenerate_report_pdf(self, payload, *, slug):
        self.events.append(f"{self.label}:hostinger")
        return BioAiPdfResult(pdf_bytes=PDF, slug=slug, report_url=LEGACY_URL)


async def _regenerate(client) -> object:
    from modules.bioai_report.pdf_registration import regenerate_permanent_bio_ai_report_url

    return await regenerate_permanent_bio_ai_report_url(
        None,
        assessment_instance_id=1,
        report_url=LEGACY_URL,
        engagement_id=2,
        user_id=3,
        bio_report_service=object(),
        bio_ai_reports_client=client,
    )


class _GatedUpload:
    """Thread-blocking S3 upload stand-in, gated per call; records order."""

    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.calls = 0
        self.started = [threading.Event(), threading.Event()]
        self.release = [threading.Event(), threading.Event()]
        self.finished = [threading.Event(), threading.Event()]

    def __call__(self, payload, key):
        index = self.calls
        self.calls += 1
        self.events.append(f"upload{index + 1}:start")
        self.started[index].set()
        self.release[index].wait(timeout=10)
        self.events.append(f"upload{index + 1}:end")
        self.finished[index].set()
        if self.fail:
            raise ReportS3StorageError("s3 down")
        return key


async def _wait_thread_event(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, 10), "worker event not reached"


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_regenerate_upload_runs_off_loop_inside_participant_lock(
    monkeypatch, regen_env
):
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    loop_thread = threading.get_ident()
    seen_at_upload: dict = {}

    with _Ticker() as ticker:
        upload = _BlockingCall(ticker, result=f"bioai/{SLUG}.pdf")

        def recording_upload(payload, key):
            seen_at_upload["unlocked"] = conn.unlocked()
            seen_at_upload["process_locked"] = _process_locks[(3, 2)].locked()
            return upload(payload, key)

        monkeypatch.setattr(storage, "upload_report_pdf", recording_upload)
        result = await _regenerate(_RegenClient("r1", []))

    _assert_ran_off_loop(upload, loop_thread)
    assert seen_at_upload == {"unlocked": False, "process_locked": True}
    assert conn.unlocked() and conn.closed
    assert any("pg_locks" in s for s in conn.sql)  # verify_held before Hostinger
    assert result.s3_key == f"bioai/{SLUG}.pdf" and result.s3_refreshed is True
    assert result.report_url == LEGACY_URL  # normal success unchanged


@pytest.mark.asyncio
async def test_regenerate_without_identity_fails_closed(monkeypatch, regen_env):
    from modules.bioai_report.pdf_registration import regenerate_permanent_bio_ai_report_url

    events: list[str] = []
    with pytest.raises(AppError) as caught:
        await regenerate_permanent_bio_ai_report_url(
            None,
            assessment_instance_id=1,
            report_url=LEGACY_URL,
            engagement_id=None,
            user_id=3,
            bio_report_service=object(),
            bio_ai_reports_client=_RegenClient("r1", events),
        )
    assert caught.value.error_code == "BIO_AI_REGISTRATION_IDENTITY_REQUIRED"
    assert events == []  # no Hostinger call


@pytest.mark.asyncio
async def test_regenerate_upload_failure_keeps_legacy_url(monkeypatch, regen_env):
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    upload = _BlockingCall(error=ReportS3StorageError("s3 down"))
    monkeypatch.setattr(storage, "upload_report_pdf", upload)

    result = await _regenerate(_RegenClient("r1", []))

    assert upload.calls == 1
    assert result.report_url == LEGACY_URL
    assert result.s3_key is None and result.s3_refreshed is False
    assert conn.unlocked() and conn.closed
    assert not _process_locks[(3, 2)].locked()


@pytest.mark.parametrize("cancel_times", [1, 3])
@pytest.mark.asyncio
async def test_create_cancel_during_upload_holds_lock_until_worker_finishes(
    monkeypatch, register_env, cancel_times
):
    """Tests 1, 3, 4: lock not released while worker runs; cancel re-raised after."""
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    events: list[str] = []
    upload = _GatedUpload(events)
    monkeypatch.setattr(storage, "upload_report_pdf", upload)

    task = asyncio.create_task(_register())
    await _wait_thread_event(upload.started[0])

    for _ in range(cancel_times):
        task.cancel()
        await _settle()
        # Worker still running → still inside the critical section.
        assert not task.done()
        assert not conn.unlocked() and not conn.closed
        assert _process_locks[(3, 2)].locked()
        assert not upload.finished[0].is_set()

    upload.release[0].set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()  # original cancellation propagated

    assert upload.finished[0].is_set()  # worker completed before release
    assert upload.calls == 1  # never restarted by repeated cancels
    assert conn.unlocked() and conn.closed and not conn.invalidated
    assert not _process_locks[(3, 2)].locked()
    assert events == ["upload1:start", "upload1:end"]


@pytest.mark.parametrize("cancel_first", [False, True])
@pytest.mark.asyncio
async def test_second_regeneration_waits_for_first_upload(
    monkeypatch, regen_env, cancel_first
):
    """Test 2: a second regeneration cannot reach Hostinger or S3 before the
    first regeneration's upload has finished (with or without cancellation)."""
    conn = _LockConn()
    set_lock_engine_override(_lock_engine(conn))
    events: list[str] = []
    upload = _GatedUpload(events)
    monkeypatch.setattr(storage, "upload_report_pdf", upload)

    first = asyncio.create_task(_regenerate(_RegenClient("r1", events)))
    await _wait_thread_event(upload.started[0])
    second = asyncio.create_task(_regenerate(_RegenClient("r2", events)))
    await _settle()
    if cancel_first:
        first.cancel()
        await _settle()

    # Second is blocked on the participant lock while upload 1 is in flight.
    assert events == ["r1:hostinger", "upload1:start"]
    assert not second.done()

    upload.release[0].set()
    if cancel_first:
        with pytest.raises(asyncio.CancelledError):
            await first
    else:
        await first
    await _wait_thread_event(upload.started[1])
    upload.release[1].set()
    result = await second

    assert events == [
        "r1:hostinger",
        "upload1:start",
        "upload1:end",
        "r2:hostinger",
        "upload2:start",
        "upload2:end",
    ]
    assert result.s3_refreshed is True
    assert not _process_locks[(3, 2)].locked()


@pytest.mark.asyncio
async def test_critical_section_upload_error_paths():
    """Helper unit test: errors propagate; after cancel, CancelledError wins and
    the worker's exception is retrieved (no 'never retrieved' warning)."""
    from modules.bioai_report import pdf_registration as reg

    def boom(pdf_bytes, *, slug):
        raise RuntimeError("worker crashed")

    original = reg._upload_bioai_pdf_bytes
    reg._upload_bioai_pdf_bytes = boom
    try:
        with pytest.raises(RuntimeError):
            await reg._upload_bioai_pdf_bytes_in_critical_section(PDF, slug=SLUG)
    finally:
        reg._upload_bioai_pdf_bytes = original

    started = threading.Event()
    release = threading.Event()

    def slow_boom(pdf_bytes, *, slug):
        started.set()
        release.wait(timeout=10)
        raise RuntimeError("worker crashed after cancel")

    reg._upload_bioai_pdf_bytes = slow_boom
    try:
        task = asyncio.create_task(
            reg._upload_bioai_pdf_bytes_in_critical_section(PDF, slug=SLUG)
        )
        await _wait_thread_event(started)
        task.cancel()
        await _settle()
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        reg._upload_bioai_pdf_bytes = original


# ---------------------------------------------------------------------------
# 6. Real PostgreSQL: advisory lock held during threaded upload, released after
# ---------------------------------------------------------------------------


def _explicit_test_database_url() -> str | None:
    return (os.getenv("TEST_DATABASE_URL") or "").strip() or None


@pytest.mark.parametrize("upload_fails", [False, True])
@pytest.mark.asyncio
async def test_integration_pg_lock_held_during_threaded_upload_and_released(
    monkeypatch, register_env, upload_fails
):
    """INTEGRATION: real lock engine on TEST_DATABASE_URL; never DATABASE_URL/.env."""
    url = _explicit_test_database_url()
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; skipping real advisory-lock S3 test")

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from modules.bioai_report.registration_lock import dispose_lock_engine

    set_lock_engine_override(None)
    await dispose_lock_engine()
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    k1, k2 = BIOAI_REGISTER_LOCK_NS, advisory_participant_key(3, 2)
    probe_engine = create_async_engine(
        url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )

    async def other_session_can_lock() -> bool:
        async with probe_engine.connect() as c:
            got = (
                await c.execute(
                    text("SELECT pg_try_advisory_lock(:a, :b)"), {"a": k1, "b": k2}
                )
            ).scalar()
            if got:
                await c.execute(
                    text("SELECT pg_advisory_unlock(:a, :b)"), {"a": k1, "b": k2}
                )
            return bool(got)

    started = threading.Event()
    release = threading.Event()

    def slow_upload(payload, key):
        started.set()
        release.wait(timeout=10)
        if upload_fails:
            raise ReportS3StorageError("s3 down")
        return key

    monkeypatch.setattr(storage, "upload_report_pdf", slow_upload)
    try:
        task = asyncio.create_task(_register())
        assert await asyncio.to_thread(started.wait, 10)
        # Event loop is free (this probe runs) and the lock is still held.
        assert await other_session_can_lock() is False
        release.set()
        result = await task

        assert result.report_url == LEGACY_URL
        if upload_fails:
            assert result.s3_key is None and result.s3_refreshed is False
        else:
            assert result.s3_key == f"bioai/{SLUG}.pdf" and result.s3_refreshed is True
        assert await other_session_can_lock() is True
    finally:
        release.set()
        await dispose_lock_engine()
        await probe_engine.dispose()


@pytest.mark.parametrize("cancel_first", [False, True])
@pytest.mark.asyncio
async def test_integration_pg_second_regeneration_waits_for_first_upload(
    monkeypatch, regen_env, cancel_first
):
    """INTEGRATION: PostgreSQL alone (process lock disabled) serializes two
    regenerations; the cancelled first run keeps the advisory lock until its
    S3 worker has finished. TEST_DATABASE_URL only; never DATABASE_URL/.env."""
    url = _explicit_test_database_url()
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; skipping real advisory-lock race test")

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from modules.bioai_report.registration_lock import (
        dispose_lock_engine,
        set_process_lock_disabled_for_tests,
    )

    set_lock_engine_override(None)
    await dispose_lock_engine()
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    set_process_lock_disabled_for_tests(True)
    k1, k2 = BIOAI_REGISTER_LOCK_NS, advisory_participant_key(3, 2)
    probe_engine = create_async_engine(
        url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )

    async def lock_free() -> bool:
        async with probe_engine.connect() as c:
            got = (
                await c.execute(
                    text("SELECT pg_try_advisory_lock(:a, :b)"), {"a": k1, "b": k2}
                )
            ).scalar()
            if got:
                await c.execute(
                    text("SELECT pg_advisory_unlock(:a, :b)"), {"a": k1, "b": k2}
                )
            return bool(got)

    events: list[str] = []
    upload = _GatedUpload(events)
    monkeypatch.setattr(storage, "upload_report_pdf", upload)
    first = second = None
    try:
        first = asyncio.create_task(_regenerate(_RegenClient("r1", events)))
        await _wait_thread_event(upload.started[0])
        second = asyncio.create_task(_regenerate(_RegenClient("r2", events)))
        await asyncio.sleep(0.3)  # second is now waiting in pg_advisory_lock
        if cancel_first:
            first.cancel()
            await asyncio.sleep(0.3)
            assert not first.done()  # still waiting for its S3 worker

        assert events == ["r1:hostinger", "upload1:start"]
        assert not second.done()
        assert await lock_free() is False

        upload.release[0].set()
        if cancel_first:
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            await first
        await _wait_thread_event(upload.started[1])
        upload.release[1].set()
        result = await second

        assert events == [
            "r1:hostinger",
            "upload1:start",
            "upload1:end",
            "r2:hostinger",
            "upload2:start",
            "upload2:end",
        ]
        assert result.s3_refreshed is True
        assert await lock_free() is True
    finally:
        upload.release[0].set()
        upload.release[1].set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(t for t in (first, second) if t is not None), return_exceptions=True
        )
        set_process_lock_disabled_for_tests(False)
        await dispose_lock_engine()
        await probe_engine.dispose()
