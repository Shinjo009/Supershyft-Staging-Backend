import unittest
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))
from unittest.mock import MagicMock, patch

from core.config import settings
from modules.reports import report_s3_storage as storage


PDF = b"%PDF-1.7\nmock PDF content"


class ReportS3StorageTests(unittest.TestCase):
    def setUp(self):
        self.client = MagicMock()
        self.patches = [
            patch.object(storage, "_get_s3_client", return_value=self.client),
            patch.object(settings, "REPORTS_S3_BUCKET", "test-private-reports"),
            patch.object(settings, "REPORTS_S3_REGION", "ap-south-1"),
            patch.object(settings, "REPORTS_S3_URL_EXPIRY_SECONDS", 1200),
            patch.object(settings, "REPORTS_S3_MAX_PDF_MB", 25),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def test_upload_blood_pdf(self):
        result = storage.upload_report_pdf(PDF, "blood/report.pdf")
        self.assertEqual(result, "blood/report.pdf")
        self.client.put_object.assert_called_once_with(
            Bucket="test-private-reports",
            Key="blood/report.pdf",
            Body=PDF,
            ContentType="application/pdf",
            ServerSideEncryption="AES256",
        )

    def test_upload_bioai_pdf(self):
        result = storage.upload_report_pdf(PDF, "bioai/report.pdf")
        self.assertEqual(result, "bioai/report.pdf")
        self.client.put_object.assert_called_once()

    def test_rejects_invalid_keys(self):
        invalid_keys = [
            "",
            "reports/report.pdf",
            "/blood/report.pdf",
            "blood/../report.pdf",
            "blood//report.pdf",
            "blood/report.txt",
            "bioai\\report.pdf",
            "blood/report.pdf?download=1",
        ]
        for key in invalid_keys:
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    storage.upload_report_pdf(PDF, key)
        self.client.put_object.assert_not_called()

    def test_rejects_invalid_pdf_payloads(self):
        for payload in (b"", b"not a PDF", "not bytes"):
            with self.subTest(payload=repr(payload)):
                with self.assertRaises(ValueError):
                    storage.upload_report_pdf(payload, "blood/report.pdf")
        self.client.put_object.assert_not_called()

    def test_rejects_oversized_pdf(self):
        with patch.object(settings, "REPORTS_S3_MAX_PDF_MB", 0):
            with self.assertRaisesRegex(ValueError, "size limit"):
                storage.upload_report_pdf(PDF, "blood/report.pdf")
        self.client.put_object.assert_not_called()

    def test_upload_uses_private_encrypted_object_settings(self):
        storage.upload_report_pdf(PDF, "blood/report.pdf")
        kwargs = self.client.put_object.call_args.kwargs
        self.assertEqual(kwargs["ServerSideEncryption"], "AES256")
        self.assertNotIn("ACL", kwargs)

    def test_upload_wraps_s3_failure(self):
        self.client.put_object.side_effect = RuntimeError("mock AWS failure")
        with self.assertRaises(storage.ReportS3StorageError):
            storage.upload_report_pdf(PDF, "blood/report.pdf")

    def test_missing_bucket_is_rejected(self):
        with patch.object(settings, "REPORTS_S3_BUCKET", ""):
            with self.assertRaisesRegex(storage.ReportS3StorageError, "not configured"):
                storage.upload_report_pdf(PDF, "blood/report.pdf")
        self.client.put_object.assert_not_called()

    def test_presigned_url_uses_20_minute_expiry(self):
        self.client.generate_presigned_url.return_value = "https://example.invalid/signed"
        result = storage.generate_presigned_report_url("bioai/report.pdf")
        self.assertEqual(result, "https://example.invalid/signed")
        self.client.generate_presigned_url.assert_called_once_with(
            "get_object",
            Params={
                "Bucket": "test-private-reports",
                "Key": "bioai/report.pdf",
            },
            ExpiresIn=1200,
        )

    def test_presigned_url_supports_safe_filename(self):
        storage.generate_presigned_report_url(
            "blood/report.pdf",
            filename="Blood Report 2026.pdf",
        )
        params = self.client.generate_presigned_url.call_args.kwargs["Params"]
        self.assertEqual(
            params["ResponseContentDisposition"],
            'attachment; filename="Blood_Report_2026.pdf"',
        )

    def test_rejects_invalid_expiry(self):
        for expiry in (0, -1, 3601, 1.5):
            with self.subTest(expiry=expiry):
                with self.assertRaisesRegex(ValueError, "expiry"):
                    storage.generate_presigned_report_url(
                        "blood/report.pdf",
                        expires_in=expiry,
                    )
        self.client.generate_presigned_url.assert_not_called()

    def test_presigned_url_wraps_s3_failure(self):
        self.client.generate_presigned_url.side_effect = RuntimeError("mock AWS failure")
        with self.assertRaises(storage.ReportS3StorageError):
            storage.generate_presigned_report_url("blood/report.pdf")


if __name__ == "__main__":
    unittest.main(verbosity=2)
