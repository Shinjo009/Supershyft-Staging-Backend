"""M3: email report attachments stay under the provider size cap after MIME encoding."""

from __future__ import annotations

from email.message import EmailMessage

import pytest

from modules.notifications import email_report_attachments as era
from modules.notifications.email_report_attachments import (
    encoded_attachment_size,
    resolve_email_report_attachments,
    suppress_attached_report_urls,
)
from modules.reports.report_s3_storage import ReportS3StorageError

MiB = 1024 * 1024
PROVIDER_LIMIT = 25_000_000
BLOOD_LEGACY = "https://supershyft.com/reports/AbCdEfGh12345678.pdf"
BLOOD2_LEGACY = "https://supershyft.com/reports/ZyXwVuTs87654321.pdf"
BIO_LEGACY = "https://bio-ai-reports.supershyft.com/r/slug"


def _pdf(size: int) -> bytes:
    head = b"%PDF-1.7\n"
    return head + b"A" * (size - len(head))


@pytest.fixture
def s3(monkeypatch):
    """Fake S3: key -> bytes or exception; records every download."""
    objects: dict[str, object] = {}
    calls: list[str] = []

    def fake_download(key: str) -> bytes:
        calls.append(key)
        value = objects[key]
        if isinstance(value, BaseException):
            raise value
        return value  # type: ignore[return-value]

    monkeypatch.setattr(era, "download_report_pdf", fake_download)
    # Per-file limit above the total budget so the total budget is what is tested.
    monkeypatch.setattr(era.settings, "REPORTS_S3_MAX_PDF_MB", 25)
    return objects, calls


def _message_size(attachments, *, body: str = "Hello " * 2000) -> int:
    msg = EmailMessage()
    msg["Subject"] = "Your reports"
    msg["From"] = "SuperShyft <reports@example.com>"
    msg["To"] = "member@example.com"
    msg.set_content(body)
    msg.add_alternative(f"<html><body><p>{body}</p></body></html>", subtype="html")
    for item in attachments:
        msg.add_attachment(item.content, maintype="application", subtype="pdf", filename=item.filename)
    return len(msg.as_bytes())


def test_budget_constants_fit_provider_limit():
    assert era._max_total_attachment_bytes() == 17 * MiB
    assert era._ENCODED_ATTACHMENT_BUDGET_BYTES < PROVIDER_LIMIT
    # The old 20 MiB raw budget did not fit once base64-encoded.
    assert encoded_attachment_size(20 * MiB) > PROVIDER_LIMIT
    assert encoded_attachment_size(17 * MiB) <= era._ENCODED_ATTACHMENT_BUDGET_BYTES


@pytest.mark.parametrize("size", [1, 2, 3, 57, 76, 1000, 123_457, 5 * MiB + 1])
def test_encoded_size_is_an_upper_bound_of_real_mime_growth(size):
    base = _message_size([])
    item = era.EmailPdfAttachment(filename="report.pdf", content=_pdf(max(size, 16)))
    grown = _message_size([item]) - base
    assert grown <= encoded_attachment_size(len(item.content))


def test_exact_boundary_single_attachment_attached_and_message_fits(s3):
    objects, _ = s3
    objects["blood/a.pdf"] = _pdf(17 * MiB)
    result = resolve_email_report_attachments(
        [{"s3_key": "blood/a.pdf", "filename": "blood.pdf", "legacy_url": BLOOD_LEGACY}]
    )
    assert [len(a.content) for a in result.attachments] == [17 * MiB]
    assert result.suppressed_legacy_urls == frozenset({BLOOD_LEGACY})
    assert _message_size(result.attachments) < PROVIDER_LIMIT


def test_one_byte_over_boundary_is_skipped_whole_and_keeps_legacy_url(s3):
    objects, _ = s3
    objects["blood/a.pdf"] = _pdf(17 * MiB + 1)
    result = resolve_email_report_attachments(
        [{"s3_key": "blood/a.pdf", "filename": "blood.pdf", "legacy_url": BLOOD_LEGACY}]
    )
    assert result.attachments == []
    assert result.suppressed_legacy_urls == frozenset()
    member = {"blood_report_url": BLOOD_LEGACY}
    assert suppress_attached_report_urls(member, result.suppressed_legacy_urls) == member


def test_multiple_attachments_skip_only_the_one_that_does_not_fit(s3):
    objects, _ = s3
    objects["blood/a.pdf"] = _pdf(10 * MiB)
    objects["blood/b.pdf"] = _pdf(8 * MiB)  # 10 + 8 > 17 MiB
    objects["bioai/slug.pdf"] = _pdf(1 * MiB)  # still fits after b is skipped
    result = resolve_email_report_attachments(
        [
            {"s3_key": "blood/a.pdf", "filename": "blood-report.pdf", "legacy_url": BLOOD_LEGACY},
            {"s3_key": "blood/b.pdf", "filename": "blood-report-2.pdf", "legacy_url": BLOOD2_LEGACY},
            {"s3_key": "bioai/slug.pdf", "filename": "bio-ai-report.pdf", "legacy_url": BIO_LEGACY},
        ]
    )
    assert [a.filename for a in result.attachments] == ["blood-report.pdf", "bio-ai-report.pdf"]
    # Each attached PDF is complete (no partial attachment).
    assert [len(a.content) for a in result.attachments] == [10 * MiB, 1 * MiB]
    assert result.suppressed_legacy_urls == frozenset({BLOOD_LEGACY, BIO_LEGACY})
    assert _message_size(result.attachments) < PROVIDER_LIMIT

    member = {
        "blood_report_url": BLOOD_LEGACY,
        "blood_report_urls": [BLOOD_LEGACY, BLOOD2_LEGACY],
        "bio_ai_report_url": BIO_LEGACY,
    }
    updated = suppress_attached_report_urls(member, result.suppressed_legacy_urls)
    assert updated["blood_report_urls"] == [BLOOD2_LEGACY]  # skipped report keeps its link
    assert updated["blood_report_url"] == ""
    assert updated["bio_ai_report_url"] == ""


def test_many_small_attachments_respect_encoded_budget(s3):
    objects, _ = s3
    specs = []
    for index in range(6):
        key = f"blood/{index}.pdf"
        objects[key] = _pdf(3 * MiB)
        specs.append({"s3_key": key, "filename": f"r{index}.pdf", "legacy_url": f"https://x/{index}"})
    result = resolve_email_report_attachments(specs)
    assert len(result.attachments) == 5  # 5 x 3 MiB = 15 MiB; the 6th would be 18 MiB
    assert "https://x/5" not in result.suppressed_legacy_urls
    assert _message_size(result.attachments) < PROVIDER_LIMIT


def test_single_file_over_per_file_limit_is_skipped(s3, monkeypatch):
    objects, _ = s3
    monkeypatch.setattr(era.settings, "REPORTS_S3_MAX_PDF_MB", 2)
    objects["bioai/slug.pdf"] = _pdf(2 * MiB + 1)
    result = resolve_email_report_attachments(
        [{"s3_key": "bioai/slug.pdf", "filename": "bio.pdf", "legacy_url": BIO_LEGACY}]
    )
    assert result.attachments == [] and result.suppressed_legacy_urls == frozenset()


@pytest.mark.parametrize(
    "error",
    [ReportS3StorageError("missing"), ValueError("bad key"), RuntimeError("boom")],
)
def test_download_failure_keeps_legacy_url_and_other_attachments(s3, error):
    objects, _ = s3
    objects["blood/a.pdf"] = error
    objects["bioai/slug.pdf"] = _pdf(1 * MiB)
    result = resolve_email_report_attachments(
        [
            {"s3_key": "blood/a.pdf", "filename": "blood.pdf", "legacy_url": BLOOD_LEGACY},
            {"s3_key": "bioai/slug.pdf", "filename": "bio.pdf", "legacy_url": BIO_LEGACY},
        ]
    )
    assert [a.filename for a in result.attachments] == ["bio.pdf"]
    assert result.suppressed_legacy_urls == frozenset({BIO_LEGACY})
    member = {"blood_report_url": BLOOD_LEGACY, "bio_ai_report_url": BIO_LEGACY}
    updated = suppress_attached_report_urls(member, result.suppressed_legacy_urls)
    assert updated["blood_report_url"] == BLOOD_LEGACY  # report access preserved


def test_retry_downloads_again_and_is_not_cached(s3):
    objects, calls = s3
    specs = [{"s3_key": "bioai/slug.pdf", "filename": "bio.pdf", "legacy_url": BIO_LEGACY}]
    objects["bioai/slug.pdf"] = ReportS3StorageError("transient")
    first = resolve_email_report_attachments(specs)
    assert first.attachments == []
    objects["bioai/slug.pdf"] = _pdf(1000)
    second = resolve_email_report_attachments(specs)
    assert len(second.attachments) == 1
    assert calls == ["bioai/slug.pdf", "bioai/slug.pdf"]
