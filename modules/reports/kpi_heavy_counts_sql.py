"""SQL-backed KPI heavy counts for command dashboard (done / pending / shared filled CTE).

Period bounds are applied inside the database. Semantics match the legacy Python
rollups in questionnaire_kpi_completion (MetSights Pro/Basic required categories,
effective-complete rule, latest stamp wins per user).

Note: assessment_category_progress.status and participant_blood_bookings.status
are smallints (complete=1, active=1).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_FILLED_CTE = """
metsights_instances AS (
  SELECT
    ai.assessment_instance_id,
    ai.user_id,
    ai.package_id,
    ai.engagement_id,
    ai.assigned_at,
    ai.completed_at
  FROM assessment_instances ai
  JOIN assessment_packages ap ON ap.package_id = ai.package_id
  WHERE ap.assessment_type_code IN ('1', '2')
    AND ai.engagement_id IS NOT NULL
),
pkg_any_metsights AS (
  SELECT DISTINCT apc.package_id
  FROM assessment_package_categories apc
  JOIN questionnaire_categories qc ON qc.category_id = apc.category_id
  WHERE qc.category_of = 'metsights'
),
pkg_required AS (
  SELECT apc.package_id, qc.category_id, qc.category_key
  FROM assessment_package_categories apc
  JOIN questionnaire_categories qc ON qc.category_id = apc.category_id
  WHERE qc.category_of = 'metsights'
    AND qc.category_key IN (
      'physical-measurement',
      'diet-lifestyle-parameters',
      'fitness-parameters'
    )
),
instance_required AS (
  SELECT
    i.assessment_instance_id,
    i.user_id,
    i.engagement_id,
    pr.category_id,
    pr.category_key
  FROM metsights_instances i
  JOIN pkg_required pr ON pr.package_id = i.package_id
),
cat_has_resp AS (
  SELECT DISTINCT ir.assessment_instance_id, ir.category_id
  FROM instance_required ir
  JOIN questionnaire_responses qr
    ON qr.assessment_instance_id = ir.assessment_instance_id
   AND qr.category_ids @> ARRAY[ir.category_id]
),
unanswered AS (
  SELECT DISTINCT ir.assessment_instance_id, ir.category_id
  FROM instance_required ir
  JOIN questionnaire_category_questions qcq
    ON qcq.category_id = ir.category_id
  JOIN questionnaire_definitions qd
    ON qd.question_id = qcq.question_id
   AND qd.is_required IS TRUE
  LEFT JOIN questionnaire_responses qr
    ON qr.assessment_instance_id = ir.assessment_instance_id
   AND qr.question_id = qd.question_id
   AND qr.category_ids @> ARRAY[ir.category_id]
  WHERE qr.response_id IS NULL
),
cat_effective AS (
  SELECT
    ir.assessment_instance_id,
    ir.user_id,
    ir.engagement_id,
    ir.category_id,
    CASE
      WHEN acp.status = 1 THEN TRUE
      WHEN chr.category_id IS NOT NULL AND ua.category_id IS NULL THEN TRUE
      ELSE FALSE
    END AS is_complete,
    acp.completed_at
  FROM instance_required ir
  LEFT JOIN assessment_category_progress acp
    ON acp.assessment_instance_id = ir.assessment_instance_id
   AND acp.category_id = ir.category_id
  LEFT JOIN cat_has_resp chr
    ON chr.assessment_instance_id = ir.assessment_instance_id
   AND chr.category_id = ir.category_id
  LEFT JOIN unanswered ua
    ON ua.assessment_instance_id = ir.assessment_instance_id
   AND ua.category_id = ir.category_id
),
user_eng_fill_check AS (
  SELECT
    user_id,
    engagement_id,
    BOOL_AND(is_complete) AS all_complete,
    MAX(completed_at) FILTER (WHERE is_complete) AS completion_at
  FROM cat_effective
  GROUP BY user_id, engagement_id
),
user_eng_with_assigned AS (
  SELECT DISTINCT i.user_id, i.engagement_id
  FROM metsights_instances i
  JOIN pkg_any_metsights pam ON pam.package_id = i.package_id
),
filled_pairs AS (
  SELECT
    a.user_id,
    a.engagement_id,
    f.completion_at
  FROM user_eng_with_assigned a
  LEFT JOIN user_eng_fill_check f
    ON f.user_id = a.user_id
   AND f.engagement_id = a.engagement_id
  WHERE COALESCE(f.all_complete, TRUE) = TRUE
)
"""


def _period_params(
    *,
    stamp_from: datetime | None,
    stamp_to: datetime | None,
    all_time: bool,
) -> dict[str, Any]:
    return {
        "all_time": bool(all_time),
        "stamp_from": stamp_from,
        "stamp_to": stamp_to,
    }


_PERIOD_WHERE = """
(
  CAST(:all_time AS boolean)
  OR (
    {stamp_expr} IS NOT NULL
    AND (CAST(:stamp_from AS timestamptz) IS NULL OR {stamp_expr} >= CAST(:stamp_from AS timestamptz))
    AND (CAST(:stamp_to AS timestamptz) IS NULL OR {stamp_expr} <= CAST(:stamp_to AS timestamptz))
  )
)
"""


async def sql_questionnaire_done_counts(
    db: AsyncSession,
    *,
    completed_from: datetime | None,
    completed_to: datetime | None,
    all_time: bool,
) -> dict[str, int]:
    period = _PERIOD_WHERE.format(stamp_expr="fp.completion_at")
    sql = text(
        f"""
        WITH {_FILLED_CTE},
        filled_with_org AS (
          SELECT
            fp.user_id,
            e.organization_id,
            fp.completion_at
          FROM filled_pairs fp
          JOIN engagement_participants ep
            ON ep.user_id = fp.user_id
           AND ep.engagement_id = fp.engagement_id
          JOIN engagements e ON e.engagement_id = ep.engagement_id
          WHERE {period}
        ),
        best AS (
          SELECT DISTINCT ON (user_id)
            user_id,
            organization_id
          FROM filled_with_org
          ORDER BY
            user_id,
            completion_at DESC NULLS LAST,
            (organization_id IS NOT NULL) DESC
        )
        SELECT
          COUNT(*)::int AS total,
          COUNT(*) FILTER (WHERE organization_id IS NOT NULL)::int AS b2b,
          COUNT(*) FILTER (WHERE organization_id IS NULL)::int AS b2c
        FROM best
        """
    )
    row = (
        await db.execute(
            sql,
            _period_params(
                stamp_from=completed_from,
                stamp_to=completed_to,
                all_time=all_time,
            ),
        )
    ).one()
    return {"total": int(row.total), "b2b": int(row.b2b), "b2c": int(row.b2c)}


async def sql_questionnaire_done_users_by_org(
    db: AsyncSession,
    *,
    completed_from: datetime | None,
    completed_to: datetime | None,
    all_time: bool,
) -> dict[int, int | None]:
    period = _PERIOD_WHERE.format(stamp_expr="fp.completion_at")
    sql = text(
        f"""
        WITH {_FILLED_CTE},
        filled_with_org AS (
          SELECT
            fp.user_id,
            e.organization_id,
            fp.completion_at
          FROM filled_pairs fp
          JOIN engagement_participants ep
            ON ep.user_id = fp.user_id
           AND ep.engagement_id = fp.engagement_id
          JOIN engagements e ON e.engagement_id = ep.engagement_id
          WHERE {period}
        ),
        best AS (
          SELECT DISTINCT ON (user_id)
            user_id,
            organization_id
          FROM filled_with_org
          ORDER BY
            user_id,
            completion_at DESC NULLS LAST,
            (organization_id IS NOT NULL) DESC
        )
        SELECT user_id, organization_id FROM best
        """
    )
    rows = (
        await db.execute(
            sql,
            _period_params(
                stamp_from=completed_from,
                stamp_to=completed_to,
                all_time=all_time,
            ),
        )
    ).all()
    return {
        int(r.user_id): (int(r.organization_id) if r.organization_id is not None else None)
        for r in rows
    }


async def sql_questionnaire_pending_counts(
    db: AsyncSession,
    *,
    assigned_from: datetime | None,
    assigned_to: datetime | None,
    all_time: bool,
) -> dict[str, int]:
    period = _PERIOD_WHERE.format(stamp_expr="a.assigned_at")
    sql = text(
        f"""
        WITH {_FILLED_CTE},
        assigned AS (
          SELECT DISTINCT ON (i.user_id, i.engagement_id)
            i.user_id,
            i.engagement_id,
            i.assigned_at
          FROM metsights_instances i
          ORDER BY i.user_id, i.engagement_id, i.assessment_instance_id ASC
        ),
        pending_candidates AS (
          SELECT
            ep.user_id,
            ep.engagement_id,
            e.organization_id,
            a.assigned_at
          FROM engagement_participants ep
          JOIN engagements e ON e.engagement_id = ep.engagement_id
          LEFT JOIN assigned a
            ON a.user_id = ep.user_id
           AND a.engagement_id = ep.engagement_id
          LEFT JOIN filled_pairs fp
            ON fp.user_id = ep.user_id
           AND fp.engagement_id = ep.engagement_id
          WHERE fp.user_id IS NULL
            AND {period}
        ),
        best AS (
          SELECT DISTINCT ON (user_id)
            user_id,
            organization_id
          FROM pending_candidates
          ORDER BY
            user_id,
            assigned_at DESC NULLS LAST,
            (organization_id IS NOT NULL) DESC,
            engagement_id DESC
        )
        SELECT
          COUNT(*)::int AS total,
          COUNT(*) FILTER (WHERE organization_id IS NOT NULL)::int AS b2b,
          COUNT(*) FILTER (WHERE organization_id IS NULL)::int AS b2c
        FROM best
        """
    )
    row = (
        await db.execute(
            sql,
            _period_params(
                stamp_from=assigned_from,
                stamp_to=assigned_to,
                all_time=all_time,
            ),
        )
    ).one()
    return {"total": int(row.total), "b2b": int(row.b2b), "b2c": int(row.b2c)}


async def sql_questionnaire_pending_users_by_org(
    db: AsyncSession,
    *,
    assigned_from: datetime | None,
    assigned_to: datetime | None,
    all_time: bool,
) -> dict[int, int | None]:
    period = _PERIOD_WHERE.format(stamp_expr="a.assigned_at")
    sql = text(
        f"""
        WITH {_FILLED_CTE},
        assigned AS (
          SELECT DISTINCT ON (i.user_id, i.engagement_id)
            i.user_id,
            i.engagement_id,
            i.assigned_at
          FROM metsights_instances i
          ORDER BY i.user_id, i.engagement_id, i.assessment_instance_id ASC
        ),
        pending_candidates AS (
          SELECT
            ep.user_id,
            ep.engagement_id,
            e.organization_id,
            a.assigned_at
          FROM engagement_participants ep
          JOIN engagements e ON e.engagement_id = ep.engagement_id
          LEFT JOIN assigned a
            ON a.user_id = ep.user_id
           AND a.engagement_id = ep.engagement_id
          LEFT JOIN filled_pairs fp
            ON fp.user_id = ep.user_id
           AND fp.engagement_id = ep.engagement_id
          WHERE fp.user_id IS NULL
            AND {period}
        ),
        best AS (
          SELECT DISTINCT ON (user_id)
            user_id,
            organization_id
          FROM pending_candidates
          ORDER BY
            user_id,
            assigned_at DESC NULLS LAST,
            (organization_id IS NOT NULL) DESC,
            engagement_id DESC
        )
        SELECT user_id, organization_id FROM best
        """
    )
    rows = (
        await db.execute(
            sql,
            _period_params(
                stamp_from=assigned_from,
                stamp_to=assigned_to,
                all_time=all_time,
            ),
        )
    ).all()
    return {
        int(r.user_id): (int(r.organization_id) if r.organization_id is not None else None)
        for r in rows
    }


_BIOAI_BODY = """
curr_pbb AS (
  SELECT DISTINCT ON (pbb.engagement_participant_id)
    pbb.engagement_participant_id,
    pbb.diagnostic_report_url,
    pbb.id
  FROM participant_blood_bookings pbb
  WHERE pbb.status = 1
    AND pbb.relation <> 'resample'
  ORDER BY
    pbb.engagement_participant_id,
    pbb.collected_at DESC NULLS LAST,
    pbb.id DESC
),
blood AS (
  SELECT
    ep.user_id,
    ep.engagement_participant_id,
    ep.engagement_id,
    e.organization_id,
    e.assessment_package_id
  FROM curr_pbb
  JOIN engagement_participants ep
    ON ep.engagement_participant_id = curr_pbb.engagement_participant_id
  JOIN engagements e ON e.engagement_id = ep.engagement_id
  WHERE curr_pbb.diagnostic_report_url IS NOT NULL
    AND btrim(curr_pbb.diagnostic_report_url) <> ''
),
primary_inst AS (
  SELECT DISTINCT ON (b.user_id, b.engagement_id)
    b.user_id,
    b.engagement_id,
    ai.assessment_instance_id,
    ai.completed_at
  FROM blood b
  JOIN assessment_instances ai
    ON ai.user_id = b.user_id
   AND ai.engagement_id = b.engagement_id
  ORDER BY
    b.user_id,
    b.engagement_id,
    CASE
      WHEN b.assessment_package_id IS NOT NULL
       AND ai.package_id = b.assessment_package_id THEN 0
      ELSE 1
    END,
    ai.assessment_instance_id ASC
),
ihr_eng AS (
  SELECT DISTINCT ON (ihr.user_id, ihr.engagement_id)
    ihr.user_id,
    ihr.engagement_id,
    ihr.report_id,
    ihr.report_url,
    ihr.created_at
  FROM individual_health_report ihr
  WHERE ihr.engagement_id IS NOT NULL
  ORDER BY ihr.user_id, ihr.engagement_id, ihr.report_id DESC
),
ihr_user AS (
  SELECT DISTINCT ON (ihr.user_id)
    ihr.user_id,
    ihr.report_id,
    ihr.report_url,
    ihr.created_at
  FROM individual_health_report ihr
  ORDER BY ihr.user_id, ihr.report_id DESC
),
candidates AS (
  SELECT
    b.user_id,
    b.organization_id,
    b.engagement_participant_id,
    CASE
      WHEN ie.report_id IS NOT NULL THEN COALESCE(ie.created_at, pi.completed_at)
      WHEN iu.report_id IS NOT NULL THEN COALESCE(iu.created_at, pi.completed_at)
      ELSE pi.completed_at
    END AS stamp,
    CASE
      WHEN ie.report_id IS NOT NULL
        THEN NULLIF(btrim(COALESCE(ie.report_url, '')), '') IS NULL
      WHEN iu.report_id IS NOT NULL
        THEN NULLIF(btrim(COALESCE(iu.report_url, '')), '') IS NULL
      ELSE TRUE
    END AS report_empty
  FROM blood b
  JOIN filled_pairs fp
    ON fp.user_id = b.user_id
   AND fp.engagement_id = b.engagement_id
  JOIN primary_inst pi
    ON pi.user_id = b.user_id
   AND pi.engagement_id = b.engagement_id
  LEFT JOIN ihr_eng ie
    ON ie.user_id = b.user_id
   AND ie.engagement_id = b.engagement_id
  LEFT JOIN ihr_user iu ON iu.user_id = b.user_id
),
filtered AS (
  SELECT user_id, organization_id, engagement_participant_id, stamp
  FROM candidates
  WHERE report_empty
    AND (
      CAST(:all_time AS boolean)
      OR (
        stamp IS NOT NULL
        AND (CAST(:stamp_from AS timestamptz) IS NULL OR stamp >= CAST(:stamp_from AS timestamptz))
        AND (CAST(:stamp_to AS timestamptz) IS NULL OR stamp <= CAST(:stamp_to AS timestamptz))
      )
    )
),
best AS (
  SELECT DISTINCT ON (user_id)
    user_id,
    organization_id
  FROM filtered
  ORDER BY
    user_id,
    stamp DESC NULLS LAST,
    engagement_participant_id DESC
)
"""


async def sql_bio_ai_pending_counts(
    db: AsyncSession,
    *,
    stamp_from: datetime | None,
    stamp_to: datetime | None,
    all_time: bool,
) -> dict[str, int]:
    sql = text(
        f"""
        WITH {_FILLED_CTE},
        {_BIOAI_BODY}
        SELECT
          COUNT(*)::int AS total,
          COUNT(*) FILTER (WHERE organization_id IS NOT NULL)::int AS b2b,
          COUNT(*) FILTER (WHERE organization_id IS NULL)::int AS b2c
        FROM best
        """
    )
    row = (
        await db.execute(
            sql,
            _period_params(
                stamp_from=stamp_from,
                stamp_to=stamp_to,
                all_time=all_time,
            ),
        )
    ).one()
    return {"total": int(row.total), "b2b": int(row.b2b), "b2c": int(row.b2c)}


async def sql_bio_ai_pending_audience_by_user(
    db: AsyncSession,
    *,
    stamp_from: datetime | None,
    stamp_to: datetime | None,
    all_time: bool,
) -> dict[int, str]:
    sql = text(
        f"""
        WITH {_FILLED_CTE},
        {_BIOAI_BODY}
        SELECT user_id, organization_id FROM best
        """
    )
    rows = (
        await db.execute(
            sql,
            _period_params(
                stamp_from=stamp_from,
                stamp_to=stamp_to,
                all_time=all_time,
            ),
        )
    ).all()
    out: dict[int, str] = {}
    for r in rows:
        org_id = int(r.organization_id) if r.organization_id is not None else None
        out[int(r.user_id)] = "B2B" if org_id is not None else "B2C"
    return out
