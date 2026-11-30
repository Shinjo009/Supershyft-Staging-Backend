"""Custom diagnostic package access rules (view + book)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.exceptions import AppError
from modules.diagnostics.models import DiagnosticPackage
from modules.users.models import User

if TYPE_CHECKING:
    from modules.employee.service import EmployeeContext


def _package_owner_id(package: DiagnosticPackage) -> int | None:
    owner = getattr(package, "created_by_user_id", None)
    if owner is None:
        return None
    return int(owner)


async def user_may_view_custom_package(
    db: AsyncSession,
    package: DiagnosticPackage,
    *,
    employee: EmployeeContext | None,
    viewer_user_id: int | None,
    viewer_parent_id: int | None,
) -> bool:
    owner = _package_owner_id(package)
    if owner is None:
        return True
    if employee is not None:
        return True
    if viewer_user_id is None:
        return False
    if viewer_user_id == owner:
        return True
    if viewer_parent_id is not None and int(viewer_parent_id) == owner:
        return True
    owner_result = await db.execute(select(User).where(User.user_id == owner))
    owner_user = owner_result.scalar_one_or_none()
    if owner_user is not None and owner_user.parent_id is not None:
        if int(owner_user.parent_id) == viewer_user_id:
            return True
    return False


async def assert_custom_package_viewable(
    db: AsyncSession,
    package: DiagnosticPackage,
    *,
    employee: EmployeeContext | None,
    viewer_user_id: int | None,
    viewer_parent_id: int | None,
) -> None:
    if await user_may_view_custom_package(
        db,
        package,
        employee=employee,
        viewer_user_id=viewer_user_id,
        viewer_parent_id=viewer_parent_id,
    ):
        return
    raise AppError(
        status_code=404,
        error_code="DIAGNOSTIC_PACKAGE_NOT_FOUND",
        message="Package does not exist",
    )


async def assert_custom_package_bookable(
    db: AsyncSession,
    package: DiagnosticPackage,
    *,
    caller_user_id: int,
    member_user_id: int,
) -> None:
    owner = _package_owner_id(package)
    if owner is None:
        return
    if caller_user_id == owner or member_user_id == owner:
        return
    member_result = await db.execute(select(User).where(User.user_id == member_user_id))
    member = member_result.scalar_one_or_none()
    if member is not None and member.parent_id is not None and int(member.parent_id) == owner:
        return
    raise AppError(
        status_code=403,
        error_code="FORBIDDEN",
        message="This package is not available to you",
    )