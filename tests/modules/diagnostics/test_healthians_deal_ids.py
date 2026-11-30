"""Unit tests for Healthians custom-package deal_id resolution."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from core.exceptions import AppError
from modules.diagnostics.healthians.deal_ids import resolve_healthians_deal_ids


def _pkg(**fields):
    defaults = {
        "diagnostic_package_id": 10,
        "external_package_code": "119",
        "diagnostic_provider": "healthians",
        "created_by_user_id": None,
        "package_name": "Pkg",
    }
    defaults.update(fields)
    return SimpleNamespace(**defaults)


def _group(*, group_id: int, external_test_group_code: str | None, tests: list):
    return (
        SimpleNamespace(
            group_id=group_id,
            group_name=f"G{group_id}",
            external_test_group_code=external_test_group_code,
        ),
        tests,
    )


def _test(*, test_id: int, name: str, healthians_parameter_key: str | None):
    return SimpleNamespace(
        test_id=test_id,
        test_name=name,
        healthians_parameter_key=healthians_parameter_key,
        orangehealth_parameter_key=None,
    )


@pytest.fixture
def mock_product_api():
    with (
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_access_token",
            new_callable=AsyncMock,
            return_value="token",
        ),
        patch(
            "modules.diagnostics.healthians.deal_ids.healthians_client.get_product_details",
            new_callable=AsyncMock,
        ) as get_product_details,
        patch(
            "modules.diagnostics.healthians.client.clear_product_details_cache",
        ),
    ):
        from modules.diagnostics.healthians.client import clear_product_details_cache

        clear_product_details_cache()
        yield get_product_details
        clear_product_details_cache()


@pytest.mark.asyncio
async def test_public_package_uses_package_code_only(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    deal_ids = await resolve_healthians_deal_ids(db, _pkg(created_by_user_id=None, external_package_code="2002"), repository=repo)
    assert deal_ids == ["package_2002"]
    repo.get_package_test_groups.assert_not_awaited()
    mock_product_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_public_package_missing_code_raises(mock_product_api):
    db = AsyncMock()
    with pytest.raises(AppError) as exc:
        await resolve_healthians_deal_ids(db, _pkg(created_by_user_id=None, external_package_code=None))
    assert exc.value.error_code == "INVALID_PACKAGE"
    mock_product_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_custom_package_fully_covered_by_package_constituents(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(
            group_id=1,
            external_test_group_code="571",
            tests=[
                _test(test_id=1, name="A", healthians_parameter_key="10"),
                _test(test_id=2, name="B", healthians_parameter_key="20"),
            ],
        )
    ]
    mock_product_api.return_value = {
        "name": "Pkg",
        "constituents": [{"id": "10", "name": "A"}, {"id": "20", "name": "B"}],
    }

    deal_ids = await resolve_healthians_deal_ids(
        db,
        _pkg(created_by_user_id=99, external_package_code="119"),
        repository=repo,
    )
    assert deal_ids == ["package_119"]
    assert mock_product_api.await_count == 1
    assert mock_product_api.await_args.args[1] == 119
    assert mock_product_api.await_args.kwargs["deal_type"] == "package"


@pytest.mark.asyncio
async def test_custom_package_gap_filled_with_profile_and_parameters(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(
            group_id=1,
            external_test_group_code="571",
            tests=[
                _test(test_id=1, name="Covered", healthians_parameter_key="10"),
                _test(test_id=2, name="InProfile", healthians_parameter_key="20"),
                _test(test_id=3, name="Extra", healthians_parameter_key="30"),
            ],
        )
    ]

    async def _product(_token, deal_type_id, *, deal_type="package"):
        if deal_type == "package":
            return {"name": "Pkg", "constituents": [{"id": "10", "name": "Covered"}]}
        return {"name": "Profile", "constituents": [{"id": "20", "name": "InProfile"}]}

    mock_product_api.side_effect = _product

    deal_ids = await resolve_healthians_deal_ids(
        db,
        _pkg(created_by_user_id=99, external_package_code="119"),
        repository=repo,
    )
    assert deal_ids == ["package_119", "profile_571", "parameter_30"]
    assert mock_product_api.await_count == 2


@pytest.mark.asyncio
async def test_custom_package_gap_without_group_code_uses_parameters(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(
            group_id=1,
            external_test_group_code=None,
            tests=[
                _test(test_id=1, name="Covered", healthians_parameter_key="10"),
                _test(test_id=2, name="Extra1", healthians_parameter_key="625"),
                _test(test_id=3, name="Extra2", healthians_parameter_key="6"),
            ],
        )
    ]
    mock_product_api.return_value = {
        "name": "Pkg",
        "constituents": [{"id": "10", "name": "Covered"}],
    }

    deal_ids = await resolve_healthians_deal_ids(
        db,
        _pkg(created_by_user_id=99, external_package_code="119"),
        repository=repo,
    )
    assert deal_ids == ["package_119", "parameter_6", "parameter_625"]
    assert mock_product_api.await_count == 1


@pytest.mark.asyncio
async def test_custom_package_without_package_code_mixes_profiles_and_parameters(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(
            group_id=1,
            external_test_group_code="1",
            tests=[
                _test(test_id=1, name="P1", healthians_parameter_key="10"),
                _test(test_id=2, name="P2", healthians_parameter_key="20"),
            ],
        ),
        _group(
            group_id=2,
            external_test_group_code=None,
            tests=[
                _test(test_id=3, name="Solo", healthians_parameter_key="625"),
            ],
        ),
    ]
    mock_product_api.return_value = {
        "name": "Profile",
        "constituents": [{"id": "10", "name": "P1"}],
    }

    deal_ids = await resolve_healthians_deal_ids(
        db,
        _pkg(created_by_user_id=99, external_package_code=None),
        repository=repo,
    )
    assert deal_ids == ["profile_1", "parameter_20", "parameter_625"]
    assert "package_0" not in deal_ids
    assert mock_product_api.await_count == 1
    assert mock_product_api.await_args.kwargs["deal_type"] == "profile"


@pytest.mark.asyncio
async def test_custom_package_unmapped_test_raises(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(
            group_id=1,
            external_test_group_code=None,
            tests=[
                _test(test_id=1, name="Unmapped", healthians_parameter_key=None),
            ],
        )
    ]
    mock_product_api.return_value = {"name": "Pkg", "constituents": []}

    with pytest.raises(AppError) as exc:
        await resolve_healthians_deal_ids(
            db,
            _pkg(created_by_user_id=99, external_package_code="119"),
            repository=repo,
        )
    assert exc.value.error_code == "HEALTHIANS_DEAL_IDS_UNRESOLVABLE"
    assert "Unmapped" in exc.value.message


@pytest.mark.asyncio
async def test_custom_package_dedupes_deal_ids(mock_product_api):
    db = AsyncMock()
    repo = AsyncMock()
    repo.get_package_test_groups.return_value = [
        _group(
            group_id=1,
            external_test_group_code=None,
            tests=[_test(test_id=1, name="A", healthians_parameter_key="625")],
        ),
        _group(
            group_id=2,
            external_test_group_code=None,
            tests=[_test(test_id=2, name="B", healthians_parameter_key="625")],
        ),
    ]
    mock_product_api.return_value = {"name": "Pkg", "constituents": []}

    deal_ids = await resolve_healthians_deal_ids(
        db,
        _pkg(created_by_user_id=99, external_package_code="119"),
        repository=repo,
    )
    assert deal_ids == ["package_119", "parameter_625"]
