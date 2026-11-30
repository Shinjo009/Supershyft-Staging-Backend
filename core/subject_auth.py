"""Shared JWT subject helpers for user / employee / partner tokens."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

from core.config import settings
from core.security import create_jwt_token

JwtSubjectTyp = Literal["user", "employee", "partner"]

_VALID_TYPS = frozenset({"user", "employee", "partner"})

ONBOARD_STATUS_PURPOSE = "onboard_status"
ONBOARD_STATUS_TOKEN_TTL_MINUTES = 10


def create_access_token(subject_id: int, typ: JwtSubjectTyp) -> str:
    """Issue an access JWT with ``sub`` and ``typ`` claims."""
    if subject_id <= 0:
        raise ValueError("subject_id must be positive")
    if typ not in _VALID_TYPS:
        raise ValueError("Invalid JWT subject typ")
    return create_jwt_token(
        {"sub": str(subject_id), "typ": typ},
        timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
    )


def create_onboard_status_token(
    user_id: int,
    *,
    camp_code: str | None = None,
    engagement_code: str | None = None,
) -> tuple[str, int]:
    """Issue a short-lived JWT for GET /users/onboard/status after OTP verify.

    Returns ``(access_token, expires_in_seconds)``.
    """
    if user_id <= 0:
        raise ValueError("user_id must be positive")
    expires_in = ONBOARD_STATUS_TOKEN_TTL_MINUTES * 60
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "typ": "user",
        "purpose": ONBOARD_STATUS_PURPOSE,
    }
    if camp_code:
        payload["camp_code"] = camp_code
    if engagement_code:
        payload["engagement_code"] = engagement_code
    token = create_jwt_token(payload, timedelta(minutes=ONBOARD_STATUS_TOKEN_TTL_MINUTES))
    return token, expires_in


def parse_subject_id(subject: Any) -> int:
    if subject is None:
        raise ValueError("Missing subject")
    subject_id = int(subject)
    if subject_id <= 0:
        raise ValueError("Invalid subject")
    return subject_id


def jwt_subject_typ(payload: dict[str, Any]) -> JwtSubjectTyp:
    """Return JWT ``typ``. Missing typ is treated as ``user`` for backward compatibility."""
    typ = payload.get("typ")
    if typ is None:
        return "user"
    if typ not in _VALID_TYPS:
        raise ValueError("Invalid JWT subject typ")
    return typ  # type: ignore[return-value]
