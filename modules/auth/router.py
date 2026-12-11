"""Auth HTTP routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from common.responses import success_response
from core.dependencies import get_current_user
from core.network import get_client_ip
from core.rate_limit import auth_otp_rate_limit, limiter, verify_otp_rate_limit
from db.session import get_db
from modules.auth.dependencies import get_auth_service
from modules.auth.schemas import (
    LogoutRequest,
    RefreshTokenRequest,
    ResendOtpRequest,
    SendOtpRequest,
    VerifyOtpRequest,
    build_otp_delivery_response,
)
from modules.auth.service import AuthService
from modules.notifications.delivery_scheduler import get_delivery_scheduler
from modules.notifications.otp_delivery_schedule import schedule_auth_otp_deliveries


router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/send-otp")
@limiter.limit(auth_otp_rate_limit)
async def send_otp(
    payload: SendOtpRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_service: AuthService = Depends(get_auth_service),
):
    session_id, delivery, consent_captured = await auth_service.send_otp(
        db,
        phone=payload.phone,
        email=payload.email,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
    )
    await db.commit()

    if delivery is not None:
        await schedule_auth_otp_deliveries(
            auth_service=auth_service,
            db=db,
            deliveries=[delivery],
            request_phone=str(payload.phone) if payload.phone else None,
            request_email=str(payload.email) if payload.email else None,
            notify_all_channels=payload.phone is not None,
        )
        if not get_delivery_scheduler().defer_enabled:
            await db.commit()

    return success_response(
        build_otp_delivery_response(
            session_id,
            [delivery] if delivery is not None else [],
            is_privacypolicy_termsandconditions_consent_captured=consent_captured,
        )
    )


@router.post("/resend-otp")
@limiter.limit(auth_otp_rate_limit)
async def resend_otp(
    payload: ResendOtpRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_service: AuthService = Depends(get_auth_service),
):
    session_id, deliveries, consent_captured = await auth_service.resend_otp(
        db,
        phone=payload.phone,
        email=payload.email,
        via=payload.via,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
    )
    await db.commit()

    if deliveries:
        await schedule_auth_otp_deliveries(
            auth_service=auth_service,
            db=db,
            deliveries=deliveries,
            request_phone=str(payload.phone) if payload.phone else None,
            request_email=str(payload.email) if payload.email else None,
        )
        if not get_delivery_scheduler().defer_enabled:
            await db.commit()

    return success_response(
        build_otp_delivery_response(
            session_id,
            deliveries,
            is_privacypolicy_termsandconditions_consent_captured=consent_captured,
        )
    )


@router.post("/verify-otp")
@limiter.limit(verify_otp_rate_limit)
async def verify_otp(
    payload: VerifyOtpRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_service: AuthService = Depends(get_auth_service),
):
    user_id, tokens = await auth_service.verify_otp(
        db,
        phone=payload.phone,
        email=payload.email,
        otp=payload.otp,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
        privacypolicy_termsandconditions_consent=payload.privacypolicy_termsandconditions_consent,
    )
    await db.commit()
    return success_response(
        {
            "user_id": user_id,
            "tokens": {
                "access_token": tokens.access_token,
                "refresh_token": tokens.refresh_token,
                "token_type": "bearer",
            },
        }
    )


@router.post("/refresh-token")
async def refresh_token(
    payload: RefreshTokenRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_service: AuthService = Depends(get_auth_service),
):
    tokens = await auth_service.refresh_tokens(
        db,
        refresh_token=payload.refresh_token,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
    )
    await db.commit()
    return success_response(
        {
            "tokens": {
                "access_token": tokens.access_token,
                "refresh_token": tokens.refresh_token,
                "token_type": "bearer",
            }
        }
    )


@router.post("/logout")
async def logout(
    payload: LogoutRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    auth_service: AuthService = Depends(get_auth_service),
):
    await auth_service.logout(
        db,
        refresh_token=payload.refresh_token,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
    )
    await db.commit()
    return success_response({"success": True})


@router.post("/switch/{target_user_id}")
async def switch_account(
    target_user_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    auth_service: AuthService = Depends(get_auth_service),
):
    tokens = await auth_service.switch_account(
        db,
        current_user_id=current_user.user_id,
        target_user_id=target_user_id,
        ip_address=get_client_ip(request),
        user_agent=request.headers.get("User-Agent", "unknown"),
        endpoint=str(request.url.path),
    )
    await db.commit()
    return success_response(
        {
            "tokens": {
                "access_token": tokens.access_token,
                "refresh_token": tokens.refresh_token,
                "token_type": "bearer",
            }
        }
    )
