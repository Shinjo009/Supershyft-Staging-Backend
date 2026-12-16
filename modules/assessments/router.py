"""Assessments HTTP routes (user-facing)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from common.responses import success_response
from core.exceptions import AppError
from core.dependencies import get_current_user, get_optional_user
from db.session import get_db
from modules.assessments.dependencies import (
    get_assessment_package_categories_service,
    get_assessments_service,
)
from modules.aurae.dependencies import get_aurae_service
from modules.aurae.service import AuraeService
from modules.assessments.package_questions_service import AssessmentPackageCategoriesService
from modules.assessments.schemas import (
    AssessmentStatusUpdateRequest,
    AssessmentSubmitLegacyRequest,
    AssessmentSubmitRequest,
    MetsightsImportRequest,
    MetsightsBatchImportRequest,
    MetsightsRecordIdUpdate,
)
from modules.assessments.service import AssessmentsService
from modules.employee.dependencies import get_current_employee, get_optional_employee
from modules.metsights.dependencies import get_metsights_sync_service
from modules.metsights.sync_service import MetsightsSyncService
from modules.employee.service import EmployeeContext
from modules.employee.models import EmployeeRole
from modules.employee.permissions import PermissionAction, context_task_allows


router = APIRouter(prefix="/assessments", tags=["assessments"])


def _employee_can_admin_assessments(employee: EmployeeContext | None) -> bool:
    if employee is None:
        return False
    if employee.role != EmployeeRole.inferior_admin:
        return True
    return context_task_allows(
        employee, "assessments", "integrations", PermissionAction.edit
    )


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()

    if request.client is None:
        return "unknown"

    return request.client.host


@router.get("/me")
async def list_my_assessments(
    request: Request,
    page: int = 1,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    assessments_service: AssessmentsService = Depends(get_assessments_service),
):
    if page < 1 or limit < 1 or limit > 100:
        raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")

    rows, total = await assessments_service.list_my_assessments(
        db,
        user_id=user.user_id,
        page=page,
        limit=limit,
    )

    data = []
    for instance, package in rows:
        data.append(
            {
                "assessment_instance_id": instance.assessment_instance_id,
                "package_id": instance.package_id,
                "package_code": getattr(package, "package_code", None) if package is not None else None,
                "package_display_name": getattr(package, "display_name", None) if package is not None else None,
                "engagement_id": instance.engagement_id,
                "status": instance.status,
                "metsights_record_id": instance.metsights_record_id,
                "assigned_at": instance.assigned_at,
                "completed_at": instance.completed_at,
            }
        )

    return success_response(data, meta={"page": page, "limit": limit, "total": total})


@router.get("/{assessment_instance_id}")
async def get_assessment_details(
    assessment_instance_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    assessments_service: AssessmentsService = Depends(get_assessments_service),
):
    instance, package = await assessments_service.get_assessment_details_for_user(
        db,
        assessment_instance_id=assessment_instance_id,
        user_id=user.user_id,
    )

    return success_response(
        {
            "assessment_instance_id": instance.assessment_instance_id,
            "package_id": instance.package_id,
            "package_code": getattr(package, "package_code", None) if package is not None else None,
            "package_display_name": getattr(package, "display_name", None) if package is not None else None,
            "engagement_id": instance.engagement_id,
            "status": instance.status,
            "metsights_record_id": instance.metsights_record_id,
            "assigned_at": instance.assigned_at,
            "completed_at": instance.completed_at,
        }
    )


@router.post("/{assessment_instance_id}/submit")
async def submit_assessment(
    assessment_instance_id: int,
    request: Request,
    body: AssessmentSubmitRequest,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    sync_service: MetsightsSyncService = Depends(get_metsights_sync_service),
):
    """Push answers for a specific Metsights category using the strategy engine."""

    data = await sync_service.submit_category_to_metsights(
        db,
        assessment_instance_id=assessment_instance_id,
        user_id=user.user_id,
        category_key=body.category,
        category_of=body.category_of,
    )
    await db.commit()
    return success_response(data)


@router.post("/{assessment_instance_id}/submit-legacy")
async def submit_assessment_legacy(
    assessment_instance_id: int,
    request: Request,
    body: AssessmentSubmitLegacyRequest | None = None,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    assessments_service: AssessmentsService = Depends(get_assessments_service),
    sync_service: MetsightsSyncService = Depends(get_metsights_sync_service),
):
    """Legacy submit: push all answers to Metsights and mark assessment completed."""

    source_ids = body.effective_source_ids if body else None

    data = await assessments_service.submit_assessment_for_user(
        db,
        user_id=user.user_id,
        assessment_instance_id=assessment_instance_id,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
        metsights_sync=sync_service,
        source_assessment_instance_ids=source_ids,
    )
    await db.commit()
    return success_response(data)


@router.post("/{assessment_instance_id}/metsights/import-answers")
async def import_metsights_questionnaire_answers(
    assessment_instance_id: int,
    body: MetsightsImportRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    employee=Depends(get_optional_employee),
    sync_service: MetsightsSyncService = Depends(get_metsights_sync_service),
):
    """Pull answers for a specific Metsights category using the strategy engine."""

    result = await sync_service.import_category_from_metsights(
        db,
        assessment_instance_id=assessment_instance_id,
        user_id=current_user.user_id,
        category_key=body.category,
        category_of=body.category_of,
        reload=body.reload,
        employee_ok=_employee_can_admin_assessments(employee),
    )
    await db.commit()
    return success_response(result)


@router.post("/{assessment_instance_id}/metsights/import-answers-batch")
async def import_metsights_questionnaire_answers_batch(
    assessment_instance_id: int,
    body: MetsightsBatchImportRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    employee=Depends(get_optional_employee),
    sync_service: MetsightsSyncService = Depends(get_metsights_sync_service),
):
    """Pull answers for multiple Metsights categories in one request."""

    employee_ok = _employee_can_admin_assessments(employee)
    results: list[dict[str, Any]] = []
    for item in body.categories:
        try:
            row = await sync_service.import_category_from_metsights(
                db,
                assessment_instance_id=assessment_instance_id,
                user_id=current_user.user_id,
                category_key=item.category,
                category_of=item.category_of,
                reload=item.reload,
                employee_ok=employee_ok,
            )
            results.append({"category": item.category, "ok": True, "result": row})
        except AppError as exc:
            results.append(
                {
                    "category": item.category,
                    "ok": False,
                    "error_code": exc.error_code,
                    "message": exc.message,
                }
            )
    await db.commit()
    return success_response({"results": results})


@router.post("/{assessment_instance_id}/metsights/draft-blood-parameters")
async def draft_blood_parameters_from_report(
    assessment_instance_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_optional_user),
    employee=Depends(get_optional_employee),
    assessments_service: AssessmentsService = Depends(get_assessments_service),
):
    """Draft blood-parameter questionnaire answers from the participant's Healthians blood booking."""

    employee_ok = _employee_can_admin_assessments(employee)
    if user is not None:
        user_id = int(user.user_id)
    elif employee_ok:
        instance = await assessments_service.get_instance_by_id(
            db, assessment_instance_id=assessment_instance_id
        )
        if instance is None:
            raise AppError(
                status_code=404,
                error_code="ASSESSMENT_NOT_FOUND",
                message="Assessment does not exist",
            )
        user_id = int(instance.user_id)
    else:
        raise AppError(status_code=401, error_code="AUTH_FAILED", message="Authentication failed")

    result = await assessments_service.draft_blood_parameters_from_report(
        db,
        user_id=user_id,
        assessment_instance_id=assessment_instance_id,
        employee_ok=employee_ok,
        allow_completed=employee_ok,
    )
    await db.commit()
    return success_response(result)


@router.get("/{assessment_instance_id}/status")
async def get_assessment_categories_status(
    assessment_instance_id: int,
    category_of: str = "supershyft",
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    categories_service: AssessmentPackageCategoriesService = Depends(get_assessment_package_categories_service),
):
    """Per-category completion for this assessment instance (same payload shape as the former package-scoped list)."""
    data = await categories_service.list_category_completion_for_assessment_instance(
        db,
        user_id=user.user_id,
        assessment_instance_id=assessment_instance_id,
        category_of=category_of,
    )
    is_sample_collected = await categories_service.resolve_is_sample_collected_for_instance(
        db,
        user_id=user.user_id,
        assessment_instance_id=assessment_instance_id,
    )
    return success_response(data, meta={"is_sample_collected": is_sample_collected})


@router.patch("/{assessment_instance_id}/status")
async def update_assessment_status(
    assessment_instance_id: int,
    payload: AssessmentStatusUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    employee=Depends(get_optional_employee),
    assessments_service: AssessmentsService = Depends(get_assessments_service),
):
    updated = await assessments_service.change_assessment_status_for_user(
        db,
        assessment_instance_id=assessment_instance_id,
        user_id=user.user_id,
        status=payload.status,
        employee_ok=_employee_can_admin_assessments(employee),
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
    )
    await db.commit()

    return success_response(
        {
            "assessment_instance_id": updated.assessment_instance_id,
            "status": updated.status,
            "completed_at": updated.completed_at,
        }
    )


@router.put("/{assessment_id}/metsights-record-id")
async def set_assessment_metsights_record_id(
    assessment_id: int,
    body: MetsightsRecordIdUpdate,
    db: AsyncSession = Depends(get_db),
    current_employee: EmployeeContext = Depends(get_current_employee),
    assessments_service: AssessmentsService = Depends(get_assessments_service),
):
    updated = await assessments_service.set_metsights_record_id(
        db,
        assessment_instance_id=assessment_id,
        data=body,
        current_employee=current_employee,
    )
    await db.commit()
    return success_response(
        {
            "assessment_instance_id": updated.assessment_instance_id,
            "package_id": updated.package_id,
            "package_code": None,
            "package_display_name": None,
            "engagement_id": updated.engagement_id,
            "status": updated.status,
            "metsights_record_id": updated.metsights_record_id,
            "assigned_at": updated.assigned_at,
            "completed_at": updated.completed_at,
        }
    )


@router.post("/{assessment_instance_id}/start-face-scan")
async def start_face_scan(
    assessment_instance_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    aurae_service: AuraeService = Depends(get_aurae_service),
):
    """Obtain (or reuse) the Aurae VIFC face-scan link for this assessment."""

    data = await aurae_service.start_face_scan(
        db,
        assessment_instance_id=assessment_instance_id,
        user_id=user.user_id,
    )
    await db.commit()
    return success_response(data)
