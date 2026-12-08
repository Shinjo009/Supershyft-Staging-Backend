"""Private S3 storage helpers for Blood and Bio-AI report PDFs."""

from __future__ import annotations

import logging
import re
from functools import lru_cache

from core.config import settings

logger = logging.getLogger(__name__)

_ALLOWED_PREFIXES = ("blood/", "bioai/")
_PDF_SIGNATURE = b"%PDF"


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


@lru_cache(maxsize=1)
def _get_s3_client():
    """Create one boto3 client using the standard AWS credential chain.

    On EC2 this obtains temporary credentials from the attached IAM role.
    No static access keys are read or stored by this module.
    """
    try:
        import boto3
    except ImportError as exc:
        raise ReportS3StorageError(
            "boto3 is not installed in the application environment"
        ) from exc

    return boto3.client("s3", region_name=settings.REPORTS_S3_REGION)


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
