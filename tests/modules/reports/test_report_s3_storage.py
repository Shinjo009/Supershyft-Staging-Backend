from unittest.mock import MagicMock

import pytest

from core.config import settings
from modules.reports import report_s3_storage as storage


PDF = b"%PDF-1.7\nmock PDF content"


@pytest.fixture
def mock_s3(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(storage, "_get_s3_client", lambda: client)
    monkeypatch.setattr(settings, "REPORTS_S3_BUCKET", "test-private-reports")
    monkeypatch.setattr(settings, "REPORTS_S3_REGION", "ap-south-1")
    monkeypatch.setattr(settings, "REPORTS_S3_URL_EXPIRY_SECONDS", 1200)
    monkeypatch.setattr(settings, "REPORTS_S3_MAX_PDF_MB", 25)
    return client


@pytest.mark.parametrize(
    "key",
    [
        "blood/report.pdf",
        "bioai/report.pdf",
    ],
)
def test_upload_report_pdf_accepts_allowed_prefixes(mock_s3, key):
    result = storage.upload_report_pdf(PDF, key)

    assert result == key
    mock_s3.put_object.assert_called_once_with(
        Bucket="test-private-reports",
        Key=key,
        Body=PDF,
        ContentType="application/pdf",
        ServerSideEncryption="AES256",
    )


@pytest.mark.parametrize(
    "key",
    [
        "",
        "reports/report.pdf",
        "/blood/report.pdf",
        "blood/../report.pdf",
        "blood//report.pdf",
        "blood/report.txt",
        "bioai\\report.pdf",
        "blood/report.pdf?download=1",
    ],
)
def test_upload_rejects_invalid_keys(mock_s3, key):
    with pytest.raises(ValueError):
        storage.upload_report_pdf(PDF, key)

    mock_s3.put_object.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"not a PDF",
        "not bytes",
    ],
)
def test_upload_rejects_invalid_pdf_payloads(mock_s3, payload):
    with pytest.raises(ValueError):
        storage.upload_report_pdf(payload, "blood/report.pdf")

    mock_s3.put_object.assert_not_called()


def test_upload_rejects_pdf_above_configured_size(mock_s3, monkeypatch):
    monkeypatch.setattr(settings, "REPORTS_S3_MAX_PDF_MB", 0)

    with pytest.raises(ValueError, match="size limit"):
        storage.upload_report_pdf(PDF, "blood/report.pdf")

    mock_s3.put_object.assert_not_called()


def test_upload_wraps_s3_errors(mock_s3):
    mock_s3.put_object.side_effect = RuntimeError("AWS failure")

    with pytest.raises(storage.ReportS3StorageError, match="upload"):
        storage.upload_report_pdf(PDF, "blood/report.pdf")


def test_upload_requires_bucket_configuration(mock_s3, monkeypatch):
    monkeypatch.setattr(settings, "REPORTS_S3_BUCKET", "")

    with pytest.raises(storage.ReportS3StorageError, match="not configured"):
        storage.upload_report_pdf(PDF, "blood/report.pdf")

    mock_s3.put_object.assert_not_called()


def test_download_report_pdf_reads_object_body(mock_s3):
    body = MagicMock()
    body.read.return_value = PDF
    mock_s3.get_object.return_value = {"Body": body}

    result = storage.download_report_pdf("blood/report.pdf")

    assert result == PDF
    mock_s3.get_object.assert_called_once_with(
        Bucket="test-private-reports",
        Key="blood/report.pdf",
    )


def test_download_report_pdf_rejects_non_pdf(mock_s3):
    body = MagicMock()
    body.read.return_value = b"not-a-pdf"
    mock_s3.get_object.return_value = {"Body": body}

    with pytest.raises(storage.ReportS3StorageError, match="not a PDF"):
        storage.download_report_pdf("blood/report.pdf")


def test_download_report_pdf_wraps_s3_errors(mock_s3):
    mock_s3.get_object.side_effect = RuntimeError("AWS failure")

    with pytest.raises(storage.ReportS3StorageError, match="download"):
        storage.download_report_pdf("blood/report.pdf")


def test_presigned_url_uses_20_minute_expiry(mock_s3):
    mock_s3.generate_presigned_url.return_value = "https://example.invalid/signed"

    result = storage.generate_presigned_report_url("bioai/report.pdf")

    assert result == "https://example.invalid/signed"
    mock_s3.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={
            "Bucket": "test-private-reports",
            "Key": "bioai/report.pdf",
        },
        ExpiresIn=1200,
    )


def test_presigned_url_supports_safe_download_filename(mock_s3):
    storage.generate_presigned_report_url(
        "blood/report.pdf",
        filename="Blood Report 2026.pdf",
    )

    params = mock_s3.generate_presigned_url.call_args.kwargs["Params"]
    assert params["ResponseContentDisposition"] == (
        'attachment; filename="Blood_Report_2026.pdf"'
    )


@pytest.mark.parametrize("expiry", [0, -1, 3601, 1.5])
def test_presigned_url_rejects_invalid_expiry(mock_s3, expiry):
    with pytest.raises(ValueError, match="expiry"):
        storage.generate_presigned_report_url(
            "blood/report.pdf",
            expires_in=expiry,
        )

    mock_s3.generate_presigned_url.assert_not_called()


def test_presigned_url_wraps_s3_errors(mock_s3):
    mock_s3.generate_presigned_url.side_effect = RuntimeError("AWS failure")

    with pytest.raises(
        storage.ReportS3StorageError,
        match="temporary report download URL",
    ):
        storage.generate_presigned_report_url("blood/report.pdf")
