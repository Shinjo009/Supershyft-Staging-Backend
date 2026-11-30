"""Resolve Orange Health package vs test-group catalog for create-order payloads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.diagnostics.healthians.deal_ids import is_custom_diagnostic_package
from modules.diagnostics.models import DiagnosticPackage
from modules.diagnostics.repository import DiagnosticsRepository

_diagnostics_repo = DiagnosticsRepository()


@dataclass(frozen=True)
class OrangeHealthOrderCatalog:
    mode: Literal["package", "tests"]
    package_id: str | None = None
    test_ids: tuple[str, ...] = ()

    def v2_packageids(self) -> list[int]:
        if self.mode != "package" or not self.package_id:
            return []
        return [int(self.package_id)]

    def v2_testids(self) -> list[int]:
        if self.mode != "tests":
            return []
        out: list[int] = []
        for raw in self.test_ids:
            text = (raw or "").strip()
            if text.isdigit():
                out.append(int(text))
        return out


def _append_unique_test_id(test_ids: list[str], value: str) -> None:
    text = (value or "").strip()
    if text and text not in test_ids:
        test_ids.append(text)


async def resolve_orange_health_order_catalog(
    db: AsyncSession,
    package: DiagnosticPackage,
    *,
    repository: DiagnosticsRepository | None = None,
) -> OrangeHealthOrderCatalog:
    """Build Orange Health order catalog for a diagnostic package.

    Public packages require ``external_package_code`` (package mode only).
    Custom packages with a code use package mode only (no test ids).
    Custom packages without a code use test mode from ``external_test_group_code``
    on each assigned test group — never mixed with packages or parameter keys.
    """
    package_code = (package.external_package_code or "").strip()
    if not is_custom_diagnostic_package(package):
        if not package_code:
            raise AppError(
                status_code=422,
                error_code="INVALID_PACKAGE",
                message="Diagnostic package is missing Orange Health package id",
            )
        return OrangeHealthOrderCatalog(mode="package", package_id=package_code)

    if package_code:
        return OrangeHealthOrderCatalog(mode="package", package_id=package_code)

    repo = repository or _diagnostics_repo
    group_rows = await repo.get_package_test_groups(db, package_id=int(package.diagnostic_package_id))
    if not group_rows:
        raise AppError(
            status_code=422,
            error_code="ORANGE_HEALTH_ORDER_CATALOG_UNRESOLVABLE",
            message="Custom package has no test groups assigned",
        )

    test_ids: list[str] = []
    missing_groups: list[str] = []
    for group, _tests in group_rows:
        group_code = (getattr(group, "external_test_group_code", None) or "").strip()
        if not group_code:
            name = (getattr(group, "group_name", None) or "").strip() or f"group_id={getattr(group, 'group_id', '?')}"
            missing_groups.append(name)
            continue
        _append_unique_test_id(test_ids, group_code)

    if missing_groups:
        preview = ", ".join(missing_groups[:5])
        extra = f" (+{len(missing_groups) - 5} more)" if len(missing_groups) > 5 else ""
        raise AppError(
            status_code=422,
            error_code="ORANGE_HEALTH_ORDER_CATALOG_UNRESOLVABLE",
            message=(
                "Custom package cannot build Orange Health test ids; "
                f"groups missing Orange test id: {preview}{extra}"
            ),
        )

    if not test_ids:
        raise AppError(
            status_code=422,
            error_code="ORANGE_HEALTH_ORDER_CATALOG_UNRESOLVABLE",
            message="Custom package has no Orange Health test group codes to book",
        )

    return OrangeHealthOrderCatalog(mode="tests", test_ids=tuple(test_ids))


def build_orange_health_serviceability_v2_body(
    *,
    latitude: float,
    longitude: float,
    request_date: str,
    catalog: OrangeHealthOrderCatalog,
    show_slots: bool = True,
    only_check_serviceability: bool = False,
) -> dict:
    """POST body for Orange Health serviceability v2 (tests or packages, never both)."""
    if catalog.mode == "package":
        patient_line: dict = {"packageids": catalog.v2_packageids()}
    else:
        patient_line = {"testids": catalog.v2_testids()}
    return {
        "details": {
            "latitude": round(float(latitude), 6),
            "longitude": round(float(longitude), 6),
            "request_date": request_date,
            "patient_details": [patient_line],
        },
        "configuration": {
            "show_slots": show_slots,
            "only_check_serviceability": only_check_serviceability,
        },
    }