"""H1: clear the slug's S3 key before regenerating. M4: trust X-Report-Url only for the same slug/origin."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from modules.bioai_report.pdf_registration import (
    _clear_bioai_s3_key_before_regenerate,
    _legacy_report_url_for_slug,
)

BASE = "https://bio-ai-reports.supershyft.com"
SLUG = "stable-slug-123"


# ── H1: pre-regenerate key clear ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clear_updates_only_rows_with_this_slugs_key_and_commits():
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()

    await _clear_bioai_s3_key_before_regenerate(db, slug=SLUG)

    db.execute.assert_awaited_once()
    stmt = db.execute.await_args.args[0]
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert sql.startswith("UPDATE individual_health_report SET report_s3_key=NULL")
    assert "WHERE individual_health_report.report_s3_key = 'bioai/stable-slug-123.pdf'" in sql
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_clear_failure_propagates_so_regenerate_is_not_attempted():
    db = MagicMock()
    db.execute = AsyncMock(side_effect=RuntimeError("db down"))
    db.commit = AsyncMock()
    with pytest.raises(RuntimeError):
        await _clear_bioai_s3_key_before_regenerate(db, slug=SLUG)
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_clear_rejects_empty_slug():
    db = MagicMock()
    db.execute = AsyncMock()
    db.commit = AsyncMock()
    with pytest.raises(ValueError):
        await _clear_bioai_s3_key_before_regenerate(db, slug="  ")
    db.execute.assert_not_awaited()


# ── M4: X-Report-Url trust ───────────────────────────────────────────────────


@pytest.fixture
def base_url(monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL", BASE
    )


@pytest.mark.parametrize(
    "header_url",
    [f"{BASE}/r/{SLUG}", f"{BASE}/r/{SLUG}/", f"HTTPS://BIO-AI-REPORTS.SUPERSHYFT.COM/r/{SLUG}"],
)
def test_matching_header_url_is_used(base_url, header_url):
    assert _legacy_report_url_for_slug(SLUG, report_url=header_url) == header_url


@pytest.mark.parametrize(
    "header_url",
    [
        f"{BASE}/r/other-slug",  # different slug
        f"https://evil.example.com/r/{SLUG}",  # different host
        f"http://bio-ai-reports.supershyft.com/r/{SLUG}",  # different scheme
        f"{BASE}/x/{SLUG}",  # not a permanent URL
        "",
        None,
    ],
)
def test_mismatched_or_missing_header_url_falls_back_to_base(base_url, header_url):
    assert _legacy_report_url_for_slug(SLUG, report_url=header_url) == f"{BASE}/r/{SLUG}"


def test_without_base_url_only_same_slug_header_is_accepted(monkeypatch):
    monkeypatch.setattr(
        "modules.bioai_report.pdf_registration.settings.BIO_AI_REPORTS_BASE_URL", ""
    )
    same = f"https://host.example/r/{SLUG}"
    assert _legacy_report_url_for_slug(SLUG, report_url=same) == same
    from core.exceptions import AppError

    with pytest.raises(AppError):
        _legacy_report_url_for_slug(SLUG, report_url="https://host.example/r/other")


# ── H1 against real PostgreSQL ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clear_runs_against_real_table_and_only_touches_this_slug(test_db_session):
    """Real UPDATE + commit: rows for this slug lose the key, other rows keep theirs."""
    from sqlalchemy import select

    from modules.reports.models import IndividualHealthReport
    from tests.modules.questionnaire.test_questionnaire_user_routes import _ensure_test_engagement
    from tests.modules.webhooks.test_aurae_webhook import (
        _seed_vifc_instance,
        _seed_vifc_package,
        _seed_vifc_user,
    )

    await _ensure_test_engagement(test_db_session)
    pkg_id = await _seed_vifc_package(test_db_session, package_id=9926)
    rows = {
        # (user_id, assessment_instance_id): (report_url, report_s3_key)
        (99261, 99262): (f"{BASE}/r/{SLUG}", f"bioai/{SLUG}.pdf"),
        (99263, 99264): (f"{BASE}/r/other-slug", "bioai/other-slug.pdf"),
    }
    for (uid, aid), (url, key) in rows.items():
        await _seed_vifc_user(test_db_session, user_id=uid)
        await _seed_vifc_instance(
            test_db_session, assessment_instance_id=aid, user_id=uid, package_id=pkg_id
        )
        test_db_session.add(
            IndividualHealthReport(
                user_id=uid,
                engagement_id=1,
                assessment_instance_id=aid,
                report_url=url,
                report_s3_key=key,
            )
        )
    await test_db_session.commit()

    await _clear_bioai_s3_key_before_regenerate(test_db_session, slug=SLUG)

    test_db_session.expire_all()
    got = {
        r.assessment_instance_id: (r.report_url, r.report_s3_key)
        for r in (
            await test_db_session.execute(
                select(IndividualHealthReport).where(
                    IndividualHealthReport.assessment_instance_id.in_([99262, 99264])
                )
            )
        ).scalars()
    }
    assert got[99262] == (f"{BASE}/r/{SLUG}", None)  # URL kept, key cleared
    assert got[99264] == (f"{BASE}/r/other-slug", "bioai/other-slug.pdf")  # untouched
