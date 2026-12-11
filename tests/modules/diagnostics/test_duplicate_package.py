"""Tests for POST /diagnostic-packages/{package_id}/duplicate."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from modules.diagnostics.models import (
    DiagnosticPackage,
    DiagnosticPackageReason,
    DiagnosticPackageSample,
    DiagnosticPackageTag,
    DiagnosticPackagePreparation,
)
from modules.diagnostics.repository import DiagnosticsRepository


@pytest.mark.asyncio
async def test_duplicate_diagnostic_package_repository(test_db_session: AsyncSession):
    repo = DiagnosticsRepository()

    # Create base diagnostic package
    pkg = DiagnosticPackage(
        reference_id="REF_DUP_TEST",
        package_name="Original Package",
        package_image="http://example.com/pkg.jpg",
        diagnostic_provider="Healthians",
        report_duration_hours=24,
        collection_type="home_collection",
        health_areas_covered="Whole Body",
        about_text="Test Description",
        bookings_count=10,
        price=1500.00,
        original_price=2000.00,
        min_price=1200.00,
        is_most_popular=True,
        gender_suitability="both",
        status="active",
        package_for="public",
    )
    repo_pkg = await repo.create_package(test_db_session, pkg)
    pkg_id = repo_pkg.diagnostic_package_id

    # Add child rows
    reason = DiagnosticPackageReason(
        diagnostic_package_id=pkg_id,
        reason_text="Routine Health Checkup",
        display_order=1,
    )
    tag = DiagnosticPackageTag(
        diagnostic_package_id=pkg_id,
        tag_name="Popular",
        display_order=1,
    )
    sample = DiagnosticPackageSample(
        diagnostic_package_id=pkg_id,
        sample_type="Blood",
        description="Fasting sample",
        display_order=1,
    )
    prep = DiagnosticPackagePreparation(
        diagnostic_package_id=pkg_id,
        preparation_title="10-12 hours fasting required",
        steps=["Do not eat", "Drink water"],
        display_order=1,
    )
    test_db_session.add_all([reason, tag, sample, prep])
    await test_db_session.flush()

    # Duplicate package via repository for one provider
    duplicated = await repo.duplicate_package(
        test_db_session,
        package_id=pkg_id,
        providers=["Healthians"],
    )

    assert duplicated is not None
    assert duplicated.diagnostic_package_id != pkg_id
    assert duplicated.package_name == "Original Package (Copy)"
    assert duplicated.bookings_count == 0
    assert duplicated.status == "inactive"
    assert duplicated.price is None
    assert duplicated.original_price is None
    assert duplicated.min_price is None
    assert duplicated.package_image is None
    assert duplicated.reference_id is None
    assert duplicated.external_package_code is None
    assert duplicated.diagnostic_provider == "Healthians"
    assert duplicated.is_default_for_group is True

    # Verify relations duplicated
    assert len(duplicated.reasons) == 1
    assert duplicated.reasons[0].reason_text == "Routine Health Checkup"

    assert len(duplicated.tags) == 1
    assert duplicated.tags[0].tag_name == "Popular"

    assert len(duplicated.samples) == 1
    assert duplicated.samples[0].sample_type == "Blood"

    assert len(duplicated.preparations) == 1
    assert duplicated.preparations[0].preparation_title == "10-12 hours fasting required"


@pytest.mark.asyncio
async def test_duplicate_diagnostic_package_multiple_providers(test_db_session: AsyncSession):
    repo = DiagnosticsRepository()
    pkg = DiagnosticPackage(
        package_name="Multi Provider Source",
        package_image="http://example.com/pkg.jpg",
        diagnostic_provider="Healthians",
        price=1500.00,
        status="active",
        package_for="public",
    )
    repo_pkg = await repo.create_package(test_db_session, pkg)
    pkg_id = repo_pkg.diagnostic_package_id

    default = await repo.duplicate_package(
        test_db_session,
        package_id=pkg_id,
        providers=["Healthians", "redcliffe"],
    )
    assert default is not None
    assert default.diagnostic_provider == "Healthians"
    assert default.is_default_for_group is True
    assert default.price is None
    assert default.package_image is None
    assert default.package_group_id is not None

    from sqlalchemy import select

    peers = list(
        (
            await test_db_session.execute(
                select(DiagnosticPackage).where(
                    DiagnosticPackage.package_group_id == default.package_group_id
                )
            )
        )
        .scalars()
        .all()
    )
    def _provider_value(p: DiagnosticPackage) -> str:
        raw = p.diagnostic_provider
        return raw.value if hasattr(raw, "value") else str(raw)

    providers = sorted(_provider_value(p) for p in peers)
    assert providers == ["Healthians", "redcliffe"]
    assert all(p.price is None for p in peers)
    assert all(p.package_image is None for p in peers)
    assert all(p.status == "inactive" for p in peers)
    assert sum(1 for p in peers if p.is_default_for_group) == 1


@pytest.mark.asyncio
async def test_duplicate_diagnostic_package_not_found(test_db_session: AsyncSession):
    repo = DiagnosticsRepository()
    duplicated = await repo.duplicate_package(
        test_db_session,
        package_id=999999,
        providers=["Healthians"],
    )
    assert duplicated is None
