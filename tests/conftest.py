"""Pytest configuration and shared fixtures.

Database behavior:

- If ``TEST_DATABASE_URL`` is set (recommended): it is copied to ``DATABASE_URL``
  before any app code imports the DB engine. Each session runs
  ``alembic downgrade base`` (ignored if it fails, e.g. empty DB), then
  ``alembic upgrade head`` and ``python -m db.seed --yes``. Tests use a
  session-scoped async engine (no per-test schema drop). Avoid ``DROP SCHEMA
  public`` here: it can orphan PostgreSQL types and break the next ``alembic`` run.

- If ``TEST_DATABASE_URL`` is unset (legacy): tests use ``DATABASE_URL`` and the
  ``test_engine`` fixture drops ``public`` and recreates tables with SQLAlchemy
  metadata for every test — dangerous on a shared dev database.

Tests must still clean up data they insert (see autouse cleanup fixture).
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import asyncpg
from dotenv import load_dotenv

# Load .env before reading TEST_DATABASE_URL (same as core.config).
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

# Must run before any import that reads DATABASE_URL (core.config, db.session).
_use_isolated_test_db = bool(os.getenv("TEST_DATABASE_URL"))
if _use_isolated_test_db:
    os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL", "")

import subprocess
import sys
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from db.base import Base
from modules.audit import models as _audit_models  # noqa: F401
from modules.auth import models as _auth_models  # noqa: F401
from modules.users import models as _users_models  # noqa: F401
from modules.employee import models as _employee_models  # noqa: F401
from modules.export_logs import models as _export_logs_models  # noqa: F401
from modules.partners import models as _partners_models  # noqa: F401
from modules.blog import models as _blog_models  # noqa: F401
from modules.engagements import models as _engagements_models  # noqa: F401
from modules.organizations import models as _organizations_models  # noqa: F401
from modules.assessments import models as _assessments_models  # noqa: F401
from modules.questionnaire import models as _questionnaire_models  # noqa: F401
from modules.diagnostics import models as _diagnostics_models  # noqa: F401
from modules.reports import models as _reports_models  # noqa: F401
from modules.platform_settings import models as _platform_settings_models  # noqa: F401
from modules.experts import models as _experts_models  # noqa: F401
from modules.notifications import models as _notifications_models  # noqa: F401
from modules.support import models as _support_models  # noqa: F401

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from core.config import settings
from core.rate_limit import limiter
from core.exceptions import add_exception_handlers
from core.logging import request_id_middleware
from db.session import get_db
from modules.auth.dependencies import get_auth_service
from modules.auth.router import router as auth_router
from modules.engagements.router import router as engagements_router
from modules.engagements.user_onboarding_payload_fields_router import (
    router as user_onboarding_payload_fields_router,
)
from modules.engagements.console.router import router as engagement_console_router
from modules.engagements.assessment_packages_router import (
    router as engagement_assessment_packages_router,
)
from modules.checklists.router import router as checklists_router
from modules.organizations.router import router as organizations_router
from modules.users.router import router as users_router
from modules.users.superclub_router import router as superclub_router
from modules.employee.router import router as employees_router
from modules.partners.router import router as partners_router
from modules.staff_auth.router import router as staff_auth_router
from modules.assessments.router import router as assessments_router
from modules.assessments.packages_router import router as assessment_packages_router
from modules.questionnaire.router import router as questionnaire_router
from modules.reports.router import router as reports_router
from modules.reports.camp_report_sections_router import router as camp_report_sections_router
from modules.reports.camp_reports_router import router as camp_reports_router
from modules.bioai_report.router import router as bioai_report_router
from modules.platform_settings.router import router as platform_settings_router
from modules.bookings.router import router as bookings_router
from modules.payments.routes import router as payments_router
from modules.experts.router import router as experts_router, portal_router as experts_portal_router
from modules.uploads.router import router as uploads_router
from modules.notifications.router import router as notifications_router
from modules.webhooks.router import router as webhooks_router
from modules.server_health.router import router as server_health_router
from modules.dashboard.router import router as dashboard_router
from modules.diagnostics.router import router as diagnostics_router
from modules.diagnostics.public_router import router as diagnostics_public_router
from modules.support.router import router as support_router
from modules.audit.router import router as audit_router
from modules.geocoding.router import router as geocode_router
from modules.engagement_types.router import router as engagement_types_router
from modules.notification_events.router import router as notification_events_router
from modules.engagement_notifications.router import router as engagement_notifications_router
from modules.experts.router import expert_types_router
from modules.diagnostics.healthians.router import router as healthians_router
from modules.diagnostics.orange_health.router import router as orange_health_router
from modules.diagnostics.redcliffe.router import router as redcliffe_router
from modules.integrations.router import router as integrations_router
from modules.employee.permissions import authorize_inferior_admin_request
from modules.export_logs.router import router as export_logs_router
from modules.discounts.router import router as discounts_router
from modules.db_health.router import router as db_health_router
from modules.uploads.user_pdf_router import router as user_pdf_upload_router
from modules.blog.router import router as blog_router


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _run_subprocess(argv: list[str]) -> None:
    result = subprocess.run(
        argv,
        cwd=_project_root(),
        env=os.environ.copy(),
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        out = (result.stdout or "") + (result.stderr or "")
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(argv)}\n{out}"
        )


def _recreate_guarded_local_test_database(database_url: str) -> bool:
    """Recreate only the dedicated local test database; never a shared database."""

    url = make_url(database_url)
    host = (url.host or "").strip("[]").lower()
    database = url.database or ""
    if host not in {"localhost", "127.0.0.1", "::1"} or database != "supershyft_test":
        return False

    async def recreate() -> None:
        connection = await asyncpg.connect(
            user=url.username,
            password=url.password,
            host=url.host or "localhost",
            port=url.port or 5432,
            database="postgres",
        )
        try:
            await connection.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                database,
            )
            quoted_database = '"' + database.replace('"', '""') + '"'
            await connection.execute(f"DROP DATABASE IF EXISTS {quoted_database}")
            await connection.execute(f"CREATE DATABASE {quoted_database}")
        finally:
            await connection.close()

    asyncio.run(recreate())
    return True


def pytest_sessionstart(session: pytest.Session) -> None:
    if not _use_isolated_test_db:
        return

    os.environ.setdefault(
        "JWT_SECRET_KEY",
        os.getenv("JWT_SECRET_KEY", "test-pytest-jwt-secret-16+"),
    )

    db_url = os.getenv("DATABASE_URL", "")
    if not db_url:
        raise RuntimeError("TEST_DATABASE_URL / DATABASE_URL is required for isolated test DB")

    if not _recreate_guarded_local_test_database(db_url):
        # Non-local environments must prove that a normal downgrade succeeds.
        # Never silently continue with a dirty or partially migrated database.
        _run_subprocess([sys.executable, "-m", "alembic", "downgrade", "base"])
    _run_subprocess([sys.executable, "-m", "alembic", "upgrade", "head"])
    result = subprocess.run(
        [sys.executable, "-m", "db.seed", "--yes"],
        cwd=_project_root(),
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed ({result.returncode}): db.seed\n"
            f"{(result.stdout or '') + (result.stderr or '')}"
        )


@pytest.fixture(autouse=True)
def _default_bioai_report_not_generated(monkeypatch, request):
    """Most tests assume Metsights BioAI report is not generated yet (submit/push allowed)."""
    if request.node.fspath and "test_report_guard.py" in str(request.node.fspath):
        return

    async def _false(self, *, record_id: str, assessment_type_code: str | None):
        return False

    monkeypatch.setattr(
        "modules.metsights.service.MetsightsService.is_bioai_report_generated",
        _false,
    )


@pytest.fixture(autouse=True)
def _set_test_settings():
    """Set required settings for tests."""
    settings.JWT_SECRET_KEY = settings.JWT_SECRET_KEY or "test-secret"
    settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES = 5
    settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS = 7
    settings.ALLOW_BYPASS_OTP = False
    settings.BYPASS_OTP_BY_PHONE = ""
    settings._bypass_otp_cache_key = None
    settings._bypass_otp_by_phone_index = {}


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Avoid cross-test rate limit failures on shared session-scoped app."""
    from core.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


class CapturingNotificationsService:
    """Notifications service mock that captures OTP dispatch calls for tests."""

    def __init__(self):
        from modules.metsights.client import MetsightsClient
        from modules.metsights.service import MetsightsService
        from modules.notifications.repository import NotificationsRepository
        from modules.notifications.service import NotificationsService

        self._delegate = NotificationsService(
            repository=NotificationsRepository(),
            metsights_service=MetsightsService(client=MetsightsClient()),
        )
        self._repo = self._delegate._repo
        self.last_dispatch: dict | None = None
        self.last_otp: str | None = None
        self.dispatches: list[dict] = []

    def __getattr__(self, name: str):
        return getattr(self._delegate, name)

    def reset_captures(self) -> None:
        self.last_dispatch = None
        self.last_otp = None
        self.dispatches = []

    async def dispatch(
        self,
        db: AsyncSession,
        *,
        payload,
        triggered_by_user_id: int | None = None,
    ) -> dict:
        captured = {
            "service_key": payload.service_key,
            "user_ids": list(payload.user_ids),
            "otp": payload.otp,
        }
        self.last_dispatch = captured
        self.dispatches.append(captured)
        self.last_otp = payload.otp
        return {
            "notification_id": 1,
            "status": "pending",
            "message": "Webhook called successfully",
        }

    async def dispatch_to_contacts(
        self,
        db: AsyncSession,
        *,
        service_key: str,
        contacts: list[dict],
        otp: str | None = None,
        **kwargs: object,
    ) -> dict:
        captured = {
            "service_key": service_key,
            "contacts": list(contacts),
            "otp": otp,
        }
        self.last_dispatch = captured
        self.dispatches.append(captured)
        self.last_otp = otp
        return {
            "notification_id": 1,
            "status": "pending",
            "message": "Webhook called successfully",
        }

async def _ensure_required_tables(connection) -> None:
    """Recreate all tables for tests (legacy path only).

    Drops everything first so schema changes apply immediately without Alembic.
    """
    await connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
    await connection.execute(text("CREATE SCHEMA public"))
    await connection.execute(text("GRANT ALL ON SCHEMA public TO public"))
    await connection.execute(text("GRANT ALL ON SCHEMA public TO CURRENT_USER"))
    await connection.run_sync(Base.metadata.create_all)


async def _create_test_engine_legacy():
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required to run DB-backed tests")

    engine = create_async_engine(database_url, echo=False, pool_pre_ping=True)

    async with engine.begin() as conn:
        await _ensure_required_tables(conn)

    return engine


if _use_isolated_test_db:

    @pytest_asyncio.fixture(scope="session", loop_scope="session")
    async def test_engine():
        database_url = os.getenv("DATABASE_URL")
        if not database_url:
            raise RuntimeError("TEST_DATABASE_URL is required for isolated test DB mode")

        engine = create_async_engine(database_url, echo=False, pool_pre_ping=True)
        yield engine
        await engine.dispose()

else:

    @pytest_asyncio.fixture(loop_scope="session")
    async def test_engine():
        engine = await _create_test_engine_legacy()
        yield engine
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def test_db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    """Create a new DB session for each test."""
    session_factory = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@pytest.fixture
def capturing_notifications_service() -> CapturingNotificationsService:
    return CapturingNotificationsService()


async def _ensure_otp_notification_services(session: AsyncSession) -> None:
    from sqlalchemy import select

    from modules.notifications.models import NotificationService

    for sk, channel, extra in (
        (
            "whatapi-otp",
            "whatsapp",
            {
                "display_name": "WhatsApp OTP",
                "template_name": "otpmsg",
                "require_otp": True,
            },
        ),
        (
            "email-otp",
            "email",
            {
                "display_name": "Email OTP",
                "email_subject": "Your OTP",
                "email_body": "Your code is {{otp.otp}}",
                "require_otp": True,
            },
        ),
    ):
        exists = (
            await session.execute(
                select(NotificationService.notification_service_id).where(
                    NotificationService.service_key == sk
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            session.add(
                NotificationService(
                    service_key=sk,
                    display_name=extra["display_name"],
                    channel=channel,
                    is_active=True,
                    require_otp=extra.get("require_otp", False),
                    template_name=extra.get("template_name"),
                    email_subject=extra.get("email_subject"),
                    email_body=extra.get("email_body"),
                )
            )
    await session.commit()


def _wire_capturing_notification_engine(
    capturing_notifications_service: CapturingNotificationsService,
) -> None:
    import modules.notifications.engine as notification_engine_mod
    from modules.notifications.engine import NotificationEngine, reset_notification_engine

    reset_notification_engine()
    notification_engine_mod._engine = NotificationEngine(
        notifications_service=capturing_notifications_service,
        notifications_repository=capturing_notifications_service._repo,
    )


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _seed_otp_notification_services_for_tests(
    test_db_session: AsyncSession,
) -> None:
    await _ensure_otp_notification_services(test_db_session)


@pytest.fixture
def auth_service(capturing_notifications_service: CapturingNotificationsService):
    """Real AuthService wired with a capturing notifications service."""

    _wire_capturing_notification_engine(capturing_notifications_service)

    from modules.audit.repository import AuditRepository
    from modules.audit.service import AuditService
    from modules.auth.repository import AuthRepository
    from modules.auth.service import AuthService
    from modules.users.repository import UsersRepository
    from modules.users.service import UsersService

    return AuthService(
        repository=AuthRepository(),
        users_service=UsersService(UsersRepository()),
        audit_service=AuditService(AuditRepository()),
        notifications_service=capturing_notifications_service,
    )


@pytest_asyncio.fixture(loop_scope="session")
async def fastapi_app(
    test_db_session: AsyncSession,
    auth_service,
    capturing_notifications_service: CapturingNotificationsService,
) -> FastAPI:
    """FastAPI app wired to the real DB and a capturing notifications service."""

    from modules.notifications.delivery_scheduler import bind_notification_delivery_scheduler

    app = FastAPI(
        dependencies=[
            Depends(authorize_inferior_admin_request),
            Depends(bind_notification_delivery_scheduler),
        ],
    )
    add_exception_handlers(app)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.middleware("http")(request_id_middleware)
    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(superclub_router)
    app.include_router(organizations_router)
    app.include_router(engagements_router)
    app.include_router(user_onboarding_payload_fields_router)
    app.include_router(engagement_console_router)
    app.include_router(engagement_assessment_packages_router)
    app.include_router(checklists_router)
    app.include_router(export_logs_router)
    app.include_router(employees_router)
    app.include_router(partners_router)
    app.include_router(staff_auth_router)
    app.include_router(assessments_router)
    app.include_router(assessment_packages_router)
    app.include_router(questionnaire_router)
    app.include_router(camp_reports_router)
    app.include_router(reports_router)
    app.include_router(bioai_report_router)
    app.include_router(camp_report_sections_router)
    app.include_router(platform_settings_router)
    app.include_router(payments_router)
    app.include_router(bookings_router)
    app.include_router(experts_portal_router)
    app.include_router(experts_router)
    app.include_router(uploads_router)
    app.include_router(user_pdf_upload_router)
    app.include_router(notifications_router)
    app.include_router(webhooks_router)
    app.include_router(integrations_router)
    app.include_router(server_health_router)
    app.include_router(dashboard_router)
    app.include_router(diagnostics_router)
    app.include_router(diagnostics_public_router)
    app.include_router(support_router)
    app.include_router(audit_router)
    app.include_router(geocode_router)
    app.include_router(db_health_router)
    app.include_router(discounts_router)
    app.include_router(engagement_types_router)
    app.include_router(notification_events_router)
    app.include_router(engagement_notifications_router)
    app.include_router(expert_types_router)
    app.include_router(healthians_router)
    app.include_router(orange_health_router)
    app.include_router(redcliffe_router)
    app.include_router(blog_router)

    async def _get_test_db():
        yield test_db_session

    app.dependency_overrides[get_db] = _get_test_db
    app.dependency_overrides[get_auth_service] = lambda: auth_service

    from modules.notifications.dependencies import get_notifications_service

    app.dependency_overrides[get_notifications_service] = lambda: capturing_notifications_service

    from modules.users.dependencies import get_users_service as _get_users_service_dep

    def _get_users_service_for_tests():
        from modules.audit.repository import AuditRepository
        from modules.audit.service import AuditService
        from modules.assessments.dependencies import get_assessments_service
        from modules.engagements.dependencies import get_engagements_service
        from modules.metsights.dependencies import get_metsights_service
        from modules.questionnaire.dependencies import get_questionnaire_user_service
        from modules.platform_settings.dependencies import get_platform_settings_service_readonly
        from modules.payments.services import PaymentsService
        from modules.users.repository import UsersRepository
        from modules.users.service import UsersService
        from modules.aurae.dependencies import get_aurae_service

        return UsersService(
            repository=UsersRepository(),
            audit_service=AuditService(AuditRepository()),
            engagements_service=get_engagements_service(),
            assessments_service=get_assessments_service(),
            platform_settings_service=get_platform_settings_service_readonly(),
            metsights_service=get_metsights_service(),
            payments_service=PaymentsService(),
            notifications_service=capturing_notifications_service,
            questionnaire_service=get_questionnaire_user_service(),
            aurae_service=get_aurae_service(),
        )

    app.dependency_overrides[_get_users_service_dep] = _get_users_service_for_tests

    await _ensure_otp_notification_services(test_db_session)
    _wire_capturing_notification_engine(capturing_notifications_service)

    app.state.capturing_notifications_service = capturing_notifications_service

    return app


@pytest_asyncio.fixture(loop_scope="session")
async def async_client(fastapi_app: FastAPI):
    """Async HTTP client for the FastAPI app."""
    transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest_asyncio.fixture(autouse=True, loop_scope="session")
async def _cleanup_auth_test_rows(test_db_session: AsyncSession):
    """Remove rows created by tests.

    Legacy mode also wipes reference-like tables because the next test rebuilds an
    empty schema. Isolated mode keeps ``db.seed`` reference data between tests.
    """
    yield

    # If a test failed mid-transaction, the connection can be left in an aborted state.
    # Rollback first so cleanup queries can run.
    await test_db_session.rollback()

    # Delete audit logs first - they reference auth_otp_sessions
    if _use_isolated_test_db:
        _non_seed_users = "user_id NOT IN (1, 2)"
    else:
        _non_seed_users = "user_id >= 1001 AND user_id < 10000"
    await test_db_session.execute(text(f"DELETE FROM data_audit_logs WHERE {_non_seed_users}"))
    await test_db_session.execute(text("DELETE FROM export_logs"))
    await test_db_session.execute(text("DELETE FROM server_health_host_state"))
    await test_db_session.execute(text("DELETE FROM integration_sync_logs"))
    await test_db_session.execute(text(f"DELETE FROM auth_otp_sessions WHERE {_non_seed_users}"))
    await test_db_session.execute(text(f"DELETE FROM auth_tokens WHERE {_non_seed_users}"))
    await test_db_session.execute(text("DELETE FROM employee_auth_otp_sessions"))
    await test_db_session.execute(text("DELETE FROM employee_auth_tokens"))
    await test_db_session.execute(text("DELETE FROM partner_auth_otp_sessions"))
    await test_db_session.execute(text("DELETE FROM partner_auth_tokens"))
    await test_db_session.execute(text("DELETE FROM questionnaire_responses"))
    await test_db_session.execute(text("DELETE FROM questionnaire_healthy_habit_rules"))
    await test_db_session.execute(text("DELETE FROM assessment_category_progress"))
    await test_db_session.execute(text("DELETE FROM individual_health_report"))
    await test_db_session.execute(text("DELETE FROM camp_reports"))
    await test_db_session.execute(text("DELETE FROM reports_user_sync_state"))
    await test_db_session.execute(text("DELETE FROM consultation_bookings"))
    await test_db_session.execute(text("DELETE FROM engagement_participants"))
    await test_db_session.execute(text("DELETE FROM notifications"))
    await test_db_session.execute(text("DELETE FROM assessment_instances"))
    await test_db_session.execute(text("DELETE FROM onboarding_assistant_assignment"))
    await test_db_session.execute(text("DELETE FROM platform_settings"))
    if _use_isolated_test_db:
        # Restore B2C defaults (matches db.seed); tests that customize settings delete/replace this row.
        await test_db_session.execute(
            text(
                "INSERT INTO platform_settings (settings_id, b2c_default_assessment_package_id, b2c_default_diagnostic_package_id) "
                "VALUES (1, 1, 6) "
                "ON CONFLICT (settings_id) DO UPDATE SET "
                "b2c_default_assessment_package_id = EXCLUDED.b2c_default_assessment_package_id, "
                "b2c_default_diagnostic_package_id = EXCLUDED.b2c_default_diagnostic_package_id"
            )
        )
    await test_db_session.execute(text("DELETE FROM engagement_notifications"))
    await test_db_session.execute(text("DELETE FROM engagements"))
    if _use_isolated_test_db:
        # Tests insert ad-hoc assessment_packages; seed keeps MET_BASIC / MET_PRO / FitPrint as ids 1–3.
        await test_db_session.execute(
            text(
                "DELETE FROM assessment_package_categories "
                "WHERE package_id NOT IN (1, 2, 3) OR category_id > 5"
            )
        )
        await test_db_session.execute(
            text("DELETE FROM assessment_packages WHERE package_id NOT IN (1, 2, 3)")
        )
        # After package↔category links for ad-hoc packages are gone, drop test questionnaire rows.
        await test_db_session.execute(text("DELETE FROM questionnaire_options WHERE question_id > 39"))
        await test_db_session.execute(
            text(
                "DELETE FROM questionnaire_category_questions WHERE category_id > 5 OR question_id > 39"
            )
        )
        await test_db_session.execute(text("DELETE FROM questionnaire_definitions WHERE question_id > 39"))
        await test_db_session.execute(text("DELETE FROM questionnaire_categories WHERE category_id > 5"))
        await test_db_session.execute(text("DELETE FROM user_preferences WHERE user_id NOT IN (1, 2)"))
    await test_db_session.execute(text("DELETE FROM organizations"))
    await test_db_session.execute(text("DELETE FROM expert_reviews"))
    await test_db_session.execute(text("DELETE FROM expert_expertise_tags"))
    await test_db_session.execute(text("DELETE FROM experts"))
    await test_db_session.execute(text("DELETE FROM keywords"))
    await test_db_session.execute(text("DELETE FROM posts"))
    await test_db_session.execute(text("DELETE FROM authors"))
    await test_db_session.execute(text("DELETE FROM categories"))
    await test_db_session.execute(text("DELETE FROM partners"))
    await test_db_session.execute(
        text(
            "SELECT setval("
            "pg_get_serial_sequence('partners', 'partner_id'), "
            "COALESCE((SELECT MAX(partner_id) FROM partners), 1), true"
            ")"
        )
    )

    if _use_isolated_test_db:
        await test_db_session.execute(text("DELETE FROM employee WHERE employee_id NOT IN (1, 2)"))
        await test_db_session.execute(
            text(
                "SELECT setval("
                "pg_get_serial_sequence('employee', 'employee_id'), "
                "COALESCE((SELECT MAX(employee_id) FROM employee), 1), true"
                ")"
            )
        )
        # Checkout rows reference users and bookings; remove before users to avoid FK teardown failures.
        await test_db_session.execute(
            text(
                "DELETE FROM payments WHERE user_id NOT IN (1, 2) "
                "OR booking_id IN (SELECT booking_id FROM bookings WHERE user_id NOT IN (1, 2)) "
                "OR order_id IN (SELECT order_id FROM orders WHERE user_id NOT IN (1, 2) "
                "OR booking_id IN (SELECT booking_id FROM bookings WHERE user_id NOT IN (1, 2))) "
                "OR order_id IN (SELECT order_id FROM order_bookings WHERE booking_id IN "
                "(SELECT booking_id FROM bookings WHERE user_id NOT IN (1, 2)))"
            )
        )
        await test_db_session.execute(
            text(
                "DELETE FROM order_bookings WHERE booking_id IN "
                "(SELECT booking_id FROM bookings WHERE user_id NOT IN (1, 2)) "
                "OR order_id IN (SELECT order_id FROM orders WHERE user_id NOT IN (1, 2))"
            )
        )
        await test_db_session.execute(
            text(
                "DELETE FROM orders WHERE user_id NOT IN (1, 2) "
                "OR booking_id IN (SELECT booking_id FROM bookings WHERE user_id NOT IN (1, 2)) "
                "OR order_id IN (SELECT order_id FROM order_bookings WHERE booking_id IN "
                "(SELECT booking_id FROM bookings WHERE user_id NOT IN (1, 2)))"
            )
        )
        await test_db_session.execute(text("DELETE FROM bookings WHERE user_id NOT IN (1, 2)"))
        await test_db_session.execute(
            text("DELETE FROM support_tickets WHERE user_id IS NOT NULL AND user_id NOT IN (1, 2)")
        )
    else:
        await test_db_session.execute(text("DELETE FROM assessment_package_categories"))
        await test_db_session.execute(text("DELETE FROM questionnaire_category_questions"))
        await test_db_session.execute(text("DELETE FROM assessment_packages"))
        await test_db_session.execute(text("DELETE FROM questionnaire_options"))
        await test_db_session.execute(text("DELETE FROM questionnaire_definitions"))
        await test_db_session.execute(text("DELETE FROM questionnaire_categories"))
        await test_db_session.execute(text("DELETE FROM diagnostic_package"))
        await test_db_session.execute(text("DELETE FROM employee"))

    if _use_isolated_test_db:
        await test_db_session.execute(text("DELETE FROM users WHERE user_id NOT IN (1, 2)"))
    else:
        await test_db_session.execute(
            text(
                "DELETE FROM users WHERE user_id >= 1001 AND user_id < 10000 "
                "OR phone IN ("
                "'9999999999','8888888888','7777777777','6666666666','5555555555',"
                "'1111111111','2222222222','3333333333','4444444444','7777700000',"
                "'1234567890','1234567891','8877665501','5550000998','9301000000','9411000000','9876543210',"
                "'6100000001','6100000002','6100000003','6100000004','6100000005',"
                "'6111111111','6111111112','6111111113','6111111114'"
                ")"
            )
        )

    await test_db_session.commit()
