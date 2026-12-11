"""Dashboard year-stats and overview/operations for admin KPI cards."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from common.listing import sanitize_list_search
from common.responses import success_response
from db.session import get_db
from modules.dashboard.b2c_command_service import (
    b2c_bioai_reports_count,
    b2c_bioai_reports_page,
    b2c_collection_tomorrow_count,
    b2c_collection_tomorrow_page,
    b2c_consultation_done_count,
    b2c_consultation_done_page,
    b2c_coupon_usage,
    b2c_coupon_users_page,
    b2c_lab_report_delivered_count,
    b2c_lab_report_delivered_page,
    b2c_package_performance,
    b2c_package_users_page,
    b2c_summary_counts,
    b2c_tests_completed_count,
    b2c_tests_completed_page,
    b2c_total_bookings_count,
    b2c_total_bookings_page,
    b2c_users_page,
)
from modules.dashboard.command_period import resolve_period_bounds
from modules.dashboard.command_service import (
    b2b_engagements_page,
    b2b_summary_counts,
    bio_ai_pending_counts,
    bio_ai_pending_page,
    bioai_report_generated_counts,
    bioai_report_generated_page,
    blood_report_generated_counts,
    blood_report_generated_page,
    blood_reports_pending_counts,
    blood_reports_pending_page,
    consultation_done_counts,
    consultation_done_page,
    consultation_pending_counts,
    consultation_pending_page,
    failed_notifications_page,
    notification_health_counts,
    open_engagement_counts,
    open_engagement_page,
    overdue_collections_counts,
    overdue_collections_page,
    people_registered_count,
    people_registered_page,
    questionnaire_done_counts,
    questionnaire_done_page,
    questionnaire_pending_counts,
    questionnaire_pending_page,
    tests_completed_counts,
    tests_completed_page,
    tickets_counts,
    tickets_page,
    upcoming_collections_counts,
    upcoming_collections_page,
)
from modules.dashboard.overview_summary import build_command_overview_summary
from modules.dashboard.service import (
    build_dashboard_operations,
    build_dashboard_overview,
    year_stats_payload,
)
from modules.employee.dependencies import get_current_employee
from core.exceptions import AppError
from modules.employee.models import EmployeeRole
from modules.employee.service import EmployeeContext
from modules.engagements.models import Engagement, EngagementParticipant
from modules.notifications.dependencies import get_notifications_service
from modules.notifications.service import NotificationsService
from modules.questionnaire.dependencies import get_questionnaire_management_service
from modules.questionnaire.service import QuestionnaireService

async def require_dashboard_staff(
    employee: EmployeeContext = Depends(get_current_employee),
) -> EmployeeContext:
    """Dashboard data covers every user and engagement: admins and Inferior Admins only.

    ``/admin/dashboard`` is excluded from the RBAC middleware, and ``get_current_employee`` alone
    accepts any active employee role (legacy org manager / expert / assistant rows included).
    """

    if employee.role not in (EmployeeRole.admin, EmployeeRole.inferior_admin):
        raise AppError(
            status_code=403,
            error_code="FORBIDDEN",
            message="You do not have permission to view the dashboard",
        )
    return employee


router = APIRouter(
    prefix="/admin/dashboard",
    tags=["dashboard"],
    dependencies=[Depends(require_dashboard_staff)],
)


@router.get("/year-stats")
async def get_year_stats(
    year: int = Query(..., ge=2000, le=2100),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee  # auth gate only
    return success_response(await year_stats_payload(db, year=year))


@router.get("/participant-stats")
async def get_participant_stats(
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee  # auth gate only

    total = (
        await db.execute(
            select(func.count())
            .select_from(EngagementParticipant)
            .join(Engagement, Engagement.engagement_id == EngagementParticipant.engagement_id)
            .where(Engagement.status.in_(("running", "scheduled")))
        )
    ).scalar_one()

    return success_response({"engagement_participants_total": int(total or 0)})


@router.get("/overview")
async def get_dashboard_overview(
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    payload = await build_dashboard_overview(db, employee=employee)
    return success_response(payload)


@router.get("/operations")
async def get_dashboard_operations(
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    payload = await build_dashboard_operations(db, employee=employee)
    return success_response(payload)


@router.get("/command/overview-summary")
async def get_command_overview_summary(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    refresh: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    data, meta = await build_command_overview_summary(
        db,
        period=period,
        from_date=from_date,
        to_date=to_date,
        refresh=refresh,
    )
    return success_response(data, meta=meta)


@router.get("/command/notification-health")
async def get_command_notification_health(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    counts = await notification_health_counts(
        db, dispatched_from=start, dispatched_to=end
    )
    return success_response(counts, meta={"period": preset})


@router.get("/command/notification-health/failed")
async def get_command_notification_health_failed(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    notifications_service: NotificationsService = Depends(get_notifications_service),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    rows, total = await failed_notifications_page(
        db,
        notifications_service=notifications_service,
        dispatched_from=start,
        dispatched_to=end,
        page=page,
        limit=limit,
    
        search=search,
    )
    return success_response(
        rows,
        meta={"period": preset, "page": page, "limit": limit, "total": total},
    )


@router.get("/command/people-registered")
async def get_command_people_registered(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await people_registered_count(
            db,
            created_from=start,
            created_to=end,
            all_time=all_time,
            search=search,
        )
        return success_response(
            [],
            meta={"period": preset, "page": page, "limit": limit, "total": total},
        )
    rows, total = await people_registered_page(
        db,
        created_from=start,
        created_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={"period": preset, "page": page, "limit": limit, "total": total},
    )


@router.get("/command/tests-completed")
async def get_command_tests_completed(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await tests_completed_counts(
            db,
            collected_from=start,
            collected_to=end,
            all_time=all_time,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "total": counts["total"],
                "b2b": counts["b2b"],
                "b2c": counts["b2c"],
            },
        )
    rows, counts = await tests_completed_page(
        db,
        collected_from=start,
        collected_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": counts["total"],
            "b2b": counts["b2b"],
            "b2c": counts["b2c"],
        },
    )


@router.get("/command/questionnaire-done")
async def get_command_questionnaire_done(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await questionnaire_done_counts(
            db,
            completed_from=start,
            completed_to=end,
            all_time=all_time,
            questionnaire_service=questionnaire_service,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "total": counts["total"],
                "b2b": counts["b2b"],
                "b2c": counts["b2c"],
            },
        )
    rows, counts = await questionnaire_done_page(
        db,
        completed_from=start,
        completed_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": counts["total"],
            "b2b": counts["b2b"],
            "b2c": counts["b2c"],
        },
    )


@router.get("/command/blood-report-generated")
async def get_command_blood_report_generated(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await blood_report_generated_counts(
            db,
            received_from=start,
            received_to=end,
            all_time=all_time,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "total": counts["total"],
                "b2b": counts["b2b"],
                "b2c": counts["b2c"],
            },
        )
    rows, counts = await blood_report_generated_page(
        db,
        received_from=start,
        received_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": counts["total"],
            "b2b": counts["b2b"],
            "b2c": counts["b2c"],
        },
    )


@router.get("/command/bioai-report-generated")
async def get_command_bioai_report_generated(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await bioai_report_generated_counts(
            db,
            received_from=start,
            received_to=end,
            all_time=all_time,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "total": counts["total"],
                "b2b": counts["b2b"],
                "b2c": counts["b2c"],
            },
        )
    rows, counts = await bioai_report_generated_page(
        db,
        received_from=start,
        received_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": counts["total"],
            "b2b": counts["b2b"],
            "b2c": counts["b2c"],
        },
    )


@router.get("/command/consultation-done")
async def get_command_consultation_done(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await consultation_done_counts(
            db,
            done_from=start,
            done_to=end,
            all_time=all_time,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "total": counts["total"],
                "b2b": counts["b2b"],
                "b2c": counts["b2c"],
            },
        )
    rows, counts = await consultation_done_page(
        db,
        done_from=start,
        done_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": counts["total"],
            "b2b": counts["b2b"],
            "b2c": counts["b2c"],
        },
    )


@router.get("/command/open-engagements")
async def get_command_open_engagements(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await open_engagement_counts(
            db,
            start_from=start,
            start_to=end,
            all_time=all_time,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "total": counts["total"],
                "b2b": counts["b2b"],
                "b2c": counts["b2c"],
            },
        )
    rows, counts = await open_engagement_page(
        db,
        start_from=start,
        start_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": counts["total"],
            "b2b": counts["b2b"],
            "b2c": counts["b2c"],
        },
    )


@router.get("/command/tickets")
async def get_command_tickets(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await tickets_counts(
            db,
            created_from=start,
            created_to=end,
            all_time=all_time,
        )
        return success_response(
            [],
            meta={
                "period": preset,
                "page": page,
                "limit": limit,
                "open": counts["open"],
                "solved": counts["solved"],
                "total": counts["total"],
            },
        )
    rows, counts = await tickets_page(
        db,
        created_from=start,
        created_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "open": counts["open"],
            "solved": counts["solved"],
            "total": counts["total"],
        },
    )


def _audience_meta(preset: str, page: int, limit: int, counts: dict) -> dict:
    return {
        "period": preset,
        "page": page,
        "limit": limit,
        "total": counts["total"],
        "b2b": counts["b2b"],
        "b2c": counts["b2c"],
    }


@router.get("/command/upcoming-collections")
async def get_command_upcoming_collections(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await upcoming_collections_counts(
            db,
            collection_from=start,
            collection_to=end,
            all_time=all_time,
        )
        return success_response([], meta=_audience_meta(preset, page, limit, counts))
    rows, counts = await upcoming_collections_page(
        db,
        collection_from=start,
        collection_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_audience_meta(preset, page, limit, counts))


@router.get("/command/overdue-collections")
async def get_command_overdue_collections(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await overdue_collections_counts(
            db,
            collection_from=start,
            collection_to=end,
            all_time=all_time,
        )
        return success_response([], meta=_audience_meta(preset, page, limit, counts))
    rows, counts = await overdue_collections_page(
        db,
        collection_from=start,
        collection_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_audience_meta(preset, page, limit, counts))


@router.get("/command/questionnaire-pending")
async def get_command_questionnaire_pending(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await questionnaire_pending_counts(
            db,
            assigned_from=start,
            assigned_to=end,
            all_time=all_time,
            questionnaire_service=questionnaire_service,
        )
        return success_response([], meta=_audience_meta(preset, page, limit, counts))
    rows, counts = await questionnaire_pending_page(
        db,
        assigned_from=start,
        assigned_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_audience_meta(preset, page, limit, counts))


@router.get("/command/blood-reports-pending")
async def get_command_blood_reports_pending(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await blood_reports_pending_counts(
            db,
            collected_from=start,
            collected_to=end,
            all_time=all_time,
        )
        return success_response([], meta=_audience_meta(preset, page, limit, counts))
    rows, counts = await blood_reports_pending_page(
        db,
        collected_from=start,
        collected_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_audience_meta(preset, page, limit, counts))


@router.get("/command/bioai-pending")
async def get_command_bioai_pending(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await bio_ai_pending_counts(
            db,
            stamp_from=start,
            stamp_to=end,
            all_time=all_time,
            questionnaire_service=questionnaire_service,
        )
        return success_response([], meta=_audience_meta(preset, page, limit, counts))
    rows, counts = await bio_ai_pending_page(
        db,
        stamp_from=start,
        stamp_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_audience_meta(preset, page, limit, counts))


@router.get("/command/consultation-pending")
async def get_command_consultation_pending(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        counts = await consultation_pending_counts(
            db,
            created_from=start,
            created_to=end,
            all_time=all_time,
        )
        return success_response([], meta=_audience_meta(preset, page, limit, counts))
    rows, counts = await consultation_pending_page(
        db,
        created_from=start,
        created_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_audience_meta(preset, page, limit, counts))


@router.get("/command/b2b/summary")
async def get_command_b2b_summary(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    counts = await b2b_summary_counts(
        db,
        start_from=start,
        start_to=end,
        all_time=preset == "all_time",
    )
    return success_response(counts, meta={"period": preset})


@router.get("/command/b2b/engagements")
async def get_command_b2b_engagements(
    bucket: str = Query(..., description="ongoing | upcoming | completed"),
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    rows, total = await b2b_engagements_page(
        db,
        bucket=bucket,
        start_from=start,
        start_to=end,
        all_time=preset == "all_time",
        page=page,
        limit=limit,
    )
    return success_response(
        rows,
        meta={
            "period": preset,
            "page": page,
            "limit": limit,
            "total": total,
            "bucket": bucket.strip().lower(),
        },
    )


def _b2c_period_meta(preset: str, page: int, limit: int, total: int) -> dict:
    return {
        "period": preset,
        "page": page,
        "limit": limit,
        "total": total,
    }


@router.get("/command/b2c/summary")
async def get_command_b2c_summary(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    data = await b2c_summary_counts(
        db,
        start_from=start,
        start_to=end,
        all_time=preset == "all_time",
    )
    return success_response(data, meta={"period": preset})


@router.get("/command/b2c/total-bookings")
async def get_command_b2c_total_bookings(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await b2c_total_bookings_count(
            db, created_from=start, created_to=end, all_time=all_time
        )
        return success_response([], meta=_b2c_period_meta(preset, page, limit, total))
    rows, total = await b2c_total_bookings_page(
        db,
        created_from=start,
        created_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_b2c_period_meta(preset, page, limit, total))


@router.get("/command/b2c/collection-tomorrow")
async def get_command_b2c_collection_tomorrow(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await b2c_collection_tomorrow_count(
            db,
            collection_from=start,
            collection_to=end,
            all_time=all_time,
        )
        return success_response([], meta=_b2c_period_meta(preset, page, limit, total))
    rows, total = await b2c_collection_tomorrow_page(
        db,
        collection_from=start,
        collection_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_b2c_period_meta(preset, page, limit, total))


@router.get("/command/b2c/tests-completed")
async def get_command_b2c_tests_completed(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await b2c_tests_completed_count(
            db, collected_from=start, collected_to=end, all_time=all_time
        )
        return success_response([], meta=_b2c_period_meta(preset, page, limit, total))
    rows, total = await b2c_tests_completed_page(
        db,
        collected_from=start,
        collected_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_b2c_period_meta(preset, page, limit, total))


@router.get("/command/b2c/lab-report-delivered")
async def get_command_b2c_lab_report_delivered(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await b2c_lab_report_delivered_count(
            db, dispatched_from=start, dispatched_to=end, all_time=all_time
        )
        return success_response([], meta=_b2c_period_meta(preset, page, limit, total))
    rows, total = await b2c_lab_report_delivered_page(
        db,
        dispatched_from=start,
        dispatched_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_b2c_period_meta(preset, page, limit, total))


@router.get("/command/b2c/bio-ai-reports")
async def get_command_b2c_bio_ai_reports(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await b2c_bioai_reports_count(
            db, received_from=start, received_to=end, all_time=all_time
        )
        return success_response([], meta=_b2c_period_meta(preset, page, limit, total))
    rows, total = await b2c_bioai_reports_page(
        db,
        received_from=start,
        received_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_b2c_period_meta(preset, page, limit, total))


@router.get("/command/b2c/consultation-done")
async def get_command_b2c_consultation_done(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    include_rows: bool = Query(True),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    all_time = preset == "all_time"
    if not include_rows:
        total = await b2c_consultation_done_count(
            db, done_from=start, done_to=end, all_time=all_time
        )
        return success_response([], meta=_b2c_period_meta(preset, page, limit, total))
    rows, total = await b2c_consultation_done_page(
        db,
        done_from=start,
        done_to=end,
        all_time=all_time,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(rows, meta=_b2c_period_meta(preset, page, limit, total))


@router.get("/command/b2c/package-performance")
async def get_command_b2c_package_performance(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    rows = await b2c_package_performance(
        db,
        created_from=start,
        created_to=end,
        all_time=preset == "all_time",
    )
    return success_response(rows, meta={"period": preset, "total": len(rows)})


@router.get("/command/b2c/package-performance/users")
async def get_command_b2c_package_users(
    package_id: int = Query(..., ge=1),
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    rows, total = await b2c_package_users_page(
        db,
        package_id=package_id,
        created_from=start,
        created_to=end,
        all_time=preset == "all_time",
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            **_b2c_period_meta(preset, page, limit, total),
            "package_id": package_id,
        },
    )


@router.get("/command/b2c/coupon-usage")
async def get_command_b2c_coupon_usage(
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
):
    del employee
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    rows = await b2c_coupon_usage(
        db,
        created_from=start,
        created_to=end,
        all_time=preset == "all_time",
    )
    return success_response(rows, meta={"period": preset, "total": len(rows)})


@router.get("/command/b2c/coupon-usage/users")
async def get_command_b2c_coupon_users(
    discount_code_id: int = Query(..., ge=1),
    period: str = Query("this_week"),
    from_date: date | None = Query(None, alias="from"),
    to_date: date | None = Query(None, alias="to"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    start, end, preset = resolve_period_bounds(
        period=period, from_date=from_date, to_date=to_date
    )
    rows, total = await b2c_coupon_users_page(
        db,
        discount_code_id=discount_code_id,
        created_from=start,
        created_to=end,
        all_time=preset == "all_time",
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={
            **_b2c_period_meta(preset, page, limit, total),
            "discount_code_id": discount_code_id,
        },
    )


@router.get("/command/b2c/users")
async def get_command_b2c_users(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    questionnaire_service: QuestionnaireService = Depends(
        get_questionnaire_management_service
    ),
):
    del employee
    search = sanitize_list_search(search)
    rows, total = await b2c_users_page(
        db,
        page=page,
        limit=limit,
        questionnaire_service=questionnaire_service,
    
        search=search,
    )
    return success_response(
        rows,
        meta={"page": page, "limit": limit, "total": total},
    )
