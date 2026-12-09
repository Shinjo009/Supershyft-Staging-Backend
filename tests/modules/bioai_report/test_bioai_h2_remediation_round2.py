"""H2 round-2: cutover, classification, lock, S3 reuse trust, reconciliation helpers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.config import settings
from core.exceptions import AppError
from modules.audit.cron_sync_logging import (
    failure_response_payload,
    sanitize_error_details,
    tracked_integration_call,
)
from modules.audit import cron_sync_logging
from modules.bioai_report.client import BioAiReportsClient
from modules.bioai_report.pdf_registration import (
    BIO_AI_REPORTS_RECONCILIATION_REQUIRED,
    lookup_uncertain_bio_ai_registration_attempt,
    raise_if_uncertain_bio_ai_registration,
    register_permanent_bio_ai_report_url,
    trusted_s3_key_for_existing_report,
)
from modules.bioai_report.registration_lock import reset_process_locks_for_tests
from modules.bioai_report.uncertain_cutover import (
    audit_created_at_is_post_cutover,
    parse_uncertain_audit_cutover,
)


BASE = "https://bio-ai-reports.supershyft.com"
SLUG = "h2-slug"
LEGACY_URL = f"{BASE}/r/{SLUG}"
CUTOVER = datetime(2026, 5, 8, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_locks():
    reset_process_locks_for_tests()
    yield
    reset_process_locks_for_tests()


@pytest.fixture
def cutover_on(monkeypatch):
    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", BASE)


def test_parse_uncertain_audit_cutover_requires_explicit_iso():
    parsed = parse_uncertain_audit_cutover("2026-05-08T12:00:00Z")
    assert parsed == CUTOVER
    with pytest.raises(ValueError):
        parse_uncertain_audit_cutover("")
    with pytest.raises(ValueError):
        parse_uncertain_audit_cutover("not-a-date")


@pytest.mark.asyncio
async def test_empty_cutover_never_treats_rows_as_post_cutover_and_blocks_create(
    monkeypatch,
):
    from modules.bioai_report.uncertain_cutover import (
        BIO_AI_REPORTS_CUTOVER_REQUIRED,
        require_uncertain_audit_cutover_for_create,
    )

    monkeypatch.setattr(settings, "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT", "")
    assert audit_created_at_is_post_cutover(datetime.now(timezone.utc)) is False
    with pytest.raises(AppError) as caught:
        await require_uncertain_audit_cutover_for_create(None)
    assert caught.value.error_code == BIO_AI_REPORTS_CUTOVER_REQUIRED


@pytest.mark.asyncio
async def test_legacy_pending_and_failed_shapes_do_not_block(cutover_on):
    before = CUTOVER - timedelta(seconds=1)
    after = CUTOVER + timedelta(seconds=1)

    class Row:
        def __init__(self, sync_log_id, status, created_at, payload=None, error_message=None):
            self.sync_log_id = sync_log_id
            self.status = status
            self.api_endpoint_url = f"{BASE}/api/reports/pdf"
            self.response_payload = payload
            self.error_message = error_message
            self.created_at = created_at

    legacy_rows = [
        Row(1, "pending", before, payload=None),
        Row(2, "failed", before, payload={"integration_error": "timeout"}),
        Row(
            3,
            "failed",
            before,
            payload=None,
            error_message="BIO_AI_REPORTS_BASE_URL is not configured",
        ),
        Row(
            4,
            "failed",
            before,
            payload={"integration_error": "BIO_AI_REPORTS_BASE_URL is not configured"},
        ),
        # Immediately before cutover — still legacy.
        Row(
            5,
            "failed",
            before,
            payload={"error_code": "BIO_AI_REPORTS_ERROR"},
        ),
    ]

    class FakeResult:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class FakeDb:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, stmt):
            return FakeResult(self._rows)

    assert (
        await lookup_uncertain_bio_ai_registration_attempt(
            FakeDb(legacy_rows), user_id=1, engagement_id=2
        )
        is None
    )

    # Immediately after cutover — blocks without needing new fields (conservative).
    post = [
        Row(9, "failed", after, payload={"integration_error": "timed out"}),
    ]
    blocked = await lookup_uncertain_bio_ai_registration_attempt(
        FakeDb(post), user_id=1, engagement_id=2
    )
    assert blocked is not None
    assert blocked["sync_log_id"] == 9

    # Post-cutover known-safe config error still allowed.
    safe = [
        Row(
            10,
            "failed",
            after,
            payload={"error_code": "CONFIG_ERROR"},
            error_message="BIO_AI_REPORTS_BASE_URL is not configured",
        )
    ]
    assert (
        await lookup_uncertain_bio_ai_registration_attempt(
            FakeDb(safe), user_id=1, engagement_id=2
        )
        is None
    )

    # Post-cutover pending blocks.
    pending = [Row(11, "pending", after)]
    with pytest.raises(AppError) as caught:
        await raise_if_uncertain_bio_ai_registration(
            FakeDb(pending),
            user_id=1,
            engagement_id=2,
            assessment_instance_id=99,
        )
    assert caught.value.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED


def test_trusted_s3_key_for_existing_report_variants():
    matching, ok = trusted_s3_key_for_existing_report(
        report_url=LEGACY_URL,
        stored_s3_key=f"bioai/{SLUG}.pdf",
    )
    assert ok is True
    assert matching == f"bioai/{SLUG}.pdf"

    key, ok = trusted_s3_key_for_existing_report(
        report_url=LEGACY_URL,
        stored_s3_key="bioai/other.pdf",
    )
    assert ok is False
    assert key is None

    key, ok = trusted_s3_key_for_existing_report(
        report_url=LEGACY_URL,
        stored_s3_key=None,
    )
    assert ok is False
    assert key is None

    key, ok = trusted_s3_key_for_existing_report(
        report_url="https://example.com/not-a-bioai",
        stored_s3_key=f"bioai/{SLUG}.pdf",
    )
    assert ok is False
    assert key is None


@pytest.mark.asyncio
async def test_register_reuse_mismatched_s3_key_not_refreshed(monkeypatch, cutover_on):
    # Reuse path must not require cutover / Hostinger create.
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=LEGACY_URL),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_s3_key",
        AsyncMock(return_value="bioai/stale-other.pdf"),
    )

    class FakeClient:
        async def register_report_pdf(self, payload):
            raise AssertionError("must not create")

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=1,
        engagement_id=2,
        user_id=3,
        bio_report_service=object(),
        bio_ai_reports_client=FakeClient(),
    )
    assert result.report_url == LEGACY_URL
    assert result.s3_key is None
    assert result.s3_refreshed is False


async def _client_raises(monkeypatch, side_effect):
    http_client = MagicMock()
    http_client.post = AsyncMock(side_effect=side_effect)
    http_context = MagicMock()
    http_context.__aenter__ = AsyncMock(return_value=http_client)
    http_context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "modules.bioai_report.client.httpx.AsyncClient",
        MagicMock(return_value=http_context),
    )
    with pytest.raises(AppError) as caught:
        await BioAiReportsClient().register_report_pdf({"patient": {}})
    return caught.value


@pytest.mark.asyncio
async def test_client_classifies_connect_pool_and_read_timeouts(monkeypatch, cutover_on):
    err = await _client_raises(monkeypatch, httpx.ConnectTimeout("connect"))
    assert err.details["request_may_have_reached_hostinger"] is False
    assert err.details["failure_class"] == "connect_timeout"

    err = await _client_raises(monkeypatch, httpx.PoolTimeout("pool"))
    assert err.details["request_may_have_reached_hostinger"] is False
    assert err.details["failure_class"] == "pool_timeout"

    err = await _client_raises(monkeypatch, httpx.ConnectError("refused"))
    assert err.details["request_may_have_reached_hostinger"] is False

    err = await _client_raises(monkeypatch, httpx.ReadTimeout("read"))
    assert err.details["request_may_have_reached_hostinger"] is True
    assert err.details["failure_class"] == "timeout"

    err = await _client_raises(monkeypatch, httpx.WriteTimeout("write"))
    assert err.details["request_may_have_reached_hostinger"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 429, 500, 502, 503])
async def test_client_http_errors_remain_conservative(status, monkeypatch, cutover_on):
    request = httpx.Request("POST", f"{BASE}/api/reports/pdf")
    response = httpx.Response(
        status,
        request=request,
        headers={"X-Report-Slug": "observed-slug", "X-Report-Url": f"{BASE}/r/observed-slug"},
    )
    err = await _client_raises(
        monkeypatch,
        httpx.HTTPStatusError("boom", request=request, response=response),
    )
    assert err.details["request_may_have_reached_hostinger"] is True
    assert err.details["upstream_status"] == status
    assert err.details["observed_report_slug"] == "observed-slug"
    assert err.details["observed_report_url"].endswith("/r/observed-slug")


@pytest.mark.asyncio
async def test_client_invalid_pdf_preserves_headers(monkeypatch, cutover_on):
    response = MagicMock()
    response.headers = {
        "content-type": "application/json",
        "X-Report-Slug": SLUG,
        "X-Report-Url": LEGACY_URL,
    }
    response.content = b'{"ok":true}'
    response.raise_for_status = MagicMock()
    http_client = MagicMock()
    http_client.post = AsyncMock(return_value=response)
    http_context = MagicMock()
    http_context.__aenter__ = AsyncMock(return_value=http_client)
    http_context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "modules.bioai_report.client.httpx.AsyncClient",
        MagicMock(return_value=http_context),
    )
    with pytest.raises(AppError) as caught:
        await BioAiReportsClient().register_report_pdf({"patient": {}})
    assert caught.value.details["request_may_have_reached_hostinger"] is True
    assert caught.value.details["observed_report_slug"] == SLUG
    assert caught.value.details["observed_report_url"] == LEGACY_URL


@pytest.mark.asyncio
async def test_json_fallback_config_error_is_safe(monkeypatch, cutover_on):
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", "")
    with pytest.raises(AppError) as caught:
        await BioAiReportsClient().register_report({"patient": {}})
    assert caught.value.error_code == "CONFIG_ERROR"
    assert caught.value.details["request_may_have_reached_hostinger"] is False


def test_sanitize_error_details_strips_secrets_and_unknowns():
    cleaned = sanitize_error_details(
        {
            "request_may_have_reached_hostinger": False,
            "upstream_status": 500,
            "api_token": "secret",
            "password": "x",
            "email": "a@b.c",
            "unknown_nested": {"phone": "1"},
            "patient_name": "should drop",
        }
    )
    assert cleaned == {
        "request_may_have_reached_hostinger": False,
        "upstream_status": 500,
    }
    payload = failure_response_payload(
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="x",
            details={"api_key": "k", "failure_class": "timeout"},
        )
    )
    assert "api_key" not in (payload.get("details") or {})
    assert payload["details"]["failure_class"] == "timeout"


@pytest.mark.asyncio
async def test_concurrent_register_only_one_create(monkeypatch, cutover_on):
    """MOCKED lock engine: in-process + fake PG connection serialization."""
    from modules.bioai_report.registration_lock import (
        reset_process_locks_for_tests,
        set_lock_engine_override,
    )

    reset_process_locks_for_tests()
    create_count = {"n": 0}
    started = asyncio.Event()
    release = asyncio.Event()

    class _Conn:
        async def execute(self, statement, params=None):
            result = MagicMock()
            sql = str(statement)
            if "pg_locks" in sql:
                result.scalar = MagicMock(return_value=True)
            else:
                result.scalar = MagicMock(return_value=True)
            return result

        async def commit(self):
            return None

        async def close(self):
            return None

        async def invalidate(self):
            return None

    class _Engine:
        async def connect(self):
            return _Conn()

    set_lock_engine_override(_Engine())
    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.require_uncertain_audit_cutover_for_create",
        AsyncMock(return_value=None),
    )

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_url",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.lookup_existing_bio_ai_report_s3_key",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.raise_if_uncertain_bio_ai_registration",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration._generate_bioreport_payload",
        AsyncMock(
            return_value={
                "patient": {"name": "Jane"},
                "report_metadata": {"record_id": "R1"},
            }
        ),
    )
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        MagicMock(return_value=f"bioai/{SLUG}.pdf"),
    )

    async def tracking_wrapper(db, *, operation, **kwargs):
        return await operation()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.tracked_integration_call",
        tracking_wrapper,
    )

    class FakeClient:
        async def register_report_pdf(self, payload):
            create_count["n"] += 1
            started.set()
            await release.wait()
            from modules.bioai_report.client import BioAiPdfResult

            return BioAiPdfResult(
                pdf_bytes=b"%PDF-1.7\n",
                slug=SLUG,
                report_url=LEGACY_URL,
            )

        async def register_report(self, payload):
            raise AssertionError("JSON fallback must not run")

    client = FakeClient()

    async def one():
        return await register_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=1,
            engagement_id=42,
            user_id=7,
            bio_report_service=object(),
            bio_ai_reports_client=client,
        )

    try:
        t1 = asyncio.create_task(one())
        await started.wait()
        t2 = asyncio.create_task(one())
        await asyncio.sleep(0.05)
        # Second task must be blocked in the process lock; only one create so far.
        assert create_count["n"] == 1
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert create_count["n"] == 2  # second proceeds after first releases lock
        assert r1.report_url == LEGACY_URL
        assert r2.report_url == LEGACY_URL
    finally:
        reset_process_locks_for_tests()


@pytest.mark.asyncio
async def test_tracked_call_cancel_finalizes_failed_not_success(monkeypatch):
    finalize_calls: list[dict] = []

    async def fake_persist(**_kwargs) -> int:
        return 101

    async def fake_finalize(**kwargs) -> None:
        finalize_calls.append(dict(kwargs))

    async def operation():
        raise asyncio.CancelledError()

    monkeypatch.setattr(cron_sync_logging, "persist_integration_sync_log_isolated", fake_persist)
    monkeypatch.setattr(cron_sync_logging, "finalize_integration_sync_log_isolated", fake_finalize)
    db = AsyncMock()
    db.commit = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await tracked_integration_call(
            db,
            provider="bio_ai_reports",
            api_url=f"{BASE}/api/reports/pdf",
            engagement_id=1,
            user_id=2,
            request_payload={},
            operation=operation,
            persist=True,
        )

    assert len(finalize_calls) == 1
    assert finalize_calls[0]["status"] == "failed"
    assert finalize_calls[0]["response_payload"]["error_code"] == "CANCELLED"


@pytest.mark.asyncio
async def test_tracked_call_success_finalize_failure_does_not_mark_failed(monkeypatch):
    finalize_calls: list[dict] = []

    async def fake_persist(**_kwargs) -> int:
        return 202

    async def fake_finalize(**kwargs) -> None:
        finalize_calls.append(dict(kwargs))
        if kwargs.get("status") == "success":
            raise RuntimeError("audit finalize failed")

    async def operation():
        return {"ok": True}

    monkeypatch.setattr(cron_sync_logging, "persist_integration_sync_log_isolated", fake_persist)
    monkeypatch.setattr(cron_sync_logging, "finalize_integration_sync_log_isolated", fake_finalize)
    db = AsyncMock()
    db.commit = AsyncMock()
    with pytest.raises(RuntimeError, match="audit finalize failed"):
        await tracked_integration_call(
            db,
            provider="bio_ai_reports",
            api_url=f"{BASE}/api/reports/pdf",
            engagement_id=1,
            user_id=2,
            request_payload={},
            operation=operation,
            persist=True,
        )
    assert [c["status"] for c in finalize_calls] == ["success"]
    db.commit.assert_not_called()
