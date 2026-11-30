"""Unit tests for Orange Health order catalog resolution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.exceptions import AppError
from modules.diagnostics.orange_health.booking_helpers import build_orange_health_order_payload
from modules.diagnostics.orange_health.order_catalog import (
    OrangeHealthOrderCatalog,
    build_orange_health_serviceability_v2_body,
    resolve_orange_health_order_catalog,
)


def _pkg(**fields):
    defaults = {
        "diagnostic_package_id": 10,
        "external_package_code": "5",
        "diagnostic_provider": "orange_health",
        "created_by_user_id": None,
        "package_name": "Pkg",
    }
    defaults.update(fields)
    return SimpleNamespace(**defaults)


def _group(*, group_id: int, external_test_group_code: str | None):
    return (
        SimpleNamespace(
            group_id=group_id,
            group_name=f"G{group_id}",
            external_test_group_code=external_test_group_code,
        ),
        [],
    )


@pytest.mark.asyncio
async def test_public_package_uses_package_code_only():
    db = AsyncMock()
    repo = AsyncMock()
    catalog = await resolve_orange_health_order_catalog(
        db,
        _pkg(created_by_user_id=None, external_package_code="2002"),
        repository=repo,
    )
    assert catalog.mode == "package"
    assert catalog.package_id == "2002"
    assert catalog.test_ids == ()
    repo.get_package_test_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_package_missing_code_raises():
    db = AsyncMock()
    with pytest.raises(AppError) as exc:
        await resolve_orange_health_order_catalog(db, _pkg(created_by_user_id=None, external_package_code=None))
    assert exc.value.error_code == "INVALID_PACKAGE"


@pytest.mark.asyncio
async def test_custom_package_with_code_uses_package_only():
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(group_id=1, external_test_group_code="40"),
    ]
    catalog = await resolve_orange_health_order_catalog(
        db,
        _pkg(created_by_user_id=99, external_package_code="5"),
        repository=repo,
    )
    assert catalog.mode == "package"
    assert catalog.package_id == "5"
    repo.get_package_test_groups.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_package_without_code_uses_deduped_group_test_ids():
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(group_id=1, external_test_group_code="40"),
        _group(group_id=2, external_test_group_code="40"),
        _group(group_id=3, external_test_group_code="3"),
    ]
    catalog = await resolve_orange_health_order_catalog(
        db,
        _pkg(created_by_user_id=99, external_package_code=None),
        repository=repo,
    )
    assert catalog.mode == "tests"
    assert catalog.test_ids == ("40", "3")


@pytest.mark.asyncio
async def test_custom_package_missing_group_code_raises():
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(group_id=1, external_test_group_code="40"),
        _group(group_id=2, external_test_group_code=None),
    ]
    with pytest.raises(AppError) as exc:
        await resolve_orange_health_order_catalog(
            db,
            _pkg(created_by_user_id=99, external_package_code=None),
            repository=repo,
        )
    assert exc.value.error_code == "ORANGE_HEALTH_ORDER_CATALOG_UNRESOLVABLE"


def test_build_payload_package_mode():
    catalog = OrangeHealthOrderCatalog(mode="package", package_id="5")
    payload = build_orange_health_order_payload(
        participant_address="Addr",
        latitude=12.9,
        longitude=77.6,
        primary_name="Primary",
        primary_phone="9876543210",
        slot_datetime="2026-02-28T06:00:00",
        partner_notes="",
        user_id=1,
        patient_name="Patient",
        patient_phone="9876543210",
        age=25,
        gender="female",
        catalog=catalog,
    )
    detail = payload["patient_details"][0]
    assert "packages" in detail
    assert detail["packages"] == [{"package_id": "5"}]
    assert "tests" not in detail


def test_serviceability_v2_body_tests_mode():
    catalog = OrangeHealthOrderCatalog(mode="tests", test_ids=("40", "3"))
    body = build_orange_health_serviceability_v2_body(
        latitude=13.01,
        longitude=77.64,
        request_date="2026-03-20",
        catalog=catalog,
    )
    pd = body["details"]["patient_details"][0]
    assert pd["testids"] == [40, 3]
    assert "packageids" not in pd
    assert body["configuration"]["show_slots"] is True


def test_serviceability_v2_body_package_mode():
    catalog = OrangeHealthOrderCatalog(mode="package", package_id="5")
    body = build_orange_health_serviceability_v2_body(
        latitude=13.01,
        longitude=77.64,
        request_date="2026-03-20",
        catalog=catalog,
    )
    pd = body["details"]["patient_details"][0]
    assert pd["packageids"] == [5]
    assert "testids" not in pd


def test_build_payload_tests_mode():
    catalog = OrangeHealthOrderCatalog(mode="tests", test_ids=("40", "3"))
    payload = build_orange_health_order_payload(
        participant_address="Addr",
        latitude=None,
        longitude=None,
        primary_name="Primary",
        primary_phone="9876543210",
        slot_datetime=None,
        partner_notes="",
        user_id=1,
        patient_name="Patient",
        patient_phone="9876543210",
        age=25,
        gender="male",
        catalog=catalog,
    )
    detail = payload["patient_details"][0]
    assert "tests" in detail
    assert detail["tests"] == [{"test_id": "40"}, {"test_id": "3"}]
    assert "packages" not in detail