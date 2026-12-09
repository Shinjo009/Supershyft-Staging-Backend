"""H2: duplicate-detection for PDF audit URLs + restricted PDF→JSON fallback."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from core.config import settings
from core.exceptions import AppError
from modules.bioai_report.client import (
    BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
    BioAiReportsClient,
    PDF_ENDPOINT_UNSUPPORTED_STATUSES,
)
from modules.bioai_report.pdf_registration import (
    BIO_AI_REPORTS_RECONCILIATION_REQUIRED,
    _url_from_register_response_payload,
    bioai_register_audit_endpoint_urls,
    bioreport_register_endpoint,
    bioreport_register_pdf_endpoint,
    is_pdf_endpoint_unsupported_error,
    lookup_uncertain_bio_ai_registration_attempt,
    raise_if_uncertain_bio_ai_registration,
    register_permanent_bio_ai_report_url,
)


PDF = b"%PDF-1.7\nh2"
SLUG = "h2-slug"
LEGACY_URL = f"https://bio-ai-reports.supershyft.com/r/{SLUG}"
BASE = "https://bio-ai-reports.supershyft.com"


@pytest.fixture
def bioai_base(monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL",
        BASE,
    )
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_BASE_URL", BASE)
    monkeypatch.setattr(settings, "BIO_AI_REPORTS_TIMEOUT_SECONDS", 5)


def test_duplicate_detection_endpoints_include_legacy_and_pdf(bioai_base):
    endpoints = bioai_register_audit_endpoint_urls()
    assert bioreport_register_endpoint() in endpoints
    assert bioreport_register_pdf_endpoint() in endpoints
    assert endpoints == (
        f"{BASE}/api/reports",
        f"{BASE}/api/reports/pdf",
    )


def test_url_from_payload_supports_legacy_url_and_pdf_summary(bioai_base):
    assert (
        _url_from_register_response_payload({"url": LEGACY_URL, "slug": SLUG})
        == LEGACY_URL
    )
    assert (
        _url_from_register_response_payload(
            {"report_url": LEGACY_URL, "slug": SLUG, "pdf_bytes_length": 10}
        )
        == LEGACY_URL
    )
    assert _url_from_register_response_payload({"slug": SLUG}) == LEGACY_URL


def test_first_registered_sql_includes_reports_and_pdf_not_regenerate(bioai_base):
    from modules.bioai_report.pdf_registration import build_first_registered_lookup_statement

    stmt = build_first_registered_lookup_statement(user_id=1, engagement_id=2)
    compiled = stmt.compile()
    sql = str(compiled)
    endpoints = compiled.params["api_endpoint_url_1"]
    assert f"{BASE}/api/reports" in endpoints
    assert f"{BASE}/api/reports/pdf" in endpoints
    assert all("regenerate" not in url for url in endpoints)
    assert compiled.params["status_1"] == "success"
    assert "api_endpoint_url" in sql


def test_uncertain_sql_targets_only_create_endpoints(bioai_base):
    from modules.bioai_report.pdf_registration import (
        build_uncertain_registration_lookup_statement,
    )

    stmt = build_uncertain_registration_lookup_statement(user_id=1, engagement_id=2)
    compiled = stmt.compile()
    sql = str(compiled)
    params = compiled.params
    assert f"{BASE}/api/reports" in params["api_endpoint_url_1"]
    assert f"{BASE}/api/reports/pdf" in params["api_endpoint_url_1"]
    assert all("regenerate" not in url for url in params["api_endpoint_url_1"])
    assert set(params["status_1"]) == {"pending", "failed"}
    assert "api_endpoint_url" in sql
    assert "status" in sql


def test_unsupported_error_helper_only_matches_dedicated_code():
    assert is_pdf_endpoint_unsupported_error(
        AppError(
            status_code=502,
            error_code=BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
            message="unsupported",
            details={"upstream_status": 404},
        )
    )
    assert not is_pdf_endpoint_unsupported_error(
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned HTTP 500",
            details={"upstream_status": 500},
        )
    )
    assert not is_pdf_endpoint_unsupported_error(TimeoutError())


@pytest.mark.parametrize("status", sorted(PDF_ENDPOINT_UNSUPPORTED_STATUSES))
@pytest.mark.asyncio
async def test_client_marks_404_405_415_as_unsupported(bioai_base, status, monkeypatch):
    request = httpx.Request("POST", f"{BASE}/api/reports/pdf")
    response = httpx.Response(status, request=request)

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
    assert caught.value.error_code == BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT
    assert caught.value.details["upstream_status"] == status
    assert caught.value.details["request_may_have_reached_hostinger"] is False
    assert caught.value.details["failure_class"] == "unsupported_endpoint"


@pytest.mark.parametrize("status", [400, 401, 403, 500, 502, 503])
@pytest.mark.asyncio
async def test_client_does_not_mark_other_http_as_unsupported(
    bioai_base, status, monkeypatch
):
    request = httpx.Request("POST", f"{BASE}/api/reports/pdf")
    response = httpx.Response(status, request=request)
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
    assert caught.value.error_code == "BIO_AI_REPORTS_ERROR"
    assert caught.value.details["upstream_status"] == status
    assert caught.value.details["request_may_have_reached_hostinger"] is True


@pytest.mark.asyncio
async def test_client_timeout_is_not_unsupported(bioai_base, monkeypatch):
    http_client = MagicMock()
    http_client.post = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
    http_context = MagicMock()
    http_context.__aenter__ = AsyncMock(return_value=http_client)
    http_context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "modules.bioai_report.client.httpx.AsyncClient",
        MagicMock(return_value=http_context),
    )

    with pytest.raises(AppError) as caught:
        await BioAiReportsClient().register_report_pdf({"patient": {}})
    assert caught.value.error_code == "BIO_AI_REPORTS_ERROR"
    assert "PDF request failed" in caught.value.message
    assert not is_pdf_endpoint_unsupported_error(caught.value)
    assert caught.value.details == {
        "failure_class": "timeout",
        "request_may_have_reached_hostinger": True,
    }


@pytest.mark.asyncio
async def test_client_connection_error_is_not_unsupported(bioai_base, monkeypatch):
    http_client = MagicMock()
    http_client.post = AsyncMock(side_effect=httpx.ConnectError("refused"))
    http_context = MagicMock()
    http_context.__aenter__ = AsyncMock(return_value=http_client)
    http_context.__aexit__ = AsyncMock(return_value=None)
    monkeypatch.setattr(
        "modules.bioai_report.client.httpx.AsyncClient",
        MagicMock(return_value=http_context),
    )

    with pytest.raises(AppError) as caught:
        await BioAiReportsClient().register_report_pdf({"patient": {}})
    assert caught.value.error_code == "BIO_AI_REPORTS_ERROR"
    assert not is_pdf_endpoint_unsupported_error(caught.value)
    assert caught.value.details == {
        "failure_class": "connect",
        "request_may_have_reached_hostinger": False,
    }


@pytest.mark.asyncio
async def test_client_invalid_pdf_body_is_not_unsupported(bioai_base, monkeypatch):
    response = MagicMock()
    response.headers = {"content-type": "application/json", "X-Report-Slug": SLUG}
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
    assert caught.value.error_code == "BIO_AI_REPORTS_ERROR"
    assert "PDF content type" in caught.value.message


@pytest.fixture
def register_harness(monkeypatch, bioai_base):
    from contextlib import asynccontextmanager

    class _FakeLockHandle:
        async def verify_held(self) -> None:
            return None

    @asynccontextmanager
    async def _noop_lock(*_args, **_kwargs):
        yield _FakeLockHandle()

    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.bioai_registration_lock",
        _noop_lock,
    )
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.require_uncertain_audit_cutover_for_create",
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

    async def tracking_wrapper(
        db,
        *,
        provider,
        api_url,
        engagement_id,
        user_id,
        request_payload,
        operation,
        reraise=True,
    ):
        return await operation()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.tracked_integration_call",
        tracking_wrapper,
    )
    monkeypatch.setattr(
        "modules.reports.report_s3_storage.upload_report_pdf",
        MagicMock(return_value=f"bioai/{SLUG}.pdf"),
    )
    return {"bio_report_service": object()}


@pytest.mark.parametrize("status", [404, 405, 415])
@pytest.mark.asyncio
async def test_register_falls_back_to_json_only_for_unsupported_statuses(
    register_harness, status
):
    json_calls = {"count": 0}

    class FakeClient:
        async def register_report_pdf(self, payload):
            raise AppError(
                status_code=502,
                error_code=BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
                message=f"unsupported {status}",
                details={"upstream_status": status},
            )

        async def register_report(self, payload):
            json_calls["count"] += 1
            return {"url": LEGACY_URL, "slug": SLUG}

    result = await register_permanent_bio_ai_report_url(
        db=None,
        assessment_instance_id=1,
        engagement_id=2,
        user_id=3,
        bio_report_service=register_harness["bio_report_service"],
        bio_ai_reports_client=FakeClient(),
    )
    assert json_calls["count"] == 1
    assert result.report_url == LEGACY_URL
    assert result.s3_refreshed is False


@pytest.mark.parametrize(
    "exc",
    [
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports PDF request failed",
        ),
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned HTTP 500",
            details={"upstream_status": 500},
        ),
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned HTTP 503",
            details={"upstream_status": 503},
        ),
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned HTTP 418",
            details={"upstream_status": 418},
        ),
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports did not return a PDF content type",
        ),
        AppError(
            status_code=502,
            error_code="BIO_AI_REPORTS_ERROR",
            message="bio-ai-reports returned an invalid PDF file",
        ),
    ],
)
@pytest.mark.asyncio
async def test_register_does_not_invoke_json_for_non_unsupported_failures(
    register_harness, exc
):
    class FakeClient:
        async def register_report_pdf(self, payload):
            raise exc

        async def register_report(self, payload):
            raise AssertionError("JSON fallback must not run")

    with pytest.raises(AppError) as caught:
        await register_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=1,
            engagement_id=2,
            user_id=3,
            bio_report_service=register_harness["bio_report_service"],
            bio_ai_reports_client=FakeClient(),
        )
    assert caught.value.error_code == "BIO_AI_REPORTS_ERROR"


@pytest.mark.asyncio
async def test_uncertain_pending_audit_blocks_reregistration(bioai_base, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )

    class Row:
        sync_log_id = 77
        status = "pending"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = None
        error_message = None
        created_at = datetime(2026, 5, 8, 13, 0, tzinfo=timezone.utc)

    class FakeResult:
        def all(self):
            return [Row()]

    class FakeDb:
        async def execute(self, stmt):
            compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
            assert f"{BASE}/api/reports/pdf" in compiled
            return FakeResult()

    uncertain = await lookup_uncertain_bio_ai_registration_attempt(
        FakeDb(),  # type: ignore[arg-type]
        user_id=9,
        engagement_id=8,
    )
    assert uncertain is not None
    assert uncertain["sync_log_id"] == 77

    with pytest.raises(AppError) as caught:
        await raise_if_uncertain_bio_ai_registration(
            FakeDb(),  # type: ignore[arg-type]
            user_id=9,
            engagement_id=8,
            assessment_instance_id=42,
        )
    assert caught.value.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED
    assert caught.value.details["sync_log_id"] == 77


@pytest.mark.asyncio
async def test_uncertain_timeout_failure_blocks_but_unsupported_does_not(
    bioai_base, monkeypatch
):
    from datetime import datetime, timezone

    monkeypatch.setattr(
        settings,
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "2026-05-08T12:00:00+00:00",
    )
    post = datetime(2026, 5, 8, 13, 0, tzinfo=timezone.utc)

    class TimeoutRow:
        sync_log_id = 88
        status = "failed"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = {
            "error_code": "BIO_AI_REPORTS_ERROR",
            "details": {
                "failure_class": "timeout",
                "request_may_have_reached_hostinger": True,
            },
        }
        error_message = "timed out"
        created_at = post

    class UnsupportedRow:
        sync_log_id = 89
        status = "failed"
        api_endpoint_url = f"{BASE}/api/reports/pdf"
        response_payload = {
            "error_code": BIO_AI_REPORTS_UNSUPPORTED_ENDPOINT,
            "details": {
                "upstream_status": 404,
                "request_may_have_reached_hostinger": False,
            },
        }
        error_message = "unsupported"
        created_at = post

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

    blocked = await lookup_uncertain_bio_ai_registration_attempt(
        FakeDb([TimeoutRow()]),  # type: ignore[arg-type]
        user_id=1,
        engagement_id=2,
    )
    assert blocked is not None
    assert blocked["sync_log_id"] == 88

    allowed = await lookup_uncertain_bio_ai_registration_attempt(
        FakeDb([UnsupportedRow()]),  # type: ignore[arg-type]
        user_id=1,
        engagement_id=2,
    )
    assert allowed is None


@pytest.mark.asyncio
async def test_register_raises_reconciliation_when_uncertain(register_harness, monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.raise_if_uncertain_bio_ai_registration",
        AsyncMock(
            side_effect=AppError(
                status_code=409,
                error_code=BIO_AI_REPORTS_RECONCILIATION_REQUIRED,
                message="blocked",
                details={"sync_log_id": 123},
            )
        ),
    )

    class FakeClient:
        async def register_report_pdf(self, payload):
            raise AssertionError("must not create while uncertain")

        async def register_report(self, payload):
            raise AssertionError("must not create while uncertain")

    with pytest.raises(AppError) as caught:
        await register_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=1,
            engagement_id=2,
            user_id=3,
            bio_report_service=register_harness["bio_report_service"],
            bio_ai_reports_client=FakeClient(),
        )
    assert caught.value.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED


@pytest.mark.asyncio
async def test_lock_lost_before_post_is_safe_to_retry(register_harness, monkeypatch):
    """L6: verify_held failure before Hostinger create → safe retry marker."""
    create_called = {"n": 0}

    class LostHandle:
        async def verify_held(self):
            raise AppError(
                status_code=503,
                error_code="BIO_AI_REGISTRATION_LOCK_LOST",
                message="lock lost before create",
                details={
                    "retryable": True,
                    "request_may_have_reached_hostinger": False,
                },
            )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lock_with_lost_verify(*_args, **_kwargs):
        yield LostHandle()

    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.bioai_registration_lock",
        lock_with_lost_verify,
    )

    class FakeClient:
        async def register_report_pdf(self, payload):
            create_called["n"] += 1
            raise AssertionError("must not POST after lock loss")

        async def register_report(self, payload):
            create_called["n"] += 1
            raise AssertionError("must not POST after lock loss")

    with pytest.raises(AppError) as caught:
        await register_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=1,
            engagement_id=2,
            user_id=3,
            bio_report_service=register_harness["bio_report_service"],
            bio_ai_reports_client=FakeClient(),
        )
    assert caught.value.error_code == "BIO_AI_REGISTRATION_LOCK_LOST"
    assert caught.value.details.get("request_may_have_reached_hostinger") is False
    assert create_called["n"] == 0


@pytest.mark.asyncio
async def test_http_timeout_after_post_is_not_safe_retry(register_harness):
    """L6: Hostinger timeout after request may have been sent stays uncertain."""

    class FakeClient:
        async def register_report_pdf(self, payload):
            raise AppError(
                status_code=502,
                error_code="BIO_AI_REPORTS_ERROR",
                message="read timed out",
                details={
                    "failure_class": "timeout",
                    "request_may_have_reached_hostinger": True,
                },
            )

        async def register_report(self, payload):
            raise AssertionError("JSON fallback must not run for timeout")

    with pytest.raises(AppError) as caught:
        await register_permanent_bio_ai_report_url(
            db=None,
            assessment_instance_id=1,
            engagement_id=2,
            user_id=3,
            bio_report_service=register_harness["bio_report_service"],
            bio_ai_reports_client=FakeClient(),
        )
    assert caught.value.error_code == "BIO_AI_REPORTS_ERROR"
    assert caught.value.details.get("request_may_have_reached_hostinger") is True
    assert caught.value.details.get("failure_class") == "timeout"
