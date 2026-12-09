"""
Configuration module for Supershyft backend.
"""

import logging
import os

from dotenv import load_dotenv

from common.phone import phone_lookup_candidates

logger = logging.getLogger(__name__)

# Load environment variables from the project-root .env (not process cwd)
_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
load_dotenv(os.path.join(_PROJECT_ROOT, ".env"))
_IS_PRODUCTION = os.getenv("APP_ENVIRONMENT", "development").lower() == "production"

# Bio-AI registration advisory-lock acquisition wait (ms). Not a hold-time limit.
BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_DEFAULT = 120_000
BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MIN = 1_000
BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MAX = 300_000


def effective_registration_lock_timeout_ms(raw) -> int:
    """Single clamp shared by API (at use) and CLI (``Settings.validate``).

    Missing/0 → default; otherwise clamped to [MIN, MAX].
    """
    value = int(raw or BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_DEFAULT)
    return max(
        BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MIN,
        min(value, BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS_MAX),
    )


class Settings:
    """
    Application settings loaded from environment variables.
    """
    
    # Application settings
    APP_NAME: str = os.getenv("APP_NAME", "Supershyft API")
    APP_VERSION: str = os.getenv("APP_VERSION", "1.0.0")
    APP_ENVIRONMENT: str = os.getenv("APP_ENVIRONMENT", "development")
    DEBUG: bool = os.getenv("DEBUG", "False").lower() == "true"
    
    # Server settings
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8000"))
    
    # Database settings
    DATABASE_URL: str = os.getenv("DATABASE_URL", "")
    DATABASE_POOL_SIZE: int = int(os.getenv("DATABASE_POOL_SIZE", "5"))
    DATABASE_MAX_OVERFLOW: int = int(os.getenv("DATABASE_MAX_OVERFLOW", "5"))
    DATABASE_POOL_TIMEOUT: int = int(os.getenv("DATABASE_POOL_TIMEOUT", "10"))
    DATABASE_STATEMENT_TIMEOUT_MS: int = int(os.getenv("DATABASE_STATEMENT_TIMEOUT_MS", "30000"))
    DATABASE_ECHO: bool = os.getenv("DATABASE_ECHO", "false").lower() == "true"
    DATABASE_SLOW_QUERY_MS: int = int(os.getenv("DATABASE_SLOW_QUERY_MS", "500"))
    
    # JWT settings
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "")
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = int(
        os.getenv("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "30")
    )
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = int(
        os.getenv("JWT_REFRESH_TOKEN_EXPIRE_DAYS", "7")
    )
    
    # CORS settings
    CORS_ORIGINS: list = [
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS",
            "http://localhost:3000,http://localhost:5173,"
            "http://localhost:5174,http://127.0.0.1:5174,"
            "http://localhost:5175,http://127.0.0.1:5175,"
            "http://127.0.0.1:5500,http://localhost:5500",
        ).split(",")
        if origin.strip()
    ]
    
    # Logging settings
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO").upper()

    # Security settings
    BCRYPT_ROUNDS: int = int(os.getenv("BCRYPT_ROUNDS", "12"))
    
    # OTP settings
    OTP_LOG_TO_TERMINAL: bool = os.getenv("OTP_LOG_TO_TERMINAL", "True").lower() == "true"
    OTP_WEBHOOK_URL: str = os.getenv("OTP_WEBHOOK_URL", "")
    OTP_COUNTRY_CODE: str = os.getenv("OTP_COUNTRY_CODE", "91")
    OTP_WEBHOOK_TIMEOUT_SECONDS: int = int(os.getenv("OTP_WEBHOOK_TIMEOUT_SECONDS", "10"))
    ALLOW_BYPASS_OTP: bool = os.getenv(
        "ALLOW_BYPASS_OTP",
        os.getenv("allow_bypass_otp", "False"),
    ).lower() == "true"
    BYPASS_OTP: str = os.getenv("BYPASS_OTP", "")
    BYPASS_OTP_BY_PHONE: str = os.getenv("BYPASS_OTP_BY_PHONE", "")
    OTP_PHONE_SERVICE_KEY: str = os.getenv("OTP_PHONE_SERVICE_KEY", "whatapi-otp")
    OTP_EMAIL_SERVICE_KEY: str = os.getenv("OTP_EMAIL_SERVICE_KEY", "email-otp")
    NOTIFICATION_DEFER_HTTP_DELIVERY: bool = (
        os.getenv("NOTIFICATION_DEFER_HTTP_DELIVERY", "true").lower() == "true"
    )
    LOAD_TEST_RATE_LIMIT_RELAXED: bool = (
        os.getenv("LOAD_TEST_RATE_LIMIT_RELAXED", "false").lower() == "true"
    )
    # Migration / maintenance: block WhatAPI and SMTP dispatches.
    NOTIFICATION_OUTBOUND_DISABLED: bool = (
        os.getenv("NOTIFICATION_OUTBOUND_DISABLED", "false").lower() == "true"
    )

    # Server health monitoring (read-only SQLite from cron health-check script)
    HEALTH_CHECK_DB_PATH: str = os.getenv(
        "HEALTH_CHECK_DB_PATH",
        "/var/www/health-check-db/health.db" if _IS_PRODUCTION else "./health.db",
    )
    # Nginx access-log rollup (cron writes JSON; API reads for admin dashboard)
    API_TRAFFIC_JSON_PATH: str = os.getenv(
        "API_TRAFFIC_JSON_PATH",
        "/var/lib/supershyft/api-traffic/latest.json"
        if _IS_PRODUCTION
        else "./api-traffic/latest.json",
    )
    # Bearer token for POST /server-health/metrics (health_check.sh).
    HEALTH_API_TOKEN: str = os.getenv("HEALTH_API_TOKEN", "")
    CPU_ALERT_THRESHOLD_PCT: float = float(os.getenv("CPU_ALERT_THRESHOLD_PCT", "75"))
    CPU_ALERT_SERVICE_KEY: str = os.getenv("CPU_ALERT_SERVICE_KEY", "cpu_above_threshold")
    CPU_ALERT_USER_IDS: str = os.getenv("CPU_ALERT_USER_IDS", "5,6,7")

    # Media upload settings
    MEDIA_ROOT: str = os.getenv(
        "MEDIA_ROOT",
        "/var/www/backend/media" if _IS_PRODUCTION else "./media",
    )
    MEDIA_BASE_URL: str = os.getenv("MEDIA_BASE_URL", "http://localhost:8000/media")
    USER_PROFILE_PHOTO_MAX_MB: int = int(os.getenv("USER_PROFILE_PHOTO_MAX_MB", "2"))
    ORG_LOGO_MAX_MB: int = int(os.getenv("ORG_LOGO_MAX_MB", "5"))
    EXPERT_PROFILE_PHOTO_MAX_MB: int = int(os.getenv("EXPERT_PROFILE_PHOTO_MAX_MB", "2"))
    PACKAGE_IMAGE_MAX_MB: int = int(os.getenv("PACKAGE_IMAGE_MAX_MB", "5"))
    USER_PDF_UPLOAD_MAX_MB: int = int(os.getenv("USER_PDF_UPLOAD_MAX_MB", "10"))
    # Multipart bodies; must be >= USER_PDF_UPLOAD_MAX_MB plus overhead (boundaries, fields).
    MAX_REQUEST_BODY_MB: int = int(os.getenv("MAX_REQUEST_BODY_MB", "25"))

    # Metsights integration settings
    METSIGHTS_BASE_URL: str = os.getenv("METSIGHTS_BASE_URL", "https://api.metsights.com")
    METSIGHTS_API_KEY: str = os.getenv("METSIGHTS_API_KEY", "")
    METSIGHTS_TIMEOUT_SECONDS: int = int(os.getenv("METSIGHTS_TIMEOUT_SECONDS", "15"))
    METSIGHTS_IMPORT_TIMEOUT_SECONDS: int = int(os.getenv("METSIGHTS_IMPORT_TIMEOUT_SECONDS", "60"))

    # Bio-AI permanent report links (PDF registration service)
    BIO_AI_REPORTS_BASE_URL: str = os.getenv(
        "BIO_AI_REPORTS_BASE_URL",
        "https://bio-ai-reports.supershyft.com",
    )
    BIO_AI_REPORTS_TIMEOUT_SECONDS: int = int(os.getenv("BIO_AI_REPORTS_TIMEOUT_SECONDS", "60"))
    # Uncertain-create auto-block cutover (timezone-aware ISO-8601 UTC).
    # REQUIRED before Bio-AI permanent report *creation* is allowed.
    # Empty → creates fail closed (BIO_AI_REPORTS_CUTOVER_REQUIRED); existing URL
    # reuse still works. Future cutover vs PostgreSQL now() also blocks creates
    # (BIO_AI_REPORTS_CUTOVER_NOT_ACTIVE). Rows created_at < cutover are legacy;
    # rows at/after cutover keep conservative uncertain protection.
    # Choose a real UTC instant verified against SELECT now() at deploy time —
    # do not paste obsolete example timestamps into production env.
    BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT: str = os.getenv(
        "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT",
        "",
    ).strip()
    # Bounded wait to *acquire* the Bio-AI registration advisory lock (ms).
    # One overall deadline shared by the in-process wait and PostgreSQL lock wait.
    # Does NOT limit how long a holder may keep the lock during Hostinger/S3 work.
    # Default 120s; clamped to [1000, 300000] at use sites.
    BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS: int = int(
        os.getenv("BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS", "120000")
    )

    # Blood diagnostic PDF archival (permanent links on supershyft.com)
    BLOOD_REPORTS_ROOT: str = os.getenv(
        "BLOOD_REPORTS_ROOT",
        "/var/www/website/supershyft.com/reports" if _IS_PRODUCTION else "./blood_reports",
    )
    BLOOD_REPORTS_BASE_URL: str = os.getenv(
        "BLOOD_REPORTS_BASE_URL",
        "https://supershyft.com/reports",
    )
    BLOOD_REPORTS_TIMEOUT_SECONDS: int = int(os.getenv("BLOOD_REPORTS_TIMEOUT_SECONDS", "60"))
    BLOOD_REPORTS_MAX_MB: int = int(os.getenv("BLOOD_REPORTS_MAX_MB", "10"))
    # Private S3 storage for Blood and Bio-AI reports
    REPORTS_S3_BUCKET: str = os.getenv("REPORTS_S3_BUCKET", "").strip()
    REPORTS_S3_REGION: str = os.getenv("REPORTS_S3_REGION", "ap-south-1").strip()
    REPORTS_S3_URL_EXPIRY_SECONDS: int = int(
        os.getenv("REPORTS_S3_URL_EXPIRY_SECONDS", "1200")
    )
    REPORTS_S3_MAX_PDF_MB: int = int(os.getenv("REPORTS_S3_MAX_PDF_MB", "25"))

    # Align with admin axios timeout for camp report refresh/validate gating
    CAMP_REPORT_CLIENT_TIMEOUT_SECONDS: int = int(
        os.getenv("CAMP_REPORT_CLIENT_TIMEOUT_SECONDS", "120")
    )

    # Separate HMAC secrets (fall back to JWT_SECRET_KEY if not set)
    OTP_HMAC_SECRET: str = os.getenv("OTP_HMAC_SECRET", "")
    REFRESH_TOKEN_SECRET: str = os.getenv("REFRESH_TOKEN_SECRET", "")

    # Healthians Bridge API
    HEALTHIANS_BASE_URL: str = os.getenv("HEALTHIANS_BASE_URL", "https://hbridge.healthians.com/api")
    HEALTHIANS_API_KEY: str = os.getenv("HEALTHIANS_API_KEY", "")
    HEALTHIANS_SECRET_KEY: str = os.getenv("HEALTHIANS_SECRET_KEY", "")
    HEALTHIANS_CHECKSUM_KEY: str = os.getenv("HEALTHIANS_CHECKSUM_KEY", "")
    HEALTHIANS_WEBHOOK_FORWARD_URL: str = os.getenv("HEALTHIANS_WEBHOOK_FORWARD_URL", "")
    HEALTHIANS_WEBHOOK_FORWARD_TIMEOUT_SECONDS: int = int(
        os.getenv("HEALTHIANS_WEBHOOK_FORWARD_TIMEOUT_SECONDS", "15")
    )

    # Orange Health Partner API
    ORANGE_HEALTH_BASE_URL: str = os.getenv(
        "ORANGE_HEALTH_BASE_URL",
        "https://sandbox-partner-api.orangehealth.dev",
    )
    ORANGE_HEALTH_API_KEY: str = os.getenv("ORANGE_HEALTH_API_KEY", "")
    ORANGE_HEALTH_WEBHOOK_SECRET: str = os.getenv("ORANGE_HEALTH_WEBHOOK_SECRET", "")

    # Redcliffe Labs Partner API (home collection)
    REDCLIFFE_BASE_URL: str = os.getenv(
        "REDCLIFFE_BASE_URL",
        "https://apiqa.redcliffelabs.com",
    )
    REDCLIFFE_API_KEY: str = os.getenv("REDCLIFFE_API_KEY", "")
    REDCLIFFE_TIMEOUT_SECONDS: int = int(os.getenv("REDCLIFFE_TIMEOUT_SECONDS", "15"))
    REDCLIFFE_WEBHOOK_AUTH_HEADER: str = os.getenv("REDCLIFFE_WEBHOOK_AUTH_HEADER", "")
    REDCLIFFE_WEBHOOK_AUTH_VALUE: str = os.getenv("REDCLIFFE_WEBHOOK_AUTH_VALUE", "")

    # Aurae Face Scan (VIFC) partner API
    AURAE_BASE_URL: str = os.getenv("AURAE_BASE_URL", "")
    AURAE_API_KEY: str = os.getenv("AURAE_API_KEY", "")
    AURAE_ORG_CODE: str = os.getenv("AURAE_ORG_CODE", "")
    AURAE_TIMEOUT_SECONDS: int = int(os.getenv("AURAE_TIMEOUT_SECONDS", "15"))
    # Inbound webhook auth (x-api-key). Falls back to AURAE_API_KEY when unset.
    AURAE_WEBHOOK_API_KEY: str = os.getenv("AURAE_WEBHOOK_API_KEY", "")

    # API key for POST /notifications/dispatch and /notifications/callback
    NOTIFICATION_API_KEY: str = os.getenv("NOTIFICATION_API_KEY", "")

    # SMTP (direct email)
    SMTP_FROM_EMAIL: str = os.getenv("SMTP_FROM_EMAIL", "")
    SMTP_FROM_NAME: str = os.getenv("SMTP_FROM_NAME", "SuperShyft")
    SMTP_HOST: str = os.getenv("SMTP_HOST", "")
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USERNAME: str = os.getenv("SMTP_USERNAME", "")
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
    SMTP_USE_TLS: bool = os.getenv("SMTP_USE_TLS", "true").lower() in {"1", "true", "yes"}
    SMTP_TIMEOUT_SECONDS: int = int(os.getenv("SMTP_TIMEOUT_SECONDS", "15"))

    # WhatAPI (direct WhatsApp Meta APIs)
    WHATAPI_DOMAIN: str = os.getenv("WHATAPI_DOMAIN", "").rstrip("/")
    WHATAPI_VERSION: str = os.getenv("WHATAPI_VERSION", "v19.0")
    WHATAPI_ACCESS_TOKEN: str = os.getenv("WHATAPI_ACCESS_TOKEN", "")
    WHATAPI_API_KEY: str = os.getenv("WHATAPI_API_KEY", "")
    WHATAPI_WABA_ID: str = os.getenv("WHATAPI_WABA_ID", "")
    WHATAPI_PHONE_NUMBER_ID: str = os.getenv("WHATAPI_PHONE_NUMBER_ID", "")
    WHATAPI_TIMEOUT_SECONDS: int = int(os.getenv("WHATAPI_TIMEOUT_SECONDS", "15"))
    WHATAPI_FALLBACK_TIMEOUT_SECONDS: int = int(os.getenv("WHATAPI_FALLBACK_TIMEOUT_SECONDS", "10"))
    WHATAPI_FALLBACK_WEBHOOK_URL: str = os.getenv("WHATAPI_FALLBACK_WEBHOOK_URL", "")
    WHATAPI_WEBHOOK_VERIFY_TOKEN: str = os.getenv("WHATAPI_WEBHOOK_VERIFY_TOKEN", "")

    # Razorpay (server-side secret; never expose RAZORPAY_KEY_SECRET to clients)
    RAZORPAY_KEY_ID: str = os.getenv("RAZORPAY_KEY_ID", "")
    RAZORPAY_KEY_SECRET: str = os.getenv("RAZORPAY_KEY_SECRET", "")

    # Google Maps Geocoding API (server-side; used when geocoding_provider=google)
    GOOGLE_MAPS_API_KEY: str = os.getenv("GOOGLE_MAPS_API_KEY", "")

    # Trusted proxy list (comma-separated IPs). When set, X-Forwarded-For is
    # only trusted if the TCP peer is in this list; otherwise request.client.host
    # is used. Leave empty to always use request.client.host.
    TRUSTED_PROXIES: list = [
        p.strip()
        for p in os.getenv("TRUSTED_PROXIES", "").split(",")
        if p.strip()
    ]
    
    @classmethod
    def validate(cls) -> None:
        """
        Validate that all required settings are present.
        
        Raises:
            ValueError: If any required setting is missing.
        """
        required_settings = [
            ("DATABASE_URL", cls.DATABASE_URL),
            ("JWT_SECRET_KEY", cls.JWT_SECRET_KEY),
        ]
        
        missing = []
        for name, value in required_settings:
            if not value:
                missing.append(name)
        
        if missing:
            raise ValueError(
                f"Missing required environment variables: {', '.join(missing)}"
            )

        _KNOWN_PLACEHOLDERS = {
            "your-secret-key-here-change-in-production",
            "changeme",
            "secret",
        }
        if cls.JWT_SECRET_KEY.lower() in _KNOWN_PLACEHOLDERS:
            raise ValueError(
                "JWT_SECRET_KEY must be changed from its placeholder value"
            )

        if cls.is_production() and cls.DEBUG:
            raise ValueError(
                "DEBUG must not be True when APP_ENVIRONMENT is 'production'"
            )

        cutover_raw = (cls.BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT or "").strip()
        if cutover_raw:
            from datetime import datetime

            try:
                normalized = cutover_raw.replace("Z", "+00:00")
                parsed = datetime.fromisoformat(normalized)
            except ValueError as exc:
                raise ValueError(
                    "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT must be a "
                    "timezone-aware ISO-8601 datetime (Z or explicit offset)"
                ) from exc
            if parsed.tzinfo is None:
                raise ValueError(
                    "BIO_AI_REPORTS_UNCERTAIN_AUDIT_CUTOVER_AT must include a timezone "
                    "(use Z or an explicit offset)"
                )

        # API workers never call validate() and clamp at use; CLI jobs do call it.
        # Apply the same clamp here (warn, don't raise) so both behave identically.
        configured_lock_timeout_ms = cls.BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS
        effective_lock_timeout_ms = effective_registration_lock_timeout_ms(
            configured_lock_timeout_ms
        )
        if int(configured_lock_timeout_ms or 0) != effective_lock_timeout_ms:
            logger.warning(
                "BIO_AI_REGISTRATION_LOCK_TIMEOUT_MS=%r is outside 1000-300000 ms "
                "(or unset); using %d ms (acquisition wait only)",
                configured_lock_timeout_ms,
                effective_lock_timeout_ms,
            )
    
    @classmethod
    def is_production(cls) -> bool:
        """Check if running in production environment."""
        return cls.APP_ENVIRONMENT.lower() == "production"
    
    @classmethod
    def is_development(cls) -> bool:
        """Check if running in development environment."""
        return cls.APP_ENVIRONMENT.lower() == "development"
    
    @classmethod
    def is_testing(cls) -> bool:
        """Check if running in test environment."""
        return cls.APP_ENVIRONMENT.lower() == "testing"

    @classmethod
    def get_otp_hmac_secret(cls) -> str:
        """Return dedicated OTP HMAC secret, falling back to JWT_SECRET_KEY."""
        return cls.OTP_HMAC_SECRET or cls.JWT_SECRET_KEY

    @classmethod
    def get_refresh_token_secret(cls) -> str:
        """Return dedicated refresh-token HMAC secret, falling back to JWT_SECRET_KEY."""
        return cls.REFRESH_TOKEN_SECRET or cls.JWT_SECRET_KEY

    @classmethod
    def get_healthians_webhook_forward_urls(cls) -> list[str]:
        """Parse comma-separated Healthians webhook forward targets."""
        return [
            url.strip()
            for url in cls.HEALTHIANS_WEBHOOK_FORWARD_URL.split(",")
            if url.strip()
        ]

    def get_bypass_otp_by_phone(self) -> dict[str, str]:
        """Map phone lookup candidates to bypass OTP codes from BYPASS_OTP_BY_PHONE."""
        raw = self.BYPASS_OTP_BY_PHONE or ""
        cache_key = getattr(self, "_bypass_otp_cache_key", None)
        if cache_key == raw:
            return getattr(self, "_bypass_otp_by_phone_index", {})
        self._bypass_otp_cache_key = raw
        self._bypass_otp_by_phone_index = self._build_bypass_otp_by_phone_index(raw)
        return self._bypass_otp_by_phone_index

    @staticmethod
    def _build_bypass_otp_by_phone_index(raw: str) -> dict[str, str]:
        index: dict[str, str] = {}
        for segment in raw.split(","):
            entry = segment.strip()
            if not entry:
                continue
            if ":" not in entry:
                logger.warning("Skipping invalid BYPASS_OTP_BY_PHONE entry (missing colon): %r", entry)
                continue
            phone_part, otp_part = entry.split(":", 1)
            phone = phone_part.strip()
            otp = otp_part.strip()
            if not phone or not otp:
                logger.warning("Skipping invalid BYPASS_OTP_BY_PHONE entry (empty phone or otp): %r", entry)
                continue
            for candidate in phone_lookup_candidates(phone, strict=False):
                index[candidate] = otp
        return index


# Create a singleton instance
settings = Settings()
settings._bypass_otp_cache_key = None
settings._bypass_otp_by_phone_index = {}
