"""Read/write blood lab data on participant_blood_bookings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from modules.engagements.blood_booking_enums import BloodBookingStatus
from modules.engagements.blood_bookings_repository import BloodBookingsRepository
from modules.engagements.models import EngagementParticipant, ParticipantBloodBooking
from core.exceptions import AppError
from modules.reports.blood_parameters_schemas import has_usable_provider_blood_parameters
from modules.reports.blood_report_archival import (
    is_persistable_blood_report_url,
    trusted_blood_s3_key,
)


@dataclass(frozen=True)
class ArchivedDiagnosticReportSource:
    """Legacy archived Blood URL plus optional private S3 object key."""

    legacy_url: str
    s3_key: str | None = None


async def get_participant_for_user_engagement(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> EngagementParticipant | None:
    result = await db.execute(
        select(EngagementParticipant)
        .where(EngagementParticipant.user_id == user_id)
        .where(EngagementParticipant.engagement_id == engagement_id)
        .order_by(EngagementParticipant.engagement_participant_id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_current_report_root(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> ParticipantBloodBooking | None:
    participant = await get_participant_for_user_engagement(
        db, user_id=user_id, engagement_id=engagement_id
    )
    if participant is None:
        return None
    repo = BloodBookingsRepository()
    current = await repo.get_current_collection(
        db, engagement_participant_id=participant.engagement_participant_id
    )
    if current is None:
        return None
    return await repo.get_report_root(db, collection_row=current)


async def has_archived_diagnostic_blood_report(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> bool:
    """True when the participant's current blood booking has an archived partner PDF."""
    root = await get_current_report_root(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    )
    if root is None:
        return False
    url = (root.diagnostic_report_url or "").strip()
    return is_persistable_blood_report_url(url)


async def require_archived_diagnostic_blood_report(
    db: AsyncSession,
    *,
    user_id: int,
    engagement_id: int,
) -> None:
    """Raise when diagnostic partner blood report PDF is not archived yet."""
    if not await has_archived_diagnostic_blood_report(
        db,
        user_id=user_id,
        engagement_id=engagement_id,
    ):
        raise AppError(
            status_code=422,
            error_code="INVALID_STATE",
            message="Diagnostic blood report is not available yet",
        )


def merged_blood_parameters_blob(root: ParticipantBloodBooking | None) -> Any | None:
    """Return stored blood_parameters for the current report group (root row)."""
    if root is None:
        return None
    if has_usable_provider_blood_parameters(root.blood_parameters):
        return root.blood_parameters
    return None


async def list_archived_diagnostic_report_sources(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
) -> list[ArchivedDiagnosticReportSource]:
    """Return archived Blood report sources (legacy URL + optional S3 key)."""
    repo = BloodBookingsRepository()
    groups = await repo.list_active_report_groups(
        db, engagement_participant_id=engagement_participant_id
    )
    sources: list[ArchivedDiagnosticReportSource] = []
    seen_legacy: set[str] = set()
    for group in groups:
        root = await repo.get_report_root(db, collection_row=group)
        legacy = (root.diagnostic_report_url or "").strip()
        if not legacy or not is_persistable_blood_report_url(legacy):
            continue
        if legacy in seen_legacy:
            continue
        seen_legacy.add(legacy)
        # A key that is not the S3 copy of ``legacy`` would deliver another PDF;
        # drop it so delivery falls back to the stored URL.
        key = trusted_blood_s3_key(legacy, getattr(root, "diagnostic_report_s3_key", None))
        sources.append(ArchivedDiagnosticReportSource(legacy_url=legacy, s3_key=key))
    return sources


async def list_archived_diagnostic_urls(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
) -> list[str]:
    """Return legacy archived Blood report URLs (stable links, not send-time presigns)."""
    sources = await list_archived_diagnostic_report_sources(
        db,
        engagement_participant_id=engagement_participant_id,
    )
    return [source.legacy_url for source in sources]


async def list_archived_diagnostic_download_urls(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
) -> list[str]:
    """Return send-time downloadable Blood report URLs for notification delivery.

    Each report group is resolved independently: prefer a temporary S3 presigned
    URL when ``diagnostic_report_s3_key`` is set, otherwise the legacy archived URL.
    Dedupes by legacy URL so the same report is not listed twice under rotating
    presigns. Never persists the returned URLs.
    """
    from modules.reports.report_download_url import resolve_report_download_url

    sources = await list_archived_diagnostic_report_sources(
        db,
        engagement_participant_id=engagement_participant_id,
    )
    urls: list[str] = []
    for source in sources:
        downloadable = resolve_report_download_url(
            s3_key=source.s3_key,
            legacy_url=source.legacy_url,
        )
        if downloadable:
            urls.append(downloadable)
    return urls


async def clear_blood_report_data_for_participant(
    db: AsyncSession,
    *,
    engagement_participant_id: int,
) -> None:
    result = await db.execute(
        select(ParticipantBloodBooking).where(
            ParticipantBloodBooking.engagement_participant_id == engagement_participant_id
        )
    )
    from modules.reports.report_timestamps import (
        set_diagnostic_report_s3_key,
        set_diagnostic_report_url,
    )

    for row in result.scalars().all():
        row.blood_parameters = None
        row.blood_report_raw = None
        set_diagnostic_report_url(row, None)
        # Clear the DB pointer only; never delete the S3 object.
        set_diagnostic_report_s3_key(row, None)
        row.blood_parameters_full_report = None
        row.blood_parameters_verified_at = None
        db.add(row)
    await db.flush()
