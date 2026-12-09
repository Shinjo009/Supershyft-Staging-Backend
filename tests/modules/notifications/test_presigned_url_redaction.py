"""M1: presigned S3 report URLs are sent to WhatsApp but never persisted or logged."""

from __future__ import annotations

import copy
import json
import logging
from typing import Any
from urllib.parse import quote

import boto3
import pytest
from botocore.config import Config
from sqlalchemy.dialects import postgresql

from core.config import settings
from core.exceptions import AppError
from core.presigned_redaction import (
    REDACTED_PRESIGNED_URL,
    PresignedUrlRedactionFilter,
    redact_presigned_urls,
    redact_presigned_urls_in_text,
)
from modules.audit.models import IntegrationSyncLog
from modules.audit.repository import AuditRepository
from modules.notifications.direct_dispatch import DirectNotificationDispatch
from modules.notifications.models import NotificationService
from modules.notifications.whatsapp_fallback_get import build_whatsapp_fallback_get_url

LEGACY_URL = "https://bio-ai-reports.supershyft.com/r/existing-slug"
FALLBACK_BASE = "https://webhook.whatapi.in/webhook/test"
AWS_SECRET_PARAMS = (
    "X-Amz-Credential",
    "X-Amz-Security-Token",
    "X-Amz-Signature",
    "X-Amz-Date",
    "X-Amz-Expires",
)


def _real_presigned_url(key: str = "bioai/existing-slug.pdf") -> str:
    """A genuine SigV4 presigned URL, generated offline with dummy credentials."""
    session = boto3.session.Session(
        aws_access_key_id="AKIAREDACTIONTEST",
        aws_secret_access_key="dummy-secret",
        aws_session_token="IQoJb3JpZ2luX2VjDUMMYSESSIONTOKEN",
        region_name="ap-south-1",
    )
    client = session.client("s3", config=Config(signature_version="s3v4"))
    return client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": "redaction-test-bucket",
            "Key": key,
            "ResponseContentDisposition": 'attachment; filename="bio-ai-report.pdf"',
        },
        ExpiresIn=1200,
    )


PRESIGNED = _real_presigned_url()
PRESIGNED_BLOOD = _real_presigned_url("blood/AbCdEfGh12345678.pdf")


def _assert_no_secret(value: Any) -> None:
    text = json.dumps(value, default=str) if not isinstance(value, str) else value
    for param in AWS_SECRET_PARAMS:
        assert param not in text, f"{param} leaked: {text[:300]}"
    assert "IQoJb3JpZ2luX2VjDUMMYSESSIONTOKEN" not in text


# ── redaction helper ─────────────────────────────────────────────────────────


def test_generated_url_really_is_presigned():
    for param in AWS_SECRET_PARAMS:
        assert param in PRESIGNED


def test_redacts_plain_presigned_url_and_keeps_surrounding_text():
    text = f"Your report: {PRESIGNED} (valid 20 minutes)"
    assert redact_presigned_urls_in_text(text) == (
        f"Your report: {REDACTED_PRESIGNED_URL} (valid 20 minutes)"
    )


def test_preserves_ordinary_urls():
    ordinary = [
        LEGACY_URL,
        "https://supershyft.com/reports/AbCdEfGh12345678.pdf",
        f"{FALLBACK_BASE}?number=919876543210&message=hello",
        "https://example.com/path?a=1&b=2",
    ]
    for url in ordinary:
        assert redact_presigned_urls_in_text(url) == url
        assert redact_presigned_urls({"url": url}) == {"url": url}


def test_redacts_encoded_presigned_url_inside_fallback_get_url():
    from urllib.parse import urlencode

    url = f"{FALLBACK_BASE}?" + urlencode(
        {"number": "919876543210", "message": "a,b", "pdflink": PRESIGNED}
    )
    redacted = redact_presigned_urls_in_text(url)
    assert redacted == (
        f"{FALLBACK_BASE}?number=919876543210&message=a%2Cb&pdflink={REDACTED_PRESIGNED_URL}"
    )
    _assert_no_secret(redacted)


def test_redacts_json_escaped_presigned_url():
    escaped = json.dumps({"link": PRESIGNED}).replace("/", "\\/")
    redacted = redact_presigned_urls_in_text(escaped)
    _assert_no_secret(redacted)
    assert REDACTED_PRESIGNED_URL in redacted


def test_redacts_sigv2_style_url():
    url = (
        "https://bucket.s3.amazonaws.com/blood/x.pdf"
        "?AWSAccessKeyId=AKIAX&Signature=abc%3D&Expires=1700000000"
    )
    assert redact_presigned_urls_in_text(url) == REDACTED_PRESIGNED_URL


def test_nested_redaction_returns_copy_and_never_mutates_input():
    payload = {
        "components": [
            {"type": "header", "parameters": [{"type": "document", "document": {"link": PRESIGNED}}]},
            {"type": "body", "parameters": [{"type": "text", "text": LEGACY_URL}]},
        ],
        "count": 2,
        "flag": True,
        "nothing": None,
        "tuple": (PRESIGNED, "x"),
    }
    snapshot = copy.deepcopy(payload)
    redacted = redact_presigned_urls(payload)
    assert payload == snapshot
    assert redacted["components"][0]["parameters"][0]["document"]["link"] == REDACTED_PRESIGNED_URL
    assert redacted["components"][1]["parameters"][0]["text"] == LEGACY_URL
    assert redacted["count"] == 2 and redacted["flag"] is True and redacted["nothing"] is None
    assert redacted["tuple"] == (REDACTED_PRESIGNED_URL, "x")


# ── persistence choke point (AuditRepository) ───────────────────────────────


class _AuditStore:
    def __init__(self) -> None:
        self.added: list[IntegrationSyncLog] = []
        self.updates: list[dict[str, Any]] = []


class _FakeAuditSession:
    def __init__(self, store: _AuditStore) -> None:
        self._store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def add(self, obj):
        self._store.added.append(obj)

    async def flush(self):
        for index, obj in enumerate(self._store.added, start=1):
            if getattr(obj, "sync_log_id", None) is None:
                obj.sync_log_id = index

    async def execute(self, stmt):
        params = stmt.compile(dialect=postgresql.dialect()).params
        self._store.updates.append(dict(params))

    async def commit(self):
        return None


@pytest.fixture
def audit_store(monkeypatch) -> _AuditStore:
    store = _AuditStore()
    monkeypatch.setattr(
        "modules.audit.cron_sync_logging.AsyncSessionLocal",
        lambda: _FakeAuditSession(store),
    )
    return store


def _persisted_text(store: _AuditStore) -> str:
    rows = [
        {
            "api_endpoint_url": row.api_endpoint_url,
            "request_payload": row.request_payload,
            "response_payload": row.response_payload,
            "error_message": row.error_message,
        }
        for row in store.added
    ]
    return json.dumps({"rows": rows, "updates": store.updates}, default=str)


@pytest.mark.asyncio
async def test_repository_redacts_create_and_update_but_not_caller_payload():
    store = _AuditStore()
    session = _FakeAuditSession(store)
    request_payload = {"body": {"link": PRESIGNED}, "legacy": LEGACY_URL}
    snapshot = copy.deepcopy(request_payload)
    repo = AuditRepository()
    await repo.create_sync_log(
        session,
        IntegrationSyncLog(
            provider="whatapi",
            api_endpoint_url=f"{FALLBACK_BASE}?pdflink={quote(PRESIGNED, safe='')}",
            request_payload=request_payload,
            response_payload={"echo": PRESIGNED},
            error_message=f"GET {PRESIGNED} failed",
        ),
    )
    await repo.update_sync_log_status(
        session,
        sync_log_id=1,
        status="failed",
        response_payload={"raw": PRESIGNED},
        error_message=f"boom {PRESIGNED}",
        api_endpoint_url=PRESIGNED,
        request_payload=request_payload,
    )
    assert request_payload == snapshot  # caller's object untouched
    persisted = _persisted_text(store)
    _assert_no_secret(persisted)
    assert REDACTED_PRESIGNED_URL in persisted
    assert LEGACY_URL in persisted
    row = store.added[0]
    assert row.api_endpoint_url.startswith(FALLBACK_BASE)


# ── WhatsApp dispatch: outbound unchanged, persisted redacted ───────────────


@pytest.fixture(autouse=True)
def _whatapi_settings(monkeypatch):
    monkeypatch.setattr(settings, "WHATAPI_DOMAIN", "https://crmapi1.whatapi.in")
    monkeypatch.setattr(settings, "WHATAPI_VERSION", "v19.0")
    monkeypatch.setattr(settings, "WHATAPI_WABA_ID", "waba-123")
    monkeypatch.setattr(settings, "WHATAPI_PHONE_NUMBER_ID", "phone-999")
    monkeypatch.setattr(settings, "WHATAPI_FALLBACK_WEBHOOK_URL", FALLBACK_BASE)


def _report_service() -> NotificationService:
    return NotificationService(
        service_key="bio-ai-report-whatsapp",
        display_name="Bio-AI report",
        channel="whatsapp",
        template_name="bio_ai_report",
        template_variables={
            "header": {"source": "report.bio_ai_report_url"},
            "slots": [
                {"index": 1, "source": "user.first_name"},
                {"index": 2, "source": "report.bio_ai_report_url"},
                {"index": 3, "source": "report.face_scan_report_url"},
            ],
        },
        is_active=True,
        require_otp=False,
    )


def _template_body(header_format: str = "DOCUMENT") -> dict[str, Any]:
    return {
        "data": [
            {
                "name": "bio_ai_report",
                "language": "en",
                "components": [
                    {"type": "HEADER", "format": header_format},
                    {"type": "BODY", "text": "Hi {{1}}, report {{2}} also {{3}}"},
                ],
            }
        ]
    }


def _member() -> dict[str, Any]:
    return {
        "first_name": "Jane",
        "phone": "9876543210",
        "bio_ai_report_url": PRESIGNED,
        "face_scan_report_url": LEGACY_URL,
    }


class _RecordingClient:
    def __init__(self, *, header_format: str = "DOCUMENT", fail_send: bool = False) -> None:
        self.header_format = header_format
        self.fail_send = fail_send
        self.sent: list[dict[str, Any]] = []
        self.sent_snapshots: list[dict[str, Any]] = []

    async def fetch_message_template(self, *, template_name: str):
        return _template_body(self.header_format)

    async def send_template_message(self, **kwargs):
        self.sent.append(kwargs)
        self.sent_snapshots.append(copy.deepcopy(kwargs))
        if self.fail_send:
            raise AppError(
                status_code=502,
                error_code="WHATAPI_HTTP_ERROR",
                message="POST https://crmapi1.whatapi.in/v19.0/phone-999/messages → HTTP 500",
                details={
                    "url": "https://crmapi1.whatapi.in/v19.0/phone-999/messages",
                    "response_body": {"error": {"message": f"Media download failed for {PRESIGNED}"}},
                },
            )
        return {"queue_id": "q-1", "message_status": "queued"}


@pytest.fixture
def no_template_get_log(monkeypatch):
    async def fake_log_template_get(*, operation, **kwargs):
        return await operation()

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.log_whatapi_get_message_templates",
        fake_log_template_get,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("header_format", ["DOCUMENT", "IMAGE", "VIDEO"])
async def test_whatsapp_success_outbound_keeps_presigned_url_but_log_is_redacted(
    audit_store, no_template_get_log, header_format
):
    client = _RecordingClient(header_format=header_format)
    result = await DirectNotificationDispatch(client=client).deliver_batch(
        svc=_report_service(),
        notification_id=11,
        members=[_member()],
    )
    assert result.status == "pending"

    # Outbound request carries the real presigned URL in header and body params.
    sent = client.sent[0]
    header = sent["components"][0]
    media_key = header_format.lower()
    assert header["parameters"][0][media_key]["link"] == PRESIGNED
    body_texts = [p["text"] for p in sent["components"][1]["parameters"]]
    assert body_texts == ["Jane", PRESIGNED, LEGACY_URL]
    # Logging after the send must not have mutated the outbound object.
    assert sent == client.sent_snapshots[0]

    persisted = _persisted_text(audit_store)
    _assert_no_secret(persisted)
    assert REDACTED_PRESIGNED_URL in persisted
    assert LEGACY_URL in persisted  # ordinary URL kept
    final_body = next(u for u in audit_store.updates if u.get("request_payload"))["request_payload"]
    components = final_body["body"]["template"]["components"]
    assert components[0]["parameters"][0][media_key]["link"] == REDACTED_PRESIGNED_URL
    assert [p["text"] for p in components[1]["parameters"]] == [
        "Jane",
        REDACTED_PRESIGNED_URL,
        LEGACY_URL,
    ]


@pytest.mark.asyncio
async def test_button_parameters_are_redacted(audit_store, no_template_get_log, monkeypatch):
    """The builder emits no buttons today; a URL button must still be redacted if added."""
    components = [
        {"type": "header", "parameters": [{"type": "document", "document": {"link": PRESIGNED}}]},
        {
            "type": "button",
            "sub_type": "url",
            "index": "0",
            "parameters": [{"type": "text", "text": PRESIGNED}],
        },
    ]

    async def fake_build(client, svc, **kwargs):
        return "bio_ai_report", components, "en"

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.build_whatsapp_send_payload", fake_build
    )
    client = _RecordingClient()
    await DirectNotificationDispatch(client=client).deliver_batch(
        svc=_report_service(), notification_id=12, members=[_member()]
    )
    assert client.sent[0]["components"][1]["parameters"][0]["text"] == PRESIGNED
    assert components[1]["parameters"][0]["text"] == PRESIGNED  # not mutated
    persisted = _persisted_text(audit_store)
    _assert_no_secret(persisted)
    final_body = next(u for u in audit_store.updates if u.get("request_payload"))["request_payload"]
    button = final_body["body"]["template"]["components"][1]
    assert button["parameters"][0]["text"] == REDACTED_PRESIGNED_URL


@pytest.mark.asyncio
async def test_fallback_get_outbound_keeps_url_but_logs_and_status_are_redacted(
    audit_store, no_template_get_log, monkeypatch, caplog
):
    fallback_calls: list[dict[str, Any]] = []

    async def failing_fallback(**kwargs):
        fallback_calls.append(kwargs)
        url = build_whatsapp_fallback_get_url(**kwargs)
        raise AppError(
            status_code=502,
            error_code="WHATAPI_FALLBACK_ERROR",
            message=f"GET {url} request failed",
            details={"url": url, "response_body": {"raw": f"bad link {PRESIGNED}"}},
        )

    monkeypatch.setattr(
        "modules.notifications.direct_dispatch.send_whatsapp_fallback_get", failing_fallback
    )
    client = _RecordingClient(fail_send=True)
    with caplog.at_level(logging.WARNING, logger="modules.notifications.direct_dispatch"):
        result = await DirectNotificationDispatch(client=client).deliver_batch(
            svc=_report_service(), notification_id=13, members=[_member()]
        )

    # Outbound fallback request received the real presigned link.
    assert fallback_calls[0]["pdflink"] == PRESIGNED
    assert client.sent[0]["components"][0]["parameters"][0]["document"]["link"] == PRESIGNED

    # Persisted sync logs (both POST and fallback rows) are redacted.
    persisted = _persisted_text(audit_store)
    _assert_no_secret(persisted)
    fallback_row = next(r for r in audit_store.added if r.provider == "whatapi_fallback")
    assert fallback_row.api_endpoint_url.startswith(f"{FALLBACK_BASE}?number=919876543210")
    assert fallback_row.api_endpoint_url.endswith(f"pdflink={REDACTED_PRESIGNED_URL}")

    # Persisted notification status message is redacted.
    assert result.status == "failed"
    _assert_no_secret(result.message)
    assert REDACTED_PRESIGNED_URL in result.message
    assert result.message.startswith(f"WhatsApp delivery failed: GET {FALLBACK_BASE}?")

    # Application log lines from dispatch are redacted.
    _assert_no_secret(caplog.text)


def test_log_filter_redacts_message_args_and_exception_text():
    records: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    handler = _Collect()
    handler.setFormatter(logging.Formatter("%(name)s: %(message)s"))
    handler.addFilter(PresignedUrlRedactionFilter())
    log = logging.getLogger("httpx.redaction-test")
    log.propagate = False
    log.addHandler(handler)
    try:
        from urllib.parse import urlencode

        fb = f"{FALLBACK_BASE}?" + urlencode({"number": "1", "pdflink": PRESIGNED})
        log.warning('HTTP Request: GET %s "HTTP/1.1 200 OK"', fb)
        log.warning("plain %s and %s", PRESIGNED, LEGACY_URL)
        try:
            raise RuntimeError(f"GET {PRESIGNED} request failed")
        except RuntimeError:
            log.exception("send failed")
    finally:
        log.removeHandler(handler)
        log.propagate = True

    output = "\n".join(records)
    _assert_no_secret(output)
    assert f"{FALLBACK_BASE}?number=1&pdflink={REDACTED_PRESIGNED_URL}" in output
    assert LEGACY_URL in output
    assert "RuntimeError" in output  # traceback kept, only the URL removed


def test_configure_logging_installs_filter_on_root_handlers(monkeypatch):
    from core import logging as core_logging

    root = logging.getLogger()
    saved = list(root.handlers)
    for handler in saved:
        root.removeHandler(handler)
    try:
        core_logging.configure_logging()
        assert root.handlers
        assert all(
            any(isinstance(f, PresignedUrlRedactionFilter) for f in handler.filters)
            for handler in root.handlers
        )
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved:
            root.addHandler(handler)


# ── retry: never reuses a persisted URL ──────────────────────────────────────


def test_retry_request_is_rebuilt_without_any_persisted_report_url():
    """Retry rebuilds a DispatchRequest from IDs; dispatch then presigns afresh."""
    from modules.notifications.retry_failed import RetryCandidate, build_dispatch_request

    redacted_sync_payload = redact_presigned_urls(
        {
            "notification_id": 13,
            "body": {"template": {"components": [{"parameters": [{"document": {"link": PRESIGNED}}]}]}},
        }
    )
    candidate = RetryCandidate(
        notification_id=13,
        service_key="bio-ai-report-whatsapp",
        event_code=None,
        user_id=7,
        engagement_id=8,
        assessment_instance_id=9,
        dispatched_at=None,
    )
    request, skip = build_dispatch_request(
        candidate, service=_report_service(), sync_payload=redacted_sync_payload
    )
    assert skip is None
    dumped = request.model_dump_json()
    assert REDACTED_PRESIGNED_URL not in dumped
    assert "X-Amz" not in dumped
    assert request.user_ids == [7] and request.assessment_instance_id == 9
