"""Notifications HTTP routes."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from common.listing import PageParamsDep, sanitize_list_search
from common.responses import success_response
from core.exceptions import AppError
from db.session import get_db
from modules.employee.dependencies import get_current_employee
from modules.employee.service import EmployeeContext
from modules.engagements.repository import EngagementsRepository
from modules.assessments.dependencies import get_assessment_package_categories_service
from modules.metsights.dependencies import get_metsights_service
from modules.notifications.dependencies import (
    authenticate_notification_endpoint,
    get_notifications_service,
)
from modules.notifications.questionnaire_reminders import dispatch_questionnaire_reminders
from modules.notifications.schemas import (
    BulkDeleteNotificationsRequest,
    CallbackRequest,
    DispatchRequest,
    NotificationServiceCreate,
    NotificationServiceUpdate,
    PrepareReportsRequest,
)
from modules.notifications.bindings_service import NotificationBindingsService
from modules.notifications.binding_schemas import (
    NotificationBindingCreate,
    NotificationBindingUpdate,
    WizardBindingPayload,
)
from modules.notifications.binding_wizard_service import NotificationBindingWizardService
from modules.notifications.whatsapp_template_proxy import WhatsappTemplateProxy
from modules.notifications.service import NotificationsService
from modules.users.dependencies import get_participant_journey_service
from modules.users.participant_journey_service import ParticipantJourneyService
from modules.employee.access_control import ensure_internal_employee


router = APIRouter(prefix="/notifications", tags=["notifications"])


def _service_dict(s, *, can_delete: bool) -> dict:
    return {
        "notification_service_id": s.notification_service_id,
        "service_key": s.service_key,
        "display_name": s.display_name,
        "channel": s.channel,
        "is_active": s.is_active,
        "require_blood_report_url": s.require_blood_report_url,
        "require_bio_ai_report_url": s.require_bio_ai_report_url,
        "require_participant_detail": s.require_participant_detail,
        "require_otp": s.require_otp,
        "require_session_details": s.require_session_details,
        "require_external_link": s.require_external_link,
        "template_name": s.template_name,
        "template_variables": s.template_variables,
        "email_subject": s.email_subject,
        "email_body": s.email_body,
        "email_html": s.email_html,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "can_delete": can_delete,
    }


# ── Authenticated delivery status callback ───────────────────────────────

@router.post("/callback")
async def notification_callback(
    payload: CallbackRequest,
    db: AsyncSession = Depends(get_db),
    svc: NotificationsService = Depends(get_notifications_service),
    auth=Depends(authenticate_notification_endpoint),
):
    result = await svc.callback(db, payload=payload)
    await db.commit()
    return success_response(result)


# ── Authenticated dispatch ────────────────────────────────────────────────

@router.post("/dispatch", status_code=201)
async def dispatch_notification(
    payload: DispatchRequest,
    db: AsyncSession = Depends(get_db),
    svc: NotificationsService = Depends(get_notifications_service),
    auth=Depends(authenticate_notification_endpoint),
):
    # Employee JWT auth returns EmployeeContext (employee_id only). API-key auth
    # returns None. triggered_by_user_id is a FK to users.user_id, so leave unset
    # for admin/API-key sends unless a future auth principal exposes user_id.
    triggered_by = getattr(auth, "user_id", None) if auth is not None else None
    result = await svc.dispatch(db, payload=payload, triggered_by_user_id=triggered_by)
    await db.commit()
    return success_response(result)


@router.post("/prepare-reports")
async def prepare_reports(
    payload: PrepareReportsRequest,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
    journey_service: ParticipantJourneyService = Depends(get_participant_journey_service),
):
    ensure_internal_employee(employee)
    if not payload.require_blood_report_url and not payload.require_bio_ai_report_url:
        raise AppError(
            status_code=400,
            error_code="INVALID_INPUT",
            message="At least one of require_blood_report_url or require_bio_ai_report_url must be true",
        )
    prepare_details = await svc.prepare_reports_for_user(
        db,
        user_id=payload.user_id,
        require_blood_report_url=payload.require_blood_report_url,
        require_bio_ai_report_url=payload.require_bio_ai_report_url,
    )
    await db.commit()
    summary, meta = await journey_service.get_summary(
        db,
        employee=employee,
        user_id=payload.user_id,
        page=1,
        limit=100,
    )
    return success_response(
        {"instances": summary["instances"], "prepare_details": prepare_details},
        meta=meta,
    )


# ── Questionnaire reminders (triggered by external scheduler) ────────────

@router.post("/questionnaire-reminders/dispatch")
async def dispatch_questionnaire_reminders_endpoint(
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    result = await dispatch_questionnaire_reminders(
        db,
        notifications_service=svc,
        engagements_repository=EngagementsRepository(),
        metsights_service=get_metsights_service(),
        categories_service=get_assessment_package_categories_service(),
    )
    await db.commit()
    return success_response(result)


# ── Admin: list notifications ───────────────────────────────────────────

@router.get("")
async def list_notifications(
    page: int = 1,
    limit: int = 20,
    status: str | None = None,
    service_key: str | None = None,
    event_code: str | None = None,
    channel: str | None = None,
    user_id: int | None = None,
    engagement_id: int | None = None,
    dispatched_from: datetime | None = None,
    dispatched_to: datetime | None = None,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    if page < 1 or limit < 1 or limit > 100:
        raise AppError(status_code=400, error_code="INVALID_INPUT", message="Invalid request")
    search = sanitize_list_search(search)
    items, total = await svc.list_notifications(
        db,
        page=page,
        limit=limit,
        status=status,
        service_key=service_key,
        event_code=event_code,
        channel=channel,
        user_id=user_id,
        engagement_id=engagement_id,
        dispatched_from=dispatched_from,
        dispatched_to=dispatched_to,
        search=search,
    )
    return success_response(
        items,
        meta={"page": page, "limit": limit, "total": total},
    )


# ── Admin: notification services CRUD ───────────────────────────────────

@router.get("/services")
async def list_services(
    pagination: PageParamsDep,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    _ = employee
    rows, total = await svc.list_services_with_delete_flags(
        db, page=pagination.page, limit=pagination.limit
    )
    return success_response(
        [_service_dict(s, can_delete=can_delete) for s, can_delete in rows],
        meta={"page": pagination.page, "limit": pagination.limit, "total": total},
    )


@router.get("/services/{notification_service_id}")
async def get_service(
    notification_service_id: int,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    _ = employee
    service = await svc.get_service(
        db, notification_service_id=notification_service_id
    )
    can_delete = await svc.service_can_delete(db, service_key=service.service_key)
    return success_response(_service_dict(service, can_delete=can_delete))


@router.post("/services", status_code=201)
async def create_service(
    payload: NotificationServiceCreate,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    service = await svc.create_service(db, payload=payload)
    await db.commit()
    can_delete = await svc.service_can_delete(db, service_key=service.service_key)
    return success_response(_service_dict(service, can_delete=can_delete))


@router.put("/services/{notification_service_id}")
async def update_service(
    notification_service_id: int,
    payload: NotificationServiceUpdate,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    service = await svc.update_service(
        db, notification_service_id=notification_service_id, payload=payload
    )
    await db.commit()
    can_delete = await svc.service_can_delete(db, service_key=service.service_key)
    return success_response(_service_dict(service, can_delete=can_delete))


@router.delete("/services/{notification_service_id}")
async def delete_service(
    notification_service_id: int,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    result = await svc.delete_service(
        db, notification_service_id=notification_service_id
    )
    await db.commit()
    return success_response(result)


@router.post("/bulk-delete")
async def bulk_delete_notifications(
    payload: BulkDeleteNotificationsRequest,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    result = await svc.delete_notifications(
        db, notification_ids=payload.notification_ids
    )
    await db.commit()
    return success_response(result)


@router.delete("/{notification_id}")
async def delete_notification(
    notification_id: int,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    svc: NotificationsService = Depends(get_notifications_service),
):
    result = await svc.delete_notification(db, notification_id=notification_id)
    await db.commit()
    return success_response(result)


def _bindings_service() -> NotificationBindingsService:
    return NotificationBindingsService()


@router.get("/catalog/events")
async def list_catalog_events(
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingsService = Depends(_bindings_service),
):
    _ = employee
    return success_response([item.model_dump() for item in service.list_catalog_events()])


@router.get("/catalog/events/{event_code}/variable-fields")
async def list_template_variable_fields(
    event_code: str,
    recipient_type: str | None = None,
    employee: EmployeeContext = Depends(get_current_employee),
):
    _ = employee
    from modules.notifications.events_catalog import get_event, variable_groups as event_variable_groups
    from modules.notifications.variable_catalog import (
        variable_field_meta_for_paths,
        variable_fields_for_recipient,
        variable_groups_for_recipient,
    )

    ev = get_event(event_code)
    if ev is None:
        from core.exceptions import AppError

        raise AppError(status_code=404, error_code="NOT_FOUND", message="Unknown event")
    groups = event_variable_groups(event_code)
    fields = variable_fields_for_recipient(groups, recipient_type)
    return success_response(
        {
            "event_code": event_code,
            "recipient_type": (recipient_type or "").strip() or None,
            "variable_groups": variable_groups_for_recipient(groups, recipient_type),
            "variable_fields": fields,
            "variable_field_meta": variable_field_meta_for_paths(fields),
        }
    )


@router.get("/catalog/events/{event_code}/payload-contacts")
async def list_payload_contact_fields(
    event_code: str,
    employee: EmployeeContext = Depends(get_current_employee),
):
    _ = employee
    from modules.notifications.events_catalog import get_event
    from modules.notifications.payload_contact_catalog import payload_contact_fields_for_event

    if get_event(event_code) is None:
        from core.exceptions import AppError

        raise AppError(status_code=404, error_code="NOT_FOUND", message="Unknown event")
    return success_response(payload_contact_fields_for_event(event_code))


@router.get("/catalog/events/{event_code}/emit-conditions")
async def list_emit_condition_fields(
    event_code: str,
    employee: EmployeeContext = Depends(get_current_employee),
):
    _ = employee
    from modules.notifications.events_catalog import get_event
    from modules.notifications.emit_condition import emit_condition_fields_for_event

    if get_event(event_code) is None:
        from core.exceptions import AppError

        raise AppError(status_code=404, error_code="NOT_FOUND", message="Unknown event")
    return success_response(emit_condition_fields_for_event(event_code))


@router.get("/bindings")
async def list_notification_bindings(
    pagination: PageParamsDep,
    event_code: str | None = None,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingsService = Depends(_bindings_service),
):
    _ = employee
    rows, total = await service.list_bindings(
        db,
        event_code=event_code,
        page=pagination.page,
        limit=pagination.limit,
    )
    return success_response(
        [row.model_dump() for row in rows],
        meta={"page": pagination.page, "limit": pagination.limit, "total": total},
    )


@router.get("/bindings/{binding_id}")
async def get_notification_binding(
    binding_id: int,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingsService = Depends(_bindings_service),
):
    _ = employee
    row = await service.get_binding(db, binding_id)
    return success_response(row.model_dump())


@router.post("/bindings", status_code=201)
async def create_notification_binding(
    payload: NotificationBindingCreate,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingsService = Depends(_bindings_service),
):
    _ = employee
    row = await service.create_binding(db, payload)
    await db.commit()
    return success_response(row.model_dump())


@router.put("/bindings/{binding_id}")
async def update_notification_binding(
    binding_id: int,
    payload: NotificationBindingUpdate,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingsService = Depends(_bindings_service),
):
    _ = employee
    row = await service.update_binding(db, binding_id, payload)
    await db.commit()
    return success_response(row.model_dump())


def _wizard_service() -> NotificationBindingWizardService:
    return NotificationBindingWizardService()


def _template_proxy() -> WhatsappTemplateProxy:
    return WhatsappTemplateProxy()


@router.get("/whatsapp-templates")
async def lookup_whatsapp_template(
    name: str,
    employee: EmployeeContext = Depends(get_current_employee),
    proxy: WhatsappTemplateProxy = Depends(_template_proxy),
):
    _ = employee
    result = await proxy.lookup(template_name=name)
    return success_response(result)


@router.post("/bindings/wizard", status_code=201)
async def create_binding_wizard(
    payload: WizardBindingPayload,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingWizardService = Depends(_wizard_service),
):
    _ = employee
    row = await service.create_binding_wizard(db, payload)
    await db.commit()
    return success_response(row.model_dump())


@router.put("/bindings/wizard/{binding_id}")
async def update_binding_wizard(
    binding_id: int,
    payload: WizardBindingPayload,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingWizardService = Depends(_wizard_service),
):
    _ = employee
    row = await service.update_binding_wizard(db, binding_id, payload)
    await db.commit()
    return success_response(row.model_dump())


@router.delete("/bindings/{binding_id}")
async def delete_notification_binding(
    binding_id: int,
    db: AsyncSession = Depends(get_db),
    employee: EmployeeContext = Depends(get_current_employee),
    service: NotificationBindingsService = Depends(_bindings_service),
):
    _ = employee
    await service.delete_binding(db, binding_id)
    await db.commit()
    return success_response({"deleted": True})
