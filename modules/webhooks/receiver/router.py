"""Inbound webhook HTTP routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from common.responses import success_response
from core.exceptions import AppError
from db.session import get_db
from modules.webhooks.dependencies import get_webhooks_receiver_service
from modules.webhooks.receiver.schemas import AuraeWebhookPayload, HealthiansWebhookPayload
from modules.webhooks.receiver.service import WebhooksReceiverService

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


async def _webhook_emergency(source: str, exc: Exception, *, api_path: str) -> None:
    from modules.notifications.emergency import raise_emergency

    await raise_emergency(
        title="Inbound webhook processing failed",
        source=source,
        summary=str(exc),
        severity="high",
        exc=exc,
        api_path=api_path,
        action_needed="Inspect webhook payload and provider sync logs",
    )


@router.post("/healthians")
async def healthians_webhook(
    payload: HealthiansWebhookPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    service: WebhooksReceiverService = Depends(get_webhooks_receiver_service),
):
    api_path = str(request.url.path)
    try:
        result = await service.handle_healthians_webhook(
            db,
            payload=payload,
            api_endpoint_url=api_path,
        )
        await db.commit()
        return success_response(result)
    except AppError:
        raise
    except Exception as exc:
        await db.rollback()
        await _webhook_emergency("webhooks.healthians", exc, api_path=api_path)
        raise


@router.post("/orange-health")
async def orange_health_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    service: WebhooksReceiverService = Depends(get_webhooks_receiver_service),
    x_oh_signature: str | None = Header(None, alias="x-oh-signature"),
    x_oh_event_id: str | None = Header(None, alias="x-oh-event-id"),
):
    api_path = str(request.url.path)
    raw_body = await request.body()
    try:
        result = await service.handle_orange_health_webhook(
            db,
            raw_body=raw_body,
            api_endpoint_url=api_path,
            signature=x_oh_signature,
            x_oh_event_id=x_oh_event_id,
        )
        await db.commit()
        return success_response(result)
    except AppError:
        raise
    except Exception as exc:
        await db.rollback()
        await _webhook_emergency("webhooks.orange_health", exc, api_path=api_path)
        raise


@router.post("/redcliffe")
async def redcliffe_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    service: WebhooksReceiverService = Depends(get_webhooks_receiver_service),
):
    api_path = str(request.url.path)
    raw_body = await request.body()
    try:
        result = await service.handle_redcliffe_webhook(
            db,
            raw_body=raw_body,
            api_endpoint_url=api_path,
            request_headers=dict(request.headers),
        )
        await db.commit()
        return success_response(result)
    except AppError:
        raise
    except Exception as exc:
        await db.rollback()
        await _webhook_emergency("webhooks.redcliffe", exc, api_path=api_path)
        raise


@router.post("/aurae")
async def aurae_webhook(
    payload: AuraeWebhookPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
    service: WebhooksReceiverService = Depends(get_webhooks_receiver_service),
    x_api_key: str | None = Header(None, alias="x-api-key"),
):
    api_path = str(request.url.path)
    try:
        result = await service.handle_aurae_webhook(
            db,
            payload=payload,
            api_endpoint_url=api_path,
            api_key=x_api_key,
        )
        await db.commit()
        return success_response(result)
    except AppError:
        raise
    except Exception as exc:
        await db.rollback()
        await _webhook_emergency("webhooks.aurae", exc, api_path=api_path)
        raise