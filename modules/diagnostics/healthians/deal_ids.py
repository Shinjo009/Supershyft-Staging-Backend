"""Resolve Healthians booking/slot ``deal_id`` lists for diagnostic packages."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.diagnostics.external_codes import (
    healthians_package_deal_id,
    healthians_product_deal_type_id,
    healthians_profile_deal_type_id,
    provider_parameter_key,
)
from modules.diagnostics.healthians import client as healthians_client
from modules.diagnostics.models import DiagnosticPackage, HealthParameter
from modules.diagnostics.repository import DiagnosticsRepository

logger = logging.getLogger(__name__)

_diagnostics_repo = DiagnosticsRepository()


def is_custom_diagnostic_package(package: DiagnosticPackage) -> bool:
    return getattr(package, "created_by_user_id", None) is not None


def _append_unique(deal_ids: list[str], value: str) -> None:
    if value and value not in deal_ids:
        deal_ids.append(value)


def _constituent_ids(product: dict[str, Any] | None) -> set[str]:
    ids: set[str] = set()
    if not isinstance(product, dict):
        return ids
    for raw in product.get("constituents") or []:
        if not isinstance(raw, dict):
            continue
        cid = str(raw.get("id", "")).strip()
        if cid:
            ids.add(cid)
    return ids


def _parameter_deal_id(parameter_key: str) -> str:
    raw = (parameter_key or "").strip()
    if not raw:
        raise ValueError("empty parameter key")
    if raw.isdigit():
        return f"parameter_{int(raw)}"
    return f"parameter_{raw}"


def _profile_deal_id(external_test_group_code: str) -> str:
    return f"profile_{healthians_profile_deal_type_id(external_test_group_code)}"


async def _fetch_product(*, deal_type: str, external_code: str) -> dict[str, Any]:
    try:
        token = await healthians_client.get_access_token()
        if deal_type == "profile":
            deal_type_id = healthians_profile_deal_type_id(external_code)
        else:
            deal_type_id = healthians_product_deal_type_id(external_code)
        return await healthians_client.get_product_details(token, deal_type_id, deal_type=deal_type)
    except AppError:
        raise
    except Exception as exc:
        logger.exception("Healthians getProductDetails failed during deal_id resolve (%s)", deal_type)
        is_blocked = "403" in str(exc) or "blocked" in str(exc).lower()
        raise AppError(
            status_code=502,
            error_code="HEALTHIANS_IP_BLOCKED" if is_blocked else "HEALTHIANS_API_ERROR",
            message=(
                "Healthians is blocking requests from this server. "
                "The server IP needs to be whitelisted by Healthians."
                if is_blocked
                else f"Failed to fetch Healthians product details: {exc}"
            ),
        ) from exc


def _group_test_keys(
    tests: list[HealthParameter],
    *,
    diagnostic_provider: str | None,
) -> list[tuple[HealthParameter, str | None]]:
    return [(test, provider_parameter_key(test, diagnostic_provider)) for test in tests]


async def resolve_healthians_deal_ids(
    db: AsyncSession,
    package: DiagnosticPackage,
    *,
    repository: DiagnosticsRepository | None = None,
) -> list[str]:
    """Build Healthians ``deal_id`` list for slots/booking payloads.

    Public SuperShyft packages keep package-code-only behavior.
    Custom packages may mix ``package_*``, ``profile_*``, and ``parameter_*``
    using getProductDetails constituent coverage.
    """
    if not is_custom_diagnostic_package(package):
        code = (package.external_package_code or "").strip()
        if not code:
            raise AppError(
                status_code=422,
                error_code="INVALID_PACKAGE",
                message="Diagnostic package is missing Healthians deal id",
            )
        return [healthians_package_deal_id(code)]

    repo = repository or _diagnostics_repo
    group_rows = await repo.get_package_test_groups(db, package_id=int(package.diagnostic_package_id))
    provider = package.diagnostic_provider
    deal_ids: list[str] = []
    covered: set[str] = set()
    package_code = (package.external_package_code or "").strip()

    if package_code:
        _append_unique(deal_ids, healthians_package_deal_id(package_code))
        product = await _fetch_product(deal_type="package", external_code=package_code)
        covered |= _constituent_ids(product)

    for group, tests in group_rows:
        rows = _group_test_keys(tests, diagnostic_provider=provider)
        group_keys = {key for _, key in rows if key}
        uncovered_keys = sorted(group_keys - covered)
        if package_code and not uncovered_keys:
            continue

        group_code = (getattr(group, "external_test_group_code", None) or "").strip()
        if group_code:
            if uncovered_keys or not package_code:
                _append_unique(deal_ids, _profile_deal_id(group_code))
                profile_product = await _fetch_product(deal_type="profile", external_code=group_code)
                covered |= _constituent_ids(profile_product)
            still_uncovered = sorted(group_keys - covered)
            for key in still_uncovered:
                _append_unique(deal_ids, _parameter_deal_id(key))
                covered.add(key)
            continue

        for key in uncovered_keys:
            _append_unique(deal_ids, _parameter_deal_id(key))
            covered.add(key)

    unresolved: list[str] = []
    for _group, tests in group_rows:
        for test, key in _group_test_keys(tests, diagnostic_provider=provider):
            if key and key in covered:
                continue
            if key is None:
                name = (test.test_name or "").strip() or f"test_id={test.test_id}"
                unresolved.append(name)

    if unresolved:
        preview = ", ".join(unresolved[:5])
        extra = f" (+{len(unresolved) - 5} more)" if len(unresolved) > 5 else ""
        raise AppError(
            status_code=422,
            error_code="HEALTHIANS_DEAL_IDS_UNRESOLVABLE",
            message=(
                "Custom package cannot build Healthians deal ids; "
                f"unmapped tests: {preview}{extra}"
            ),
        )

    if not deal_ids:
        raise AppError(
            status_code=422,
            error_code="HEALTHIANS_DEAL_IDS_UNRESOLVABLE",
            message="Custom package has no Healthians package, profile, or parameter codes to book",
        )

    return deal_ids
