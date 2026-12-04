"""SQL for the 3 heavy Command Dashboard counts: questionnaire done, questionnaire pending, Bio-AI pending.

Semantics are identical to the legacy Python rollups (questionnaire_kpi_completion +
command_service._bio_ai_pending_audience_by_user; frozen copy in
tests/modules/dashboard/legacy_heavy_counts.py):

* A (user, engagement) pair is KPI "filled" when the user has a MetSights Pro/Basic instance whose
  package has at least one MetSights category, and every *required* category
  (physical-measurement, diet-lifestyle-parameters, fitness-parameters) assigned through those
  instances is effectively complete: progress status = complete, OR the instance has responses
  tagged with that category and no required question of the category is left unanswered.
* done:    filled pairs; stamp = latest completed_at of the effectively complete required categories.
* pending: enrolled pairs that are not filled; stamp = assigned_at of the pair's first MetSights instance.
* bioai:   current blood booking has a report, pair is filled, the primary instance exists and the
           Bio-AI report URL is empty; stamp = IHR.created_at, else primary instance completed_at.
* One row per user (latest stamp wins, same tie-breaks as before); org -> B2B, no org -> B2C.

Why this is fast:
1. The period is applied FIRST, to cheap per-pair stamps, so the expensive completeness check only
   runs for candidate pairs. This is exact because the legacy code filters each (user, engagement)
   by period before picking the latest one per user. For "done", a pair whose latest completion is
   inside the period must have at least one required category completed inside the period, so
   those pairs are the candidates.
2. The completeness check runs ONCE per request for the union of candidates of all requested
   metrics (the Overview summary asks for all three in one statement).
3. Answered required questions are counted in one aggregate pass over questionnaire_responses
   instead of one probe per (instance, category, question).
4. Period predicates are only emitted when needed (no ``:all_time OR ...``), so indexes can be used.

assessment_category_progress.status and participant_blood_bookings.status are smallints
(complete = 1, active = 1).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

METRIC_DONE = "done"
METRIC_PENDING = "pending"
METRIC_BIOAI = "bioai"
ALL_METRICS = (METRIC_DONE, METRIC_PENDING, METRIC_BIOAI)

_REQUIRED_KEYS_SQL = "('physical-measurement', 'diet-lifestyle-parameters', 'fitness-parameters')"


def _period_sql(expr: str, *, start: datetime | None, end: datetime | None, all_time: bool) -> str:
    """Period predicate for ``expr`` (same rule as legacy _stamp_in_period / _completion_in_period)."""
    if all_time:
        return "TRUE"
    parts = [f"{expr} IS NOT NULL"]
    if start is not None:
        parts.append(f"{expr} >= CAST(:p_from AS timestamptz)")
    if end is not None:
        parts.append(f"{expr} <= CAST(:p_to AS timestamptz)")
    return " AND ".join(parts)


def _params(start: datetime | None, end: datetime | None, all_time: bool) -> dict[str, Any]:
    if all_time:
        return {}
    out: dict[str, Any] = {}
    if start is not None:
        out["p_from"] = start
    if end is not None:
        out["p_to"] = end
    return out


_BASE_CTES = f"""
ms_inst AS MATERIALIZED (
  SELECT ai.assessment_instance_id, ai.user_id, ai.engagement_id, ai.package_id, ai.assigned_at
  FROM assessment_instances ai
  JOIN assessment_packages ap ON ap.package_id = ai.package_id
  WHERE ap.assessment_type_code IN ('1', '2')
    AND ai.engagement_id IS NOT NULL
),
req_cat AS MATERIALIZED (
  SELECT qc.category_id
  FROM questionnaire_categories qc
  WHERE qc.category_of = 'metsights'
    AND qc.category_key IN {_REQUIRED_KEYS_SQL}
),
pkg_req AS MATERIALIZED (
  SELECT apc.package_id, apc.category_id
  FROM assessment_package_categories apc
  JOIN req_cat rc ON rc.category_id = apc.category_id
),
pkg_any AS MATERIALIZED (
  SELECT DISTINCT apc.package_id
  FROM assessment_package_categories apc
  JOIN questionnaire_categories qc ON qc.category_id = apc.category_id
  WHERE qc.category_of = 'metsights'
)"""


def _done_cand_cte(period_on_completed_at: str, all_time: bool) -> str:
    if all_time:
        # All-time also counts filled users without a completion stamp: every enrolled pair with a
        # MetSights instance is a candidate.
        return """
done_cand AS MATERIALIZED (
  SELECT DISTINCT i.user_id, i.engagement_id
  FROM ms_inst i
  JOIN engagement_participants ep ON ep.user_id = i.user_id AND ep.engagement_id = i.engagement_id
)"""
    return f"""
done_cand AS MATERIALIZED (
  SELECT DISTINCT i.user_id, i.engagement_id
  FROM assessment_category_progress acp
  JOIN ms_inst i ON i.assessment_instance_id = acp.assessment_instance_id
  JOIN pkg_req pr ON pr.package_id = i.package_id AND pr.category_id = acp.category_id
  JOIN engagement_participants ep ON ep.user_id = i.user_id AND ep.engagement_id = i.engagement_id
  WHERE {period_on_completed_at}
)"""


def _pending_cand_cte(period_on_assigned_at: str) -> str:
    return f"""
first_inst AS MATERIALIZED (
  SELECT DISTINCT ON (i.user_id, i.engagement_id) i.user_id, i.engagement_id, i.assigned_at
  FROM ms_inst i
  ORDER BY i.user_id, i.engagement_id, i.assessment_instance_id ASC
),
pend_cand AS MATERIALIZED (
  SELECT ep.user_id, ep.engagement_id, e.organization_id, fi.assigned_at
  FROM engagement_participants ep
  JOIN engagements e ON e.engagement_id = ep.engagement_id
  LEFT JOIN first_inst fi ON fi.user_id = ep.user_id AND fi.engagement_id = ep.engagement_id
  WHERE {period_on_assigned_at}
)"""


def _bioai_cand_cte(period_on_stamp: str) -> str:
    return f"""
curr_pbb AS MATERIALIZED (
  SELECT DISTINCT ON (pbb.engagement_participant_id)
    pbb.engagement_participant_id, pbb.diagnostic_report_url
  FROM participant_blood_bookings pbb
  WHERE pbb.status = 1
    AND pbb.relation <> 'resample'
  ORDER BY pbb.engagement_participant_id, pbb.collected_at DESC NULLS LAST, pbb.id DESC
),
blood AS MATERIALIZED (
  SELECT ep.user_id, ep.engagement_participant_id, ep.engagement_id,
         e.organization_id, e.assessment_package_id
  FROM curr_pbb
  JOIN engagement_participants ep ON ep.engagement_participant_id = curr_pbb.engagement_participant_id
  JOIN engagements e ON e.engagement_id = ep.engagement_id
  WHERE curr_pbb.diagnostic_report_url IS NOT NULL
    AND btrim(curr_pbb.diagnostic_report_url) <> ''
),
primary_inst AS MATERIALIZED (
  SELECT DISTINCT ON (b.user_id, b.engagement_id)
    b.user_id, b.engagement_id, ai.completed_at
  FROM blood b
  JOIN assessment_instances ai ON ai.user_id = b.user_id AND ai.engagement_id = b.engagement_id
  ORDER BY b.user_id, b.engagement_id,
    CASE WHEN b.assessment_package_id IS NOT NULL AND ai.package_id = b.assessment_package_id
         THEN 0 ELSE 1 END,
    ai.assessment_instance_id ASC
),
ihr_eng AS MATERIALIZED (
  SELECT DISTINCT ON (ihr.user_id, ihr.engagement_id)
    ihr.user_id, ihr.engagement_id, ihr.report_id, ihr.report_url, ihr.created_at
  FROM individual_health_report ihr
  WHERE ihr.engagement_id IS NOT NULL
  ORDER BY ihr.user_id, ihr.engagement_id, ihr.report_id DESC
),
ihr_user AS MATERIALIZED (
  -- Per-user fallback report. Same scope as the legacy loader: only reports with no engagement or
  -- whose engagement appears in the blood set (reports from unrelated engagements are ignored).
  SELECT DISTINCT ON (ihr.user_id)
    ihr.user_id, ihr.report_id, ihr.report_url, ihr.created_at
  FROM individual_health_report ihr
  WHERE ihr.user_id IN (SELECT user_id FROM blood)
    AND (ihr.engagement_id IS NULL OR ihr.engagement_id IN (SELECT engagement_id FROM blood))
  ORDER BY ihr.user_id, ihr.report_id DESC
),
bio_raw AS (
  SELECT
    b.user_id, b.engagement_id, b.organization_id, b.engagement_participant_id,
    CASE
      WHEN ie.report_id IS NOT NULL THEN COALESCE(ie.created_at, pi.completed_at)
      WHEN iu.report_id IS NOT NULL THEN COALESCE(iu.created_at, pi.completed_at)
      ELSE pi.completed_at
    END AS stamp,
    CASE
      WHEN ie.report_id IS NOT NULL THEN NULLIF(btrim(COALESCE(ie.report_url, '')), '') IS NULL
      WHEN iu.report_id IS NOT NULL THEN NULLIF(btrim(COALESCE(iu.report_url, '')), '') IS NULL
      ELSE TRUE
    END AS report_empty
  FROM blood b
  JOIN primary_inst pi ON pi.user_id = b.user_id AND pi.engagement_id = b.engagement_id
  LEFT JOIN ihr_eng ie ON ie.user_id = b.user_id AND ie.engagement_id = b.engagement_id
  LEFT JOIN ihr_user iu ON iu.user_id = b.user_id
),
bio_cand AS MATERIALIZED (
  SELECT user_id, engagement_id, organization_id, engagement_participant_id, stamp
  FROM bio_raw
  WHERE report_empty AND {period_on_stamp}
)"""


# Completeness check, only for chk_pairs.
_FILLED_CTES = """
chk_inst AS MATERIALIZED (
  SELECT i.assessment_instance_id, i.user_id, i.engagement_id, i.package_id
  FROM ms_inst i
  JOIN chk_pairs c ON c.user_id = i.user_id AND c.engagement_id = i.engagement_id
),
ir AS MATERIALIZED (
  SELECT ci.assessment_instance_id, ci.user_id, ci.engagement_id, pr.category_id,
         acp.status, acp.completed_at
  FROM chk_inst ci
  JOIN pkg_req pr ON pr.package_id = ci.package_id
  LEFT JOIN assessment_category_progress acp
    ON acp.assessment_instance_id = ci.assessment_instance_id
   AND acp.category_id = pr.category_id
),
need AS MATERIALIZED (
  -- Response fallback is only needed where progress is not already complete.
  SELECT DISTINCT assessment_instance_id, category_id
  FROM ir
  WHERE status IS DISTINCT FROM 1
),
req_q AS MATERIALIZED (
  SELECT DISTINCT qcq.category_id, qcq.question_id
  FROM questionnaire_category_questions qcq
  JOIN req_cat rc ON rc.category_id = qcq.category_id
  JOIN questionnaire_definitions qd ON qd.question_id = qcq.question_id AND qd.is_required IS TRUE
),
req_cnt AS MATERIALIZED (
  SELECT category_id, COUNT(*)::int AS cnt FROM req_q GROUP BY category_id
),
resp_agg AS MATERIALIZED (
  -- One pass: a row here means the instance has responses tagged with the category (has_resp);
  -- ans_cnt is how many distinct required questions of that category are answered.
  SELECT n.assessment_instance_id, n.category_id, COUNT(DISTINCT rq.question_id)::int AS ans_cnt
  FROM need n
  JOIN questionnaire_responses qr
    ON qr.assessment_instance_id = n.assessment_instance_id
   -- "= ANY" (not "@>") keeps the planner on the instance index; the GIN index on category_ids
   -- matches thousands of rows per category and made this step slow.
   AND n.category_id = ANY (qr.category_ids)
  LEFT JOIN req_q rq ON rq.category_id = n.category_id AND rq.question_id = qr.question_id
  GROUP BY n.assessment_instance_id, n.category_id
),
cat_eff AS (
  SELECT ir.user_id, ir.engagement_id, ir.completed_at,
    CASE
      WHEN ir.status = 1 THEN TRUE
      WHEN ra.assessment_instance_id IS NOT NULL AND ra.ans_cnt >= COALESCE(rc.cnt, 0) THEN TRUE
      ELSE FALSE
    END AS is_complete
  FROM ir
  LEFT JOIN resp_agg ra
    ON ra.assessment_instance_id = ir.assessment_instance_id AND ra.category_id = ir.category_id
  LEFT JOIN req_cnt rc ON rc.category_id = ir.category_id
),
pair_fill AS MATERIALIZED (
  SELECT user_id, engagement_id,
         BOOL_AND(is_complete) AS all_complete,
         MAX(completed_at) FILTER (WHERE is_complete) AS completion_at
  FROM cat_eff
  GROUP BY user_id, engagement_id
),
filled AS MATERIALIZED (
  SELECT DISTINCT ci.user_id, ci.engagement_id, pf.completion_at
  FROM chk_inst ci
  JOIN pkg_any pa ON pa.package_id = ci.package_id
  LEFT JOIN pair_fill pf ON pf.user_id = ci.user_id AND pf.engagement_id = ci.engagement_id
  WHERE COALESCE(pf.all_complete, TRUE)
)"""


def _best_ctes(metrics: Iterable[str], period_on_completion: str) -> str:
    parts: list[str] = []
    if METRIC_DONE in metrics:
        parts.append(f"""
done_best AS (
  SELECT DISTINCT ON (f.user_id) f.user_id, e.organization_id
  FROM filled f
  JOIN done_cand dc ON dc.user_id = f.user_id AND dc.engagement_id = f.engagement_id
  JOIN engagements e ON e.engagement_id = f.engagement_id
  WHERE {period_on_completion.replace('{x}', 'f.completion_at')}
  ORDER BY f.user_id, f.completion_at DESC NULLS LAST, (e.organization_id IS NOT NULL) DESC
)""")
    if METRIC_PENDING in metrics:
        parts.append("""
pending_best AS (
  SELECT DISTINCT ON (pc.user_id) pc.user_id, pc.organization_id
  FROM pend_cand pc
  LEFT JOIN filled f ON f.user_id = pc.user_id AND f.engagement_id = pc.engagement_id
  WHERE f.user_id IS NULL
  ORDER BY pc.user_id, pc.assigned_at DESC NULLS LAST,
           (pc.organization_id IS NOT NULL) DESC, pc.engagement_id DESC
)""")
    if METRIC_BIOAI in metrics:
        parts.append("""
bioai_best AS (
  SELECT DISTINCT ON (bc.user_id) bc.user_id, bc.organization_id
  FROM bio_cand bc
  JOIN filled f ON f.user_id = bc.user_id AND f.engagement_id = bc.engagement_id
  ORDER BY bc.user_id, bc.stamp DESC NULLS LAST, bc.engagement_participant_id DESC
)""")
    return ",".join(parts)


def build_heavy_sql(
    metrics: Iterable[str],
    *,
    start: datetime | None,
    end: datetime | None,
    all_time: bool,
    rows_for: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build one statement for the requested metrics.

    rows_for=None returns (metric, total, b2b, b2c) per metric; rows_for=<metric> returns
    (user_id, organization_id) rows for that one metric.
    """
    metrics = tuple(m for m in ALL_METRICS if m in set(metrics))
    if not metrics:
        raise ValueError("no metrics requested")

    def period(expr: str) -> str:
        return _period_sql(expr, start=start, end=end, all_time=all_time)

    ctes = [_BASE_CTES]
    pair_sources: list[str] = []
    if METRIC_DONE in metrics:
        ctes.append(_done_cand_cte(period("acp.completed_at"), all_time))
        pair_sources.append("SELECT user_id, engagement_id FROM done_cand")
    if METRIC_PENDING in metrics:
        ctes.append(_pending_cand_cte(period("fi.assigned_at")))
        pair_sources.append("SELECT user_id, engagement_id FROM pend_cand")
    if METRIC_BIOAI in metrics:
        ctes.append(_bioai_cand_cte(period("stamp")))
        pair_sources.append("SELECT user_id, engagement_id FROM bio_cand")
    ctes.append(
        "\nchk_pairs AS MATERIALIZED (\n  "
        + "\n  UNION\n  ".join(pair_sources)
        + "\n)"
    )
    ctes.append(_FILLED_CTES)
    ctes.append(_best_ctes(metrics, period("{x}")))

    if rows_for is not None:
        final = f"SELECT user_id, organization_id FROM {rows_for}_best"
    else:
        final = "\nUNION ALL\n".join(
            f"""SELECT '{m}' AS metric,
       COUNT(*)::int AS total,
       COUNT(*) FILTER (WHERE organization_id IS NOT NULL)::int AS b2b,
       COUNT(*) FILTER (WHERE organization_id IS NULL)::int AS b2c
FROM {m}_best"""
            for m in metrics
        )
    sql = "WITH " + ",".join(ctes) + "\n" + final
    return sql, _params(start, end, all_time)


async def _execute_heavy(db: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
    """Run a heavy statement with nested-loop joins disabled for that statement only.

    The intermediate sets (candidate pairs, instances, categories) are built in CTEs, and Postgres
    estimates ~1 row for each of them while all_time really has ~10k. With those estimates it picks
    nested loops that compare every row with every other row (all_time ran past the 30s
    statement_timeout). Hash joins are the right plan at every size here (all_time ~0.5s), so
    nested loops are switched off with a transaction-local setting and the previous value is
    restored right after. If the statement fails, the transaction rollback restores it.
    """
    previous = (await db.execute(text("SELECT current_setting('enable_nestloop')"))).scalar_one()
    await db.execute(text("SELECT set_config('enable_nestloop', 'off', true)"))
    rows = (await db.execute(text(sql), params)).all()
    await db.execute(text("SELECT set_config('enable_nestloop', :v, true)"), {"v": previous})
    return rows


async def sql_heavy_counts(
    db: AsyncSession,
    *,
    metrics: Iterable[str] = ALL_METRICS,
    start: datetime | None,
    end: datetime | None,
    all_time: bool,
) -> dict[str, dict[str, int]]:
    """{metric: {total, b2b, b2c}} for the requested metrics, computed in ONE statement."""
    sql, params = build_heavy_sql(metrics, start=start, end=end, all_time=all_time)
    rows = await _execute_heavy(db, sql, params)
    return {
        r.metric: {"total": int(r.total), "b2b": int(r.b2b), "b2c": int(r.b2c)} for r in rows
    }


async def _rows(db: AsyncSession, metric: str, *, start, end, all_time) -> dict[int, int | None]:
    sql, params = build_heavy_sql((metric,), start=start, end=end, all_time=all_time, rows_for=metric)
    rows = await _execute_heavy(db, sql, params)
    return {
        int(r.user_id): (int(r.organization_id) if r.organization_id is not None else None)
        for r in rows
    }


# Public API kept for existing callers (individual endpoints, detail pages).

async def sql_questionnaire_done_counts(
    db: AsyncSession, *, completed_from: datetime | None, completed_to: datetime | None, all_time: bool
) -> dict[str, int]:
    out = await sql_heavy_counts(
        db, metrics=(METRIC_DONE,), start=completed_from, end=completed_to, all_time=all_time
    )
    return out[METRIC_DONE]


async def sql_questionnaire_done_users_by_org(
    db: AsyncSession, *, completed_from: datetime | None, completed_to: datetime | None, all_time: bool
) -> dict[int, int | None]:
    return await _rows(db, METRIC_DONE, start=completed_from, end=completed_to, all_time=all_time)


async def sql_questionnaire_pending_counts(
    db: AsyncSession, *, assigned_from: datetime | None, assigned_to: datetime | None, all_time: bool
) -> dict[str, int]:
    out = await sql_heavy_counts(
        db, metrics=(METRIC_PENDING,), start=assigned_from, end=assigned_to, all_time=all_time
    )
    return out[METRIC_PENDING]


async def sql_questionnaire_pending_users_by_org(
    db: AsyncSession, *, assigned_from: datetime | None, assigned_to: datetime | None, all_time: bool
) -> dict[int, int | None]:
    return await _rows(db, METRIC_PENDING, start=assigned_from, end=assigned_to, all_time=all_time)


async def sql_bio_ai_pending_counts(
    db: AsyncSession, *, stamp_from: datetime | None, stamp_to: datetime | None, all_time: bool
) -> dict[str, int]:
    out = await sql_heavy_counts(
        db, metrics=(METRIC_BIOAI,), start=stamp_from, end=stamp_to, all_time=all_time
    )
    return out[METRIC_BIOAI]


async def sql_bio_ai_pending_audience_by_user(
    db: AsyncSession, *, stamp_from: datetime | None, stamp_to: datetime | None, all_time: bool
) -> dict[int, str]:
    by_org = await _rows(db, METRIC_BIOAI, start=stamp_from, end=stamp_to, all_time=all_time)
    return {uid: ("B2B" if org is not None else "B2C") for uid, org in by_org.items()}
