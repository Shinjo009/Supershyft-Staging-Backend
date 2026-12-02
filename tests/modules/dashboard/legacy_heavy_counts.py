"""Frozen pre-SQL Python implementations for parity tests only."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from modules.assessments.models import AssessmentInstance
from modules.dashboard.command_service import (
    _audience_type,
    _pick_primary_instance,
    _stamp_in_period,
)
from modules.engagements.blood_bookings_repository import current_blood_booking_subquery
from modules.engagements.models import Engagement, EngagementParticipant
from modules.reports.models import IndividualHealthReport
from modules.reports.questionnaire_kpi_completion import (
    _assigned_at_for_user_engagement,
    _completion_in_period,
    _rollups_by_engagement,
    _stamp_in_period as _kpi_stamp_in_period,
    load_kpi_questionnaire_data,
    load_kpi_rollups_for_engagements,
    rollup_questionnaire_kpi_for_engagement,
    user_engagement_kpi_filled,
)


def _audience_split_counts(audience_by_user: dict[int, str]) -> dict[str, int]:
    b2b = sum(1 for a in audience_by_user.values() if a == "B2B")
    b2c = sum(1 for a in audience_by_user.values() if a == "B2C")
    return {"total": len(audience_by_user), "b2b": b2b, "b2c": b2c}


async def legacy_questionnaire_kpi_done_users_by_org(
    db: AsyncSession,
    *,
    completed_from: datetime | None,
    completed_to: datetime | None,
    all_time: bool,
) -> dict[int, int | None]:
    enroll_rows = (
        await db.execute(
            select(
                EngagementParticipant.user_id,
                Engagement.engagement_id,
                Engagement.organization_id,
            )
            .select_from(EngagementParticipant)
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
        )
    ).all()
    if not enroll_rows:
        return {}

    participants_by_eng: dict[int, set[int]] = {}
    org_by_user_engagement: dict[tuple[int, int], int | None] = {}
    for row in enroll_rows:
        uid = int(row.user_id)
        eid = int(row.engagement_id)
        participants_by_eng.setdefault(eid, set()).add(uid)
        org_by_user_engagement[(uid, eid)] = (
            int(row.organization_id) if row.organization_id is not None else None
        )

    engagement_ids = list(participants_by_eng.keys())
    data = await load_kpi_questionnaire_data(
        db,
        engagement_ids=engagement_ids,
        user_ids=None,
    )
    if data is None or not data.instance_rows:
        return {}

    candidates: list[tuple[int, datetime | None, int | None]] = []
    for eid, scoped_users in participants_by_eng.items():
        rollup = rollup_questionnaire_kpi_for_engagement(
            scoped_users=scoped_users,
            instance_rows=data.instances_by_eng.get(eid, []),
            data=data,
        )
        filled_ids = rollup.get("filled_user_ids") or set()
        completion_map = rollup.get("filled_completion_at_by_user") or {}
        for uid in filled_ids:
            completed_at = completion_map.get(uid)
            if not _completion_in_period(
                completed_at,
                completed_from=completed_from,
                completed_to=completed_to,
                all_time=all_time,
            ):
                continue
            org_id = org_by_user_engagement.get((uid, eid))
            candidates.append((uid, completed_at, org_id))

    best: dict[int, tuple[datetime | None, int | None]] = {}
    for uid, completed_at, org_id in candidates:
        prev = best.get(uid)
        if prev is None:
            best[uid] = (completed_at, org_id)
            continue
        prev_ca, _prev_org = prev
        if completed_at is not None and (prev_ca is None or completed_at > prev_ca):
            best[uid] = (completed_at, org_id)
        elif (
            completed_at is not None
            and prev_ca is not None
            and completed_at == prev_ca
            and org_id is not None
        ):
            best[uid] = (completed_at, org_id)

    return {uid: org_id for uid, (_ca, org_id) in best.items()}


async def legacy_questionnaire_done_counts(
    db: AsyncSession,
    *,
    completed_from: datetime | None,
    completed_to: datetime | None,
    all_time: bool,
) -> dict[str, int]:
    org_by_user = await legacy_questionnaire_kpi_done_users_by_org(
        db,
        completed_from=completed_from,
        completed_to=completed_to,
        all_time=all_time,
    )
    audience = {
        uid: _audience_type(has_engagement=True, organization_id=org_id)
        for uid, org_id in org_by_user.items()
    }
    return _audience_split_counts(audience)


async def legacy_questionnaire_kpi_pending_users_by_org(
    db: AsyncSession,
    *,
    assigned_from: datetime | None,
    assigned_to: datetime | None,
    all_time: bool,
) -> dict[int, int | None]:
    enroll_rows = (
        await db.execute(
            select(
                EngagementParticipant.user_id,
                Engagement.engagement_id,
                Engagement.organization_id,
            )
            .select_from(EngagementParticipant)
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
        )
    ).all()
    if not enroll_rows:
        return {}

    participants_by_eng: dict[int, set[int]] = {}
    org_by_user_engagement: dict[tuple[int, int], int | None] = {}
    for row in enroll_rows:
        uid = int(row.user_id)
        eid = int(row.engagement_id)
        participants_by_eng.setdefault(eid, set()).add(uid)
        org_by_user_engagement[(uid, eid)] = (
            int(row.organization_id) if row.organization_id is not None else None
        )

    engagement_ids = list(participants_by_eng.keys())
    data = await load_kpi_questionnaire_data(
        db,
        engagement_ids=engagement_ids,
        user_ids=None,
    )
    rollups = (
        _rollups_by_engagement(participants_by_eng=participants_by_eng, data=data)
        if data is not None
        else {}
    )

    candidates: list[tuple[int, datetime | None, int | None, int]] = []
    for row in enroll_rows:
        uid = int(row.user_id)
        eid = int(row.engagement_id)
        org_id = org_by_user_engagement.get((uid, eid))
        assigned_at = (
            _assigned_at_for_user_engagement(data, user_id=uid, engagement_id=eid)
            if data is not None
            else None
        )
        if not _kpi_stamp_in_period(
            assigned_at,
            stamp_from=assigned_from,
            stamp_to=assigned_to,
            all_time=all_time,
        ):
            continue
        rollup = rollups.get(eid) or {}
        filled_ids = rollup.get("filled_user_ids") or set()
        if uid in filled_ids:
            continue
        candidates.append((uid, assigned_at, org_id, eid))

    best: dict[int, tuple[datetime | None, int | None, int]] = {}
    for uid, assigned_at, org_id, eid in candidates:
        prev = best.get(uid)
        if prev is None:
            best[uid] = (assigned_at, org_id, eid)
            continue
        prev_aa, prev_org, prev_eid = prev
        better = False
        if assigned_at is not None and prev_aa is None:
            better = True
        elif assigned_at is None and prev_aa is not None:
            better = False
        elif assigned_at is not None and prev_aa is not None and assigned_at != prev_aa:
            better = assigned_at > prev_aa
        elif org_id is not None and prev_org is None:
            better = True
        elif org_id is None and prev_org is not None:
            better = False
        else:
            better = eid > prev_eid
        if better:
            best[uid] = (assigned_at, org_id, eid)

    return {uid: org_id for uid, (_aa, org_id, _eid) in best.items()}


async def legacy_questionnaire_pending_counts(
    db: AsyncSession,
    *,
    assigned_from: datetime | None,
    assigned_to: datetime | None,
    all_time: bool,
) -> dict[str, int]:
    org_by_user = await legacy_questionnaire_kpi_pending_users_by_org(
        db,
        assigned_from=assigned_from,
        assigned_to=assigned_to,
        all_time=all_time,
    )
    audience = {
        uid: _audience_type(has_engagement=True, organization_id=org_id)
        for uid, org_id in org_by_user.items()
    }
    return _audience_split_counts(audience)


async def legacy_bio_ai_pending_counts(
    db: AsyncSession,
    *,
    stamp_from: datetime | None,
    stamp_to: datetime | None,
    all_time: bool,
) -> dict[str, int]:
    curr_pbb = current_blood_booking_subquery()
    blood_q = (
        select(
            EngagementParticipant.user_id,
            EngagementParticipant.engagement_participant_id,
            Engagement.engagement_id,
            Engagement.organization_id,
            Engagement.assessment_package_id,
        )
        .select_from(curr_pbb)
        .join(
            EngagementParticipant,
            EngagementParticipant.engagement_participant_id
            == curr_pbb.c.engagement_participant_id,
        )
        .join(
            Engagement,
            Engagement.engagement_id == EngagementParticipant.engagement_id,
        )
        .where(
            curr_pbb.c.diagnostic_report_url.is_not(None),
            func.btrim(curr_pbb.c.diagnostic_report_url) != "",
        )
    )
    blood_rows = (await db.execute(blood_q)).all()
    if not blood_rows:
        return {"total": 0, "b2b": 0, "b2c": 0}

    user_ids = list({int(r.user_id) for r in blood_rows})
    engagement_ids = list({int(r.engagement_id) for r in blood_rows})

    kpi_rollups = await load_kpi_rollups_for_engagements(db, engagement_ids=engagement_ids)

    all_inst = (
        await db.execute(
            select(AssessmentInstance).where(
                AssessmentInstance.user_id.in_(user_ids),
                AssessmentInstance.engagement_id.in_(engagement_ids),
            )
        )
    ).scalars().all()
    grouped: dict[tuple[int, int], list[AssessmentInstance]] = {}
    for inst in all_inst:
        grouped.setdefault((int(inst.user_id), int(inst.engagement_id)), []).append(inst)

    ihr_rows = (
        await db.execute(
            select(IndividualHealthReport).where(
                IndividualHealthReport.user_id.in_(user_ids),
                or_(
                    IndividualHealthReport.engagement_id.in_(engagement_ids),
                    IndividualHealthReport.engagement_id.is_(None),
                ),
            )
        )
    ).scalars().all()
    ihr_by_user_eng: dict[tuple[int, int], IndividualHealthReport] = {}
    ihr_by_user: dict[int, IndividualHealthReport] = {}
    for ihr in ihr_rows:
        uid = int(ihr.user_id)
        eng = int(ihr.engagement_id) if ihr.engagement_id is not None else None
        if eng is not None:
            prev = ihr_by_user_eng.get((uid, eng))
            if prev is None or int(ihr.report_id) > int(prev.report_id):
                ihr_by_user_eng[(uid, eng)] = ihr
        prev_u = ihr_by_user.get(uid)
        if prev_u is None or int(ihr.report_id) > int(prev_u.report_id):
            ihr_by_user[uid] = ihr

    best: dict[int, tuple[datetime | None, int | None, int]] = {}
    for row in blood_rows:
        uid = int(row.user_id)
        eng_id = int(row.engagement_id)
        ep_id = int(row.engagement_participant_id)
        primary = _pick_primary_instance(
            grouped.get((uid, eng_id), []),
            row.assessment_package_id,
        )
        if primary is None:
            continue
        if not user_engagement_kpi_filled(
            rollups_by_engagement=kpi_rollups,
            user_id=uid,
            engagement_id=eng_id,
        ):
            continue

        ihr = ihr_by_user_eng.get((uid, eng_id)) or ihr_by_user.get(uid)
        report_url = str(ihr.report_url or "").strip() if ihr is not None else ""
        if report_url:
            continue

        stamp = None
        if ihr is not None and ihr.created_at is not None:
            stamp = ihr.created_at
        elif primary.completed_at is not None:
            stamp = primary.completed_at
        if not _stamp_in_period(
            stamp,
            stamp_from=stamp_from,
            stamp_to=stamp_to,
            all_time=all_time,
        ):
            continue

        prev = best.get(uid)
        if prev is None or (
            stamp is not None
            and (prev[0] is None or stamp > prev[0] or (stamp == prev[0] and ep_id > prev[2]))
        ):
            best[uid] = (stamp, row.organization_id, ep_id)

    audience = {
        uid: _audience_type(has_engagement=True, organization_id=org_id)
        for uid, (_st, org_id, _ep) in best.items()
    }
    return _audience_split_counts(audience)
