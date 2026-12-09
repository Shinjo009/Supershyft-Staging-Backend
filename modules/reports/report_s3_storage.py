"""Private S3 storage helpers for Blood and Bio-AI report PDFs."""

from __future__ import annotations

import asyncio
import logging
import re
import threading

from core.config import settings

logger = logging.getLogger(__name__)

_ALLOWED_PREFIXES = ("blood/", "bioai/")
_PDF_SIGNATURE = b"%PDF"

# Bounded S3 network behaviour (botocore defaults are 60s connect / 60s read with
# legacy retries). Same region as the EC2 workers, so a healthy connect is
# milliseconds; 15s per socket read covers a slow 25 MB PDF chunk.
S3_CONNECT_TIMEOUT_SECONDS = 5
S3_READ_TIMEOUT_SECONDS = 15
# Standard retry mode; total attempts *including* the initial request.
S3_TOTAL_MAX_ATTEMPTS = 3

_s3_client = None
_s3_client_lock = threading.Lock()


class ReportS3StorageError(RuntimeError):
    """Raised when a report cannot be stored or accessed in S3."""


def _validate_key(s3_key: str) -> str:
    key = (s3_key or "").strip()

    if not key or not key.startswith(_ALLOWED_PREFIXES):
        raise ValueError("Report S3 key must start with blood/ or bioai/")

    if (
        key.startswith("/")
        or "\\" in key
        or any(part in {"", ".", ".."} for part in key.split("/"))
        or "?" in key
        or "#" in key
    ):
        raise ValueError("Invalid report S3 key")

    if not key.lower().endswith(".pdf"):
        raise ValueError("Report S3 key must identify a PDF")

    return key


def _get_bucket() -> str:
    bucket = (settings.REPORTS_S3_BUCKET or "").strip()
    if not bucket:
        raise ReportS3StorageError("Report S3 bucket is not configured")
    return bucket


def _s3_client_config():
    """botocore Config with explicit timeouts and bounded standard retries."""
    from botocore.config import Config

    return Config(
        connect_timeout=S3_CONNECT_TIMEOUT_SECONDS,
        read_timeout=S3_READ_TIMEOUT_SECONDS,
        retries={"mode": "standard", "total_max_attempts": S3_TOTAL_MAX_ATTEMPTS},
    )


def _get_s3_client():
    """Return one shared boto3 client using the standard AWS credential chain.

    On EC2 this obtains temporary credentials from the attached IAM role.
    No static access keys are read or stored by this module.

    Callers now run S3 operations in worker threads, so creation is guarded by
    a lock and uses its own ``boto3.session.Session`` (the default session is
    not thread-safe). The finished client is thread-safe and reused.
    """
    global _s3_client
    client = _s3_client
    if client is not None:
        return client
    with _s3_client_lock:
        if _s3_client is None:
            try:
                import boto3
            except ImportError as exc:
                raise ReportS3StorageError(
                    "boto3 is not installed in the application environment"
                ) from exc

            _s3_client = boto3.session.Session().client(
                "s3",
                region_name=settings.REPORTS_S3_REGION,
                config=_s3_client_config(),
            )
        return _s3_client


def upload_report_pdf(payload: bytes, s3_key: str) -> str:
    """Upload validated PDF bytes privately and return the stable object key."""
    key = _validate_key(s3_key)

    if not isinstance(payload, bytes) or not payload:
        raise ValueError("PDF payload must be non-empty bytes")

    max_bytes = settings.REPORTS_S3_MAX_PDF_MB * 1024 * 1024
    if len(payload) > max_bytes:
        raise ValueError("PDF exceeds the configured S3 upload size limit")

    if not payload.startswith(_PDF_SIGNATURE):
        raise ValueError("Payload is not a PDF")

    bucket = _get_bucket()

    try:
        _get_s3_client().put_object(
            Bucket=bucket,
            Key=key,
            Body=payload,
            ContentType="application/pdf",
            ServerSideEncryption="AES256",
        )
    except Exception as exc:
        logger.error("S3 report upload failed for key prefix %s", key.split("/", 1)[0])
        raise ReportS3StorageError("Report PDF upload to S3 failed") from exc

    logger.info("Uploaded report PDF to S3 prefix %s", key.split("/", 1)[0])
    return key


def download_report_pdf(s3_key: str) -> bytes:
    """Download PDF bytes from the private reports bucket.

    Uses the standard AWS credential chain (EC2 IAM role in production).
    Never logs object contents.
    """
    key = _validate_key(s3_key)
    bucket = _get_bucket()

    try:
        response = _get_s3_client().get_object(Bucket=bucket, Key=key)
        payload = response["Body"].read()
    except Exception as exc:
        logger.error("S3 report download failed for key prefix %s", key.split("/", 1)[0])
        raise ReportS3StorageError("Report PDF download from S3 failed") from exc

    if not isinstance(payload, bytes) or not payload:
        raise ReportS3StorageError("S3 returned an empty report PDF")

    max_bytes = settings.REPORTS_S3_MAX_PDF_MB * 1024 * 1024
    if len(payload) > max_bytes:
        raise ReportS3StorageError("Downloaded report PDF exceeds the configured size limit")

    if not payload.startswith(_PDF_SIGNATURE):
        raise ReportS3StorageError("Downloaded S3 object is not a PDF")

    return payload


async def upload_report_pdf_async(payload: bytes, s3_key: str) -> str:
    """``upload_report_pdf`` in a worker thread so the event loop keeps running.

    Same validation, return value and exceptions as the sync function. If the
    awaiting task is cancelled the thread still finishes its bounded S3 call
    (threads cannot be interrupted); its result is simply discarded.
    """
    return await asyncio.to_thread(upload_report_pdf, payload, s3_key)


async def download_report_pdf_async(s3_key: str) -> bytes:
    """``download_report_pdf`` in a worker thread (see ``upload_report_pdf_async``)."""
    return await asyncio.to_thread(download_report_pdf, s3_key)


def generate_presigned_report_url(
    s3_key: str,
    *,
    filename: str | None = None,
    expires_in: int | None = None,
) -> str:
    """Generate a temporary private GET URL; never persist or log the URL."""
    key = _validate_key(s3_key)
    expiry = (
        settings.REPORTS_S3_URL_EXPIRY_SECONDS
        if expires_in is None
        else expires_in
    )

    if not isinstance(expiry, int) or expiry < 1 or expiry > 3600:
        raise ValueError("Presigned URL expiry must be between 1 and 3600 seconds")

    params = {
        "Bucket": _get_bucket(),
        "Key": key,
    }

    if filename:
        safe_filename = re.sub(r"[^A-Za-z0-9._-]", "_", filename).strip("._")
        if not safe_filename:
            raise ValueError("Invalid download filename")
        params["ResponseContentDisposition"] = (
            f'attachment; filename="{safe_filename}"'
        )

    try:
        return _get_s3_client().generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expiry,
        )
    except Exception as exc:
        logger.error("S3 report URL generation failed for key prefix %s", key.split("/", 1)[0])
        raise ReportS3StorageError(
            "Could not generate temporary report download URL"
        ) from exc
