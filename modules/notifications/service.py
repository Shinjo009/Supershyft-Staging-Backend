"""Notifications service.

Business logic for dispatching and tracking notifications.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.exceptions import AppError
from core.presigned_redaction import redact_presigned_urls_in_text
from modules.audit.cron_sync_logging import (
    finalize_integration_sync_log_isolated,
    persist_integration_sync_log_isolated,
)
from modules.metsights.client import MetsightsClient
from modules.metsights.service import MetsightsService
from modules.notifications.models import Notification, NotificationService
from modules.notifications.repository import NotificationsRepository
from modules.notifications.schemas import (
    CallbackRequest,
    DispatchRequest,
    NotificationServiceCreate,
    NotificationServiceUpdate,
    SessionDetails,
)
from modules.notifications.delivery_scheduler import PendingDeliverJob, get_delivery_scheduler
from modules.notifications.direct_dispatch import DirectNotificationDispatch, get_direct_dispatch
from modules.notifications.dispatch_routing import validate_direct_service_config
from modules.notifications.context_builder import attach_event_template_context
from modules.notifications.engagement_template_meta import (
    load_engagement_template_meta,
    merge_engagement_member_block,
)
from modules.notifications.email_report_attachments import (
    MEMBER_ATTACHMENT_SPECS_KEY,
    build_email_report_attachment_specs,
)
from modules.notifications.report_prepare import prepare_user_report_urls
from modules.reports.bio_ai_report_resolver import resolve_bio_ai_report_url
from modules.reports.blood_booking_reports import (
    get_current_report_root,
    get_participant_for_user_engagement,
    list_archived_diagnostic_download_urls,
    list_archived_diagnostic_report_sources,
    list_archived_diagnostic_urls,
)
from modules.reports.blood_report_archival import (
    is_persistable_blood_report_url,
    trusted_blood_s3_key,
)
from modules.reports.blood_report_resolver import resolve_blood_report_url
from modules.reports.report_download_url import resolve_report_url_for_notification_channel

logger = logging.getLogger(__name__)

_VALID_NOTIFICATION_STATUSES = frozenset({"pending", "sent", "failed"})
_VALID_NOTIFICATION_CHANNELS = frozenset({"email", "whatsapp"})


def _split_contact_name(name: object | None) -> tuple[str | None, str | None]:
    text = str(name or "").strip()
    if not text:
        return None, None
    parts = text.split(None, 1)
    first = parts[0] if parts else None
    last = parts[1] if len(parts) > 1 else None
    return first, last


def _contact_recipient_from_stored(
    contact: dict,
    *,
    partner_by_phone: dict[str, object],
    employee_by_phone: dict[str, object],
) -> dict:
    """Build a list-row recipient from a dispatch_to_contacts contact payload."""
    first_name = str(contact.get("first_name") or "").strip() or None
    last_name = str(contact.get("last_name") or "").strip() or None
    if not first_name and not last_name:
        first_name, last_name = _split_contact_name(contact.get("name"))

    phone = str(contact.get("phone") or "").strip() or None
    email = str(contact.get("email") or "").strip() or None

    if not first_name and not last_name and phone:
        partner = partner_by_phone.get(phone)
        if partner is not None:
            first_name, last_name = _split_contact_name(getattr(partner, "name", None))
        else:
            employee = employee_by_phone.get(phone)
            if employee is not None:
                first_name, last_name = _split_contact_name(getattr(employee, "name", None))

    if not first_name and not last_name:
        # Last-resort label so admin never shows a bare hyphen for real contacts.
        first_name = phone or email

    return {
        "user_id": None,
        "first_name": first_name,
        "last_name": last_name,
        "phone": phone,
        "email": email,
    }


def _resolve_session_details_for_user(
    payload: DispatchRequest,
    user_id: int,
) -> SessionDetails | None:
    if payload.session_details_by_user_id:
        details = payload.session_details_by_user_id.get(user_id)
        if details is not None:
            return details
    if payload.session_details is not None:
        return payload.session_details
    return None


def _parse_status_filter(status: str | None) -> list[str] | None:
    if status is None or not status.strip():
        return None
    parts = [s.strip().lower() for s in status.split(",") if s.strip()]
    if not parts:
        return None
    invalid = [s for s in parts if s not in _VALID_NOTIFICATION_STATUSES]
    if invalid:
        raise AppError(
            status_code=400,
            error_code="INVALID_INPUT",
            message=f"Invalid status filter: {', '.join(invalid)}",
        )
    return parts


class NotificationsService:
    """Notification service layer."""

    def __init__(
        self,
        repository: NotificationsRepository,
        *,
        metsights_service: MetsightsService | None = None,
        direct_dispatch: DirectNotificationDispatch | None = None,
    ) -> None:
        self._repo = repository
        self._metsights_service = metsights_service or MetsightsService(client=MetsightsClient())
        self._direct_dispatch = direct_dispatch or get_direct_dispatch()

    # ── Report preparation ──────────────────────────────────────────────

    async def prepare_reports_for_user(
        self,
        db: AsyncSession,
        *,
        user_id: int,
        require_blood_report_url: bool,
        require_bio_ai_report_url: bool,
    ) -> list[dict]:
        return await prepare_user_report_urls(
            db,
            user_id=user_id,
            require_blood=require_blood_report_url,
            require_bioai=require_bio_ai_report_url,
            metsights_service=self._metsights_service,
        )

    async def _route_and_deliver(
        self,
        db: AsyncSession,
        *,
        svc: NotificationService,
        notification: Notification,
        members: list[dict],
        engagement_id: int | None,
        participant_details: dict | None,
        sync_log_user_id: int | None,
    ) -> dict:
        validate_direct_service_config(svc)
        result = await self._direct_dispatch.deliver_batch(
            svc=svc,
            notification_id=notification.notification_id,
            members=members,
            participant_details=participant_details,
            engagement_id=engagement_id,
            sync_log_user_id=sync_log_user_id,
        )

        update_values: dict = {
            "status": result.status,
            "message": result.message,
            "dispatched_at": datetime.now(timezone.utc),
            "queue_id": result.queue_id,
        }
        if result.completed_at is not None:
            update_values["completed_at"] = result.completed_at

        await self._repo.update_notification(
            db,
            notification_id=notification.notification_id,
            values=update_values,
        )
        return {
            "notification_id": notification.notification_id,
            "status": result.status,
            "message": result.message,
            "queue_id": result.queue_id,
        }

    # ── Dispatch ────────────────────────────────────────────────────────

    async def dispatch(
        self,
        db: AsyncSession,
        *,
        payload: DispatchRequest,
        triggered_by_user_id: int | None = None,
    ) -> dict:
        svc = await self._repo.get_service_by_key(db, service_key=payload.service_key)
        if svc is None or not svc.is_active:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Notification service '{payload.service_key}' not found or inactive",
            )

        users = await self._repo.get_users_by_ids(db, user_ids=payload.user_ids)
        found_ids = {u.user_id for u in users}
        missing_ids = [uid for uid in payload.user_ids if uid not in found_ids]
        if missing_ids:
            raise AppError(
                status_code=404,
                error_code="NOT_FOUND",
                message=f"Users not found: {missing_ids}",
            )

        if svc.require_participant_detail and not payload.participant_details:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="This service requires participant_details but none were provided",
            )

        otp_value = (payload.otp or "").strip()
        if svc.require_otp and not otp_value:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="This service requires otp but none was provided",
            )

        if svc.require_session_details:
            missing_session_details = [
                uid
                for uid in payload.user_ids
                if _resolve_session_details_for_user(payload, uid) is None
            ]
            if missing_session_details:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message=(
                        "This service requires session_details for each user; "
                        f"missing for: {missing_session_details}"
                    ),
                )

        external_link_value = (payload.external_link or "").strip()
        if svc.require_external_link and not external_link_value:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="This service requires external_link but none was provided",
            )

        needs_report = svc.require_blood_report_url or svc.require_bio_ai_report_url

        if payload.assessment_instance_id is not None and len(payload.user_ids) > 1:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="assessment_instance_id is only supported for single-user dispatch",
            )

        members: list[dict] = []
        resolved_assessment_instance_id: int | None = None
        resolved_engagement_id: int | None = payload.engagement_id
        engagement_meta: dict[str, str] | None = None
        if resolved_engagement_id is not None:
            engagement_meta = await load_engagement_template_meta(db, resolved_engagement_id)

        for user in users:
            instance = None
            if payload.assessment_instance_id is not None:
                instance = await self._repo.get_instance_for_user(
                    db,
                    user_id=user.user_id,
                    assessment_instance_id=payload.assessment_instance_id,
                )
                if instance is None:
                    raise AppError(
                        status_code=400,
                        error_code="INVALID_INPUT",
                        message=(
                            f"Assessment instance {payload.assessment_instance_id} "
                            f"not found for user_id={user.user_id}"
                        ),
                    )
            elif payload.engagement_id is not None:
                instance = await self._repo.get_metsights_instance_for_user_engagement(
                    db,
                    user_id=user.user_id,
                    engagement_id=payload.engagement_id,
                )
            elif needs_report:
                instance = await self._repo.get_latest_metsights_instance_for_user(
                    db,
                    user_id=user.user_id,
                )

            if instance:
                resolved_assessment_instance_id = (
                    resolved_assessment_instance_id or instance.assessment_instance_id
                )
                if resolved_engagement_id is None and instance.engagement_id is not None:
                    resolved_engagement_id = instance.engagement_id

            member: dict = {
                "first_name": user.first_name or "",
                "last_name": user.last_name or "",
                "phone": user.phone or "",
                "email": user.email or "",
            }
            if engagement_meta:
                member["engagement"] = dict(engagement_meta)

            if needs_report:
                if not instance:
                    raise AppError(
                        status_code=400,
                        error_code="INVALID_INPUT",
                        message=f"No assessment instance found for user_id={user.user_id}",
                    )
                ihr = await self._repo.get_health_report_for_instance(
                    db, assessment_instance_id=instance.assessment_instance_id
                )
                if svc.require_blood_report_url:
                    blood_root = await get_current_report_root(
                        db,
                        user_id=user.user_id,
                        engagement_id=int(instance.engagement_id),
                    )
                    url = (
                        (blood_root.diagnostic_report_url if blood_root else None) or None
                    )
                    if url and not is_persistable_blood_report_url(str(url).strip()):
                        url = None
                    if not (url and str(url).strip()):
                        try:
                            url = await resolve_blood_report_url(
                                db,
                                user_id=user.user_id,
                                engagement_id=int(instance.engagement_id),
                                assessment_instance_id=instance.assessment_instance_id,
                                metsights_record_id=(instance.metsights_record_id or ""),
                                metsights_service=self._metsights_service,
                                existing_ihr=ihr,
                                first_name=user.first_name or "",
                                last_name=user.last_name or "",
                            )
                            # Archival may have written a new S3 key; refresh root.
                            blood_root = await get_current_report_root(
                                db,
                                user_id=user.user_id,
                                engagement_id=int(instance.engagement_id),
                            )
                        except AppError:
                            url = None
                    if not url or not str(url).strip():
                        raise AppError(
                            status_code=400,
                            error_code="INVALID_INPUT",
                            message=f"Blood report URL not available for user_id={user.user_id}",
                        )
                    legacy_blood_url = str(url).strip()
                    # Use the stored key only when it is the S3 copy of this URL; a
                    # stale/mismatched key would deliver a different PDF.
                    blood_key = trusted_blood_s3_key(
                        legacy_blood_url,
                        (
                            getattr(blood_root, "diagnostic_report_s3_key", None)
                            if blood_root is not None
                            else None
                        ),
                    )
                    # Shared member context: presign for WhatsApp/Meta only; email keeps legacy.
                    download_url = resolve_report_url_for_notification_channel(
                        channel=svc.channel,
                        s3_key=blood_key,
                        legacy_url=legacy_blood_url,
                    )
                    if not download_url:
                        raise AppError(
                            status_code=400,
                            error_code="INVALID_INPUT",
                            message=f"Blood report URL not available for user_id={user.user_id}",
                        )
                    member["blood_report_url"] = download_url
                    participant = await get_participant_for_user_engagement(
                        db,
                        user_id=user.user_id,
                        engagement_id=int(instance.engagement_id),
                    )
                    channel_norm = (svc.channel or "").strip().lower()
                    if participant is not None:
                        if channel_norm == "whatsapp":
                            archived_urls = await list_archived_diagnostic_download_urls(
                                db,
                                engagement_participant_id=participant.engagement_participant_id,
                            )
                            if archived_urls:
                                member["blood_report_urls"] = archived_urls
                        elif channel_norm == "email":
                            # Email: legacy URLs start in the member; successful S3
                            # attachments suppress matching URLs at send time.
                            archived_sources = await list_archived_diagnostic_report_sources(
                                db,
                                engagement_participant_id=participant.engagement_participant_id,
                            )
                            if archived_sources:
                                member["blood_report_urls"] = [
                                    source.legacy_url for source in archived_sources
                                ]
                                member["_email_blood_attachment_sources"] = [
                                    (source.s3_key, None, source.legacy_url)
                                    for source in archived_sources
                                ]
                            elif blood_key:
                                member["_email_blood_attachment_sources"] = [
                                    (blood_key, None, legacy_blood_url)
                                ]
                        else:
                            archived_urls = await list_archived_diagnostic_urls(
                                db,
                                engagement_participant_id=participant.engagement_participant_id,
                            )
                            if archived_urls:
                                member["blood_report_urls"] = archived_urls
                    elif channel_norm == "email" and blood_key:
                        member["_email_blood_attachment_sources"] = [
                            (blood_key, None, legacy_blood_url)
                        ]
                if svc.require_bio_ai_report_url:
                    if svc.require_blood_report_url:
                        ihr = await self._repo.get_health_report_for_instance(
                            db, assessment_instance_id=instance.assessment_instance_id
                        )
                    bio_url = (ihr.report_url if ihr else None) or None
                    if not (bio_url and str(bio_url).strip()):
                        type_code = await self._repo.get_assessment_type_code_for_instance(
                            db, assessment_instance_id=instance.assessment_instance_id
                        )
                        if (type_code or "") not in ("1", "2"):
                            raise AppError(
                                status_code=400,
                                error_code="INVALID_INPUT",
                                message=(
                                    f"BioAI reports require MetSights Basic/Pro or a pre-stored report URL; "
                                    f"assessment_instance_id={instance.assessment_instance_id} is type {type_code!r}"
                                ),
                            )
                        try:
                            bio_url = await resolve_bio_ai_report_url(
                                db,
                                user_id=user.user_id,
                                engagement_id=int(instance.engagement_id),
                                assessment_instance_id=instance.assessment_instance_id,
                                metsights_record_id=(instance.metsights_record_id or ""),
                                assessment_type_code=type_code or "",
                                metsights_service=self._metsights_service,
                                existing_ihr=ihr,
                            )
                            # Registration may have written report_s3_key; refresh IHR.
                            ihr = await self._repo.get_health_report_for_instance(
                                db,
                                assessment_instance_id=instance.assessment_instance_id,
                            )
                        except AppError as exc:
                            from modules.bioai_report.pdf_registration import (
                                BIO_AI_REPORTS_RECONCILIATION_REQUIRED,
                            )

                            if exc.error_code == BIO_AI_REPORTS_RECONCILIATION_REQUIRED:
                                logger.warning(
                                    "Bio-AI reconciliation required during notification "
                                    "dispatch user_id=%s engagement_id=%s sync_log_id=%s",
                                    user.user_id,
                                    instance.engagement_id,
                                    (exc.details or {}).get("sync_log_id"),
                                )
                                raise AppError(
                                    status_code=409,
                                    error_code=BIO_AI_REPORTS_RECONCILIATION_REQUIRED,
                                    message=exc.message,
                                    details=exc.details if isinstance(exc.details, dict) else None,
                                ) from exc
                            bio_url = None
                    if not bio_url or not str(bio_url).strip():
                        raise AppError(
                            status_code=400,
                            error_code="INVALID_INPUT",
                            message=f"BioAI report URL not available for user_id={user.user_id}",
                        )
                    legacy_bio_url = str(bio_url).strip()
                    # Use the stored key only when it is the S3 copy of this URL's
                    # slug; a stale/mismatched key would deliver a different PDF.
                    from modules.bioai_report.pdf_registration import (
                        trusted_s3_key_for_existing_report,
                    )

                    bio_key, _ = trusted_s3_key_for_existing_report(
                        report_url=legacy_bio_url,
                        stored_s3_key=(
                            getattr(ihr, "report_s3_key", None) if ihr is not None else None
                        ),
                    )
                    # Shared member context: presign for WhatsApp/Meta only; email keeps legacy.
                    bio_download_url = resolve_report_url_for_notification_channel(
                        channel=svc.channel,
                        s3_key=bio_key,
                        legacy_url=legacy_bio_url,
                    )
                    if not bio_download_url:
                        raise AppError(
                            status_code=400,
                            error_code="INVALID_INPUT",
                            message=f"BioAI report URL not available for user_id={user.user_id}",
                        )
                    member["bio_ai_report_url"] = bio_download_url
                    if (svc.channel or "").strip().lower() == "email":
                        if bio_key:
                            member["_email_bio_ai_attachment_s3_key"] = bio_key
                            member["_email_bio_ai_attachment_legacy_url"] = legacy_bio_url

            # Email-only: attach Blood/Bio-AI PDFs from private S3 when keys exist.
            # Specs hold S3 keys/filenames/legacy URLs (bytes downloaded at SMTP send time).
            if (svc.channel or "").strip().lower() == "email" and (
                svc.require_blood_report_url or svc.require_bio_ai_report_url
            ):
                attachment_specs = build_email_report_attachment_specs(
                    blood_sources=member.pop("_email_blood_attachment_sources", None),
                    bio_ai_s3_key=member.pop("_email_bio_ai_attachment_s3_key", None),
                    bio_ai_legacy_url=member.pop("_email_bio_ai_attachment_legacy_url", None),
                )
                if attachment_specs:
                    member[MEMBER_ATTACHMENT_SPECS_KEY] = attachment_specs

            # Always forward OTP when the caller provided one. `require_otp` only
            # validates presence; gating attach on the flag drops login OTPs when
            # the service row was migrated with require_otp=false.
            if otp_value:
                member["otp"] = otp_value

            session_details = _resolve_session_details_for_user(payload, user.user_id)
            if session_details is not None:
                member["session_details"] = session_details.model_dump(mode="json", exclude_none=True)

            if isinstance(payload.consultation, dict) and payload.consultation:
                member["consultation"] = dict(payload.consultation)

            if svc.require_external_link:
                member["external_link"] = external_link_value

            attach_event_template_context(member, payload.event_template_context)

            members.append(member)

        event_code = (payload.event_code or "").strip() or None
        user_payload: dict = {"user_ids": payload.user_ids}
        if isinstance(payload.dedup_metadata, dict) and payload.dedup_metadata:
            user_payload["_dedup"] = payload.dedup_metadata
        notification = Notification(
            event_code=event_code,
            service_key=svc.service_key,
            status="pending",
            channel=svc.channel,
            user=user_payload,
            engagement_id=resolved_engagement_id,
            assessment_instance_id=resolved_assessment_instance_id,
            message="Notification dispatch initiated",
            triggered_by_user_id=triggered_by_user_id,
        )
        notification = await self._repo.create_notification(db, notification)

        sync_log_user_id = payload.user_ids[0] if len(payload.user_ids) == 1 else None
        return await self._finalize_dispatch(
            db,
            svc=svc,
            notification=notification,
            members=members,
            engagement_id=resolved_engagement_id,
            participant_details=payload.participant_details,
            sync_log_user_id=sync_log_user_id,
        )

    async def dispatch_to_contacts(
        self,
        db: AsyncSession,
        *,
        service_key: str,
        contacts: list[dict],
        otp: str | None = None,
        engagement_id: int | None = None,
        event_code: str | None = None,
        participant_details: dict | None = None,
        session_details: SessionDetails | None = None,
        consultation: dict | None = None,
        event_template_context: dict | None = None,
    ) -> dict:
        """Dispatch a notification to raw contacts (no users table lookup).

        Used for partner/employee OTP and partner-based onboarding alerts.
        Each contact dict may include: first_name, last_name, phone, email.
        """
        if not contacts:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="At least one contact is required",
            )

        svc = await self._repo.get_service_by_key(db, service_key=service_key)
        if svc is None or not svc.is_active:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message=f"Notification service '{service_key}' not found or inactive",
            )

        otp_value = (otp or "").strip()
        if svc.require_otp and not otp_value:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="This service requires otp but none was provided",
            )
        if svc.require_participant_detail and not participant_details:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="This service requires participant_details but none were provided",
            )
        if svc.require_session_details and session_details is None:
            raise AppError(
                status_code=400,
                error_code="INVALID_INPUT",
                message="This service requires session_details but none were provided",
            )

        members: list[dict] = []
        stored_contacts: list[dict] = []
        engagement_meta: dict[str, str] | None = None
        if engagement_id is not None:
            engagement_meta = await load_engagement_template_meta(db, engagement_id)
        _optional_member_keys = (
            "blood_report_url",
            "bio_ai_report_url",
            "face_scan_report_url",
            "external_link",
            "consultation",
            "booking",
        )
        for contact in contacts:
            member: dict = {
                "first_name": str(contact.get("first_name") or ""),
                "last_name": str(contact.get("last_name") or ""),
                "phone": str(contact.get("phone") or ""),
                "email": str(contact.get("email") or ""),
            }
            if otp_value:
                member["otp"] = otp_value
            if participant_details is not None:
                member["participant_details"] = participant_details
            if session_details is not None:
                member["session_details"] = session_details.model_dump(mode="json", exclude_none=True)
            if isinstance(consultation, dict) and consultation:
                member["consultation"] = dict(consultation)
            if engagement_meta is not None:
                member["engagement"] = merge_engagement_member_block(
                    engagement_meta,
                    contact.get("engagement"),
                )
            elif contact.get("engagement") not in (None, ""):
                member["engagement"] = contact["engagement"]
            for key in _optional_member_keys:
                if key in contact and contact.get(key) not in (None, ""):
                    member[key] = contact[key]
            attach_event_template_context(member, event_template_context)
            members.append(member)

            stored: dict = {
                "first_name": member["first_name"] or None,
                "last_name": member["last_name"] or None,
                "phone": member["phone"] or None,
                "email": member["email"] or None,
            }
            name = str(contact.get("name") or "").strip()
            if name:
                stored["name"] = name
            partner_id = contact.get("partner_id")
            if isinstance(partner_id, int):
                stored["partner_id"] = partner_id
            employee_id = contact.get("employee_id")
            if isinstance(employee_id, int):
                stored["employee_id"] = employee_id
            stored_contacts.append(stored)

        stored_event_code = (event_code or "").strip() or None
        notification = Notification(
            event_code=stored_event_code,
            service_key=svc.service_key,
            status="pending",
            channel=svc.channel,
            user={"contacts": stored_contacts},
            engagement_id=engagement_id,
            assessment_instance_id=None,
            message="Notification dispatch initiated",
            triggered_by_user_id=None,
        )
        notification = await self._repo.create_notification(db, notification)

        return await self._finalize_dispatch(
            db,
            svc=svc,
            notification=notification,
            members=members,
            engagement_id=engagement_id,
            participant_details=participant_details,
            sync_log_user_id=None,
        )

    async def _execute_deliver_job(
        self,
        db: AsyncSession,
        job: PendingDeliverJob,
    ) -> None:
        svc = await self._repo.get_service_by_key(db, service_key=job.service_key)
        notification = await self._repo.get_notification_by_id(db, notification_id=job.notification_id)
        if svc is None or notification is None:
            logger.error(
                "Deferred dispatch skipped: notification_id=%s service_key=%s",
                job.notification_id,
                job.service_key,
            )
            return
        try:
            await self._route_and_deliver(
                db,
                svc=svc,
                notification=notification,
                members=job.members,
                engagement_id=job.engagement_id,
                participant_details=job.participant_details,
                sync_log_user_id=job.sync_log_user_id,
            )
        except Exception as exc:
            logger.exception(
                "Deferred dispatch failed: notification_id=%s service_key=%s",
                job.notification_id,
                job.service_key,
            )
            await self._repo.update_notification(
                db,
                notification_id=job.notification_id,
                values={
                    "status": "failed",
                    "message": redact_presigned_urls_in_text(
                        f"Deferred dispatch failed: {exc}"
                    )[:500],
                },
            )

    async def _finalize_dispatch(
        self,
        db: AsyncSession,
        *,
        svc: NotificationService,
        notification: Notification,
        members: list[dict],
        engagement_id: int | None,
        participant_details: dict | None,
        sync_log_user_id: int | None,
    ) -> dict:
        job = PendingDeliverJob(
            notification_id=int(notification.notification_id),
            service_key=str(svc.service_key),
            members=members,
            engagement_id=engagement_id,
            participant_details=participant_details,
            sync_log_user_id=sync_log_user_id,
        )
        scheduler = get_delivery_scheduler()

        async def _run(session: AsyncSession) -> None:
            await self._execute_deliver_job(session, job)

        if scheduler.defer_enabled:
            await scheduler.invoke(_run, db=db)
            return {
                "notification_id": notification.notification_id,
                "status": "pending",
                "message": "Notification dispatch initiated",
            }

        return await self._route_and_deliver(
            db,
            svc=svc,
            notification=notification,
            members=members,
            engagement_id=engagement_id,
            participant_details=participant_details,
            sync_log_user_id=sync_log_user_id,
        )

    # ── Callback ────────────────────────────────────────────────────────

    async def callback(self, db: AsyncSession, *, payload: CallbackRequest) -> dict:
        notification = await self._repo.get_notification_by_id(
            db, notification_id=payload.notification_id
        )
        if notification is None:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Notification not found"
            )

        if notification.status not in ("pending", "failed"):
            raise AppError(
                status_code=400,
                error_code="INVALID_STATE",
                message=f"Cannot update notification with status '{notification.status}'",
            )

        values: dict = {
            "status": payload.status,
            "message": payload.message or notification.message,
        }
        if payload.status == "sent":
            values["completed_at"] = datetime.now(timezone.utc)

        await self._repo.update_notification(
            db, notification_id=payload.notification_id, values=values
        )

        return {"notification_id": payload.notification_id, "status": payload.status}

    # ── Admin list ──────────────────────────────────────────────────────

    @staticmethod
    def _notification_base_dict(n: Notification) -> dict:
        return {
            "notification_id": n.notification_id,
            "event_code": n.event_code,
            "service_key": n.service_key,
            "status": n.status,
            "channel": n.channel,
            "user": n.user,
            "engagement_id": n.engagement_id,
            "assessment_instance_id": n.assessment_instance_id,
            "message": n.message,
            "queue_id": n.queue_id,
            "whatsapp_message_id": n.whatsapp_message_id,
            "triggered_by_user_id": n.triggered_by_user_id,
            "dispatched_at": n.dispatched_at.isoformat() if n.dispatched_at else None,
            "completed_at": n.completed_at.isoformat() if n.completed_at else None,
        }

    async def _enrich_notification_list_items(
        self, db: AsyncSession, items: list[Notification]
    ) -> list[dict]:
        if not items:
            return []

        service_keys: set[str] = set()
        engagement_ids: set[int] = set()
        user_ids: set[int] = set()
        contact_phones: set[str] = set()

        for n in items:
            service_keys.add(n.service_key)
            if n.engagement_id is not None:
                engagement_ids.add(n.engagement_id)
            if n.triggered_by_user_id is not None:
                user_ids.add(n.triggered_by_user_id)
            raw_user = n.user if isinstance(n.user, dict) else {}
            for uid in raw_user.get("user_ids") or []:
                if isinstance(uid, int):
                    user_ids.add(uid)
            for contact in raw_user.get("contacts") or []:
                if not isinstance(contact, dict):
                    continue
                phone = str(contact.get("phone") or "").strip()
                has_name = bool(
                    str(contact.get("first_name") or "").strip()
                    or str(contact.get("last_name") or "").strip()
                    or str(contact.get("name") or "").strip()
                )
                if phone and not has_name:
                    contact_phones.add(phone)

        services = await self._repo.get_services_by_keys(db, service_keys=list(service_keys))
        service_by_key = {s.service_key: s for s in services}

        engagements = await self._repo.get_engagements_by_ids(
            db, engagement_ids=list(engagement_ids)
        )
        engagement_by_id = {e.engagement_id: e for e in engagements}

        users = await self._repo.get_users_by_ids(db, user_ids=list(user_ids))
        user_by_id = {u.user_id: u for u in users}

        partners = await self._repo.get_partners_by_phones(db, phones=list(contact_phones))
        partner_by_phone = {
            str(p.phone).strip(): p for p in partners if getattr(p, "phone", None)
        }
        employees = await self._repo.get_employees_by_phones(db, phones=list(contact_phones))
        employee_by_phone = {
            str(e.phone).strip(): e for e in employees if getattr(e, "phone", None)
        }

        from modules.notifications.events_catalog import get_event

        enriched: list[dict] = []
        for n in items:
            row = self._notification_base_dict(n)
            svc = service_by_key.get(n.service_key)
            row["service_display_name"] = svc.display_name if svc else n.service_key
            ev = get_event(n.event_code) if n.event_code else None
            row["event_display_name"] = ev.name if ev else None

            raw_user = n.user if isinstance(n.user, dict) else {}
            recipient_ids = [
                uid for uid in (raw_user.get("user_ids") or []) if isinstance(uid, int)
            ]
            recipients: list[dict] = []
            for uid in recipient_ids:
                u = user_by_id.get(uid)
                recipients.append(
                    {
                        "user_id": uid,
                        "first_name": u.first_name if u else None,
                        "last_name": u.last_name if u else None,
                    }
                )
            for contact in raw_user.get("contacts") or []:
                if not isinstance(contact, dict):
                    continue
                recipients.append(
                    _contact_recipient_from_stored(
                        contact,
                        partner_by_phone=partner_by_phone,
                        employee_by_phone=employee_by_phone,
                    )
                )
            row["recipients"] = recipients

            engagement = (
                engagement_by_id.get(n.engagement_id) if n.engagement_id is not None else None
            )
            row["engagement_name"] = engagement.engagement_name if engagement else None
            row["engagement_code"] = engagement.engagement_code if engagement else None

            enriched.append(row)
        return enriched

    async def list_notifications(
        self,
        db: AsyncSession,
        *,
        page: int,
        limit: int,
        status: str | None = None,
        service_key: str | None = None,
        event_code: str | None = None,
        channel: str | None = None,
        user_id: int | None = None,
        engagement_id: int | None = None,
        dispatched_from: datetime | None = None,
        dispatched_to: datetime | None = None,
        search: str | None = None,
    ) -> tuple[list[dict], int]:
        statuses = _parse_status_filter(status)
        if channel is not None and channel.strip():
            channel = channel.strip().lower()
            if channel not in _VALID_NOTIFICATION_CHANNELS:
                raise AppError(
                    status_code=400,
                    error_code="INVALID_INPUT",
                    message=f"Invalid channel filter: {channel}",
                )
        else:
            channel = None

        normalized_event = (event_code or "").strip() or None
        normalized_search = (search or "").strip() or None

        filter_kwargs = {
            "statuses": statuses,
            "service_key": service_key,
            "event_code": normalized_event,
            "channel": channel,
            "user_id": user_id,
            "engagement_id": engagement_id,
            "dispatched_from": dispatched_from,
            "dispatched_to": dispatched_to,
            "search": normalized_search,
        }
        items = await self._repo.list_notifications(db, page=page, limit=limit, **filter_kwargs)
        total = await self._repo.count_notifications(db, **filter_kwargs)
        return await self._enrich_notification_list_items(db, items), total

    # ── Service CRUD ────────────────────────────────────────────────────

    async def list_services(
        self,
        db: AsyncSession,
        *,
        page: int | None = None,
        limit: int | None = None,
    ) -> list[NotificationService]:
        return await self._repo.list_services(db, page=page, limit=limit)

    async def _blocked_service_keys(self, db: AsyncSession) -> set[str]:
        return await self._repo.list_service_keys_used_in_event_bindings(db)

    async def service_can_delete(self, db: AsyncSession, *, service_key: str) -> bool:
        blocked = await self._blocked_service_keys(db)
        return service_key not in blocked

    async def get_service(
        self, db: AsyncSession, *, notification_service_id: int
    ) -> NotificationService:
        svc = await self._repo.get_service_by_id(
            db, notification_service_id=notification_service_id
        )
        if svc is None:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Service not found"
            )
        return svc

    async def list_services_with_delete_flags(
        self,
        db: AsyncSession,
        *,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[tuple[NotificationService, bool]], int]:
        total = await self._repo.count_services(db)
        services = await self._repo.list_services(db, page=page, limit=limit)
        blocked = await self._blocked_service_keys(db)
        return [(svc, svc.service_key not in blocked) for svc in services], total

    async def create_service(
        self, db: AsyncSession, *, payload: NotificationServiceCreate
    ) -> NotificationService:
        existing = await self._repo.get_service_by_key(db, service_key=payload.service_key)
        if existing is not None:
            raise AppError(
                status_code=409,
                error_code="CONFLICT",
                message=f"Service key '{payload.service_key}' already exists",
            )
        svc = NotificationService(
            service_key=payload.service_key,
            display_name=payload.display_name,
            channel=payload.channel,
            is_active=payload.is_active,
            require_blood_report_url=payload.require_blood_report_url,
            require_bio_ai_report_url=payload.require_bio_ai_report_url,
            require_participant_detail=payload.require_participant_detail,
            require_otp=payload.require_otp,
            require_session_details=payload.require_session_details,
            require_external_link=payload.require_external_link,
            template_name=payload.template_name,
            template_variables=payload.template_variables,
            email_subject=payload.email_subject,
            email_body=payload.email_body,
            email_html=payload.email_html,
        )
        return await self._repo.create_service(db, svc)

    async def update_service(
        self,
        db: AsyncSession,
        *,
        notification_service_id: int,
        payload: NotificationServiceUpdate,
    ) -> NotificationService:
        svc = await self._repo.get_service_by_id(
            db, notification_service_id=notification_service_id
        )
        if svc is None:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Service not found"
            )
        if payload.display_name is not None:
            svc.display_name = payload.display_name
        if payload.channel is not None:
            svc.channel = payload.channel
        if payload.is_active is not None:
            svc.is_active = payload.is_active
        if payload.require_blood_report_url is not None:
            svc.require_blood_report_url = payload.require_blood_report_url
        if payload.require_bio_ai_report_url is not None:
            svc.require_bio_ai_report_url = payload.require_bio_ai_report_url
        if payload.require_participant_detail is not None:
            svc.require_participant_detail = payload.require_participant_detail
        if payload.require_otp is not None:
            svc.require_otp = payload.require_otp
        if payload.require_session_details is not None:
            svc.require_session_details = payload.require_session_details
        if payload.require_external_link is not None:
            svc.require_external_link = payload.require_external_link
        if payload.template_name is not None:
            svc.template_name = payload.template_name
        if payload.template_variables is not None:
            svc.template_variables = payload.template_variables
        if payload.email_subject is not None:
            svc.email_subject = payload.email_subject
        if payload.email_body is not None:
            svc.email_body = payload.email_body
        if payload.email_html is not None:
            svc.email_html = payload.email_html
        return await self._repo.update_service(db, svc)

    async def delete_notification(
        self, db: AsyncSession, *, notification_id: int
    ) -> dict:
        notification = await self._repo.get_notification_by_id(
            db, notification_id=notification_id
        )
        if notification is None:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Notification not found"
            )
        deleted = await self._repo.delete_notification(db, notification_id=notification_id)
        if deleted < 1:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Notification not found"
            )
        return {"notification_id": notification_id, "deleted": True}

    async def delete_notifications(
        self, db: AsyncSession, *, notification_ids: list[int]
    ) -> dict:
        unique_ids = list(dict.fromkeys(notification_ids))
        deleted_ids = await self._repo.delete_notifications(
            db, notification_ids=unique_ids
        )
        deleted_set = set(deleted_ids)
        not_found_ids = [nid for nid in unique_ids if nid not in deleted_set]
        return {
            "deleted_ids": deleted_ids,
            "deleted_count": len(deleted_ids),
            "not_found_ids": not_found_ids,
        }

    async def delete_service(
        self, db: AsyncSession, *, notification_service_id: int
    ) -> dict:
        svc = await self._repo.get_service_by_id(
            db, notification_service_id=notification_service_id
        )
        if svc is None:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Service not found"
            )
        binding_keys = await self._repo.list_service_keys_used_in_event_bindings(db)
        if svc.service_key in binding_keys:
            raise AppError(
                status_code=409,
                error_code="CONFLICT",
                message="Cannot delete a service that is used in notification events.",
            )
        if svc.service_key in await self._repo.list_service_keys_with_notification_logs(db):
            # Its send logs are the audit trail and the dedup history: deleting them let a
            # re-created service with the same key send everything again. Keep both and
            # deactivate the service (inactive services are never dispatched).
            svc.is_active = False
            await db.flush()
            return {
                "notification_service_id": notification_service_id,
                "deleted": False,
                "deactivated": True,
            }
        deleted = await self._repo.delete_service(
            db, notification_service_id=notification_service_id
        )
        if deleted < 1:
            raise AppError(
                status_code=404, error_code="NOT_FOUND", message="Service not found"
            )
        return {"notification_service_id": notification_service_id, "deleted": True}
