"""B2C engagement custom diagnostic package eligibility."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from modules.diagnostics.healthians.deal_ids import is_custom_diagnostic_package
from modules.diagnostics.repository import DiagnosticsRepository
from modules.engagements.models import Engagement
from modules.engagements.repository import EngagementsRepository
from modules.users.repository import UsersRepository

_diagnostics_repo = DiagnosticsRepository()


async def get_custom_package_owner_scope(
    db: AsyncSession,
    engagement: Engagement,
    *,
    engagements_repository: EngagementsRepository,
    users_repository: UsersRepository,
    participant_count: int | None = None,
) -> list[int] | None:
    if engagement.organization_id is not None:
        return None
    count = participant_count
    if count is None:
        count = await engagements_repository.count_distinct_participants_for_engagement(
            db, engagement_id=int(engagement.engagement_id)
        )
    if count != 1:
        return None
    user_ids = await engagements_repository.list_participant_user_ids_by_engagement_id(
        db, engagement_id=int(engagement.engagement_id)
    )
    if len(user_ids) != 1:
        return None
    participant = await users_repository.get_user_by_id(db, int(user_ids[0]))
    if participant is None:
        return None
    scope = [int(participant.user_id)]
    if participant.parent_id is not None:
        scope.append(int(participant.parent_id))
    return scope


async def is_custom_diagnostic_package_id(db: AsyncSession, package_id: int | None) -> bool:
    if package_id is None or int(package_id) <= 0:
        return False
    pkg = await _diagnostics_repo.get_package_by_id_basic(db, package_id=int(package_id))
    if pkg is None:
        return False
    return is_custom_diagnostic_package(pkg)


async def engagement_has_any_custom_package(db: AsyncSession, engagement: Engagement) -> bool:
    for pid in (
        engagement.diagnostic_package_id,
        engagement.diagnostic_package_id_male,
        engagement.diagnostic_package_id_female,
    ):
        if await is_custom_diagnostic_package_id(db, pid):
            return True
    return False