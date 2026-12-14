"""Integration tests for POST /users/me/consent."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from modules.auth.schemas import VerifyOtpRequest
from modules.users.models import User
from modules.users.schemas import (
    EmployeeCreateUserRequest,
    EngagementUserOnboardRequest,
    FamilyOnboardStartRequest,
    PrivacyTermsConsentRequest,
    PublicUserOnboardRequest,
    SubProfileCreate,
    VifcQuickStartRequest,
)


def _auth_header(user_id: int) -> dict[str, str]:
    from tests.helpers.auth import user_auth_header

    return user_auth_header(user_id)


@pytest.mark.asyncio
async def test_consent_requires_auth(async_client):
    response = await async_client.post(
        "/users/me/consent",
        json={"privacypolicy_termsandconditions_consent": True},
    )
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_consent_persists_true_and_returns_captured_flag(async_client, test_db_session):
    user = User(
        user_id=4201,
        age=30,
        phone="4201420142",
        status="active",
        first_name="Consent",
        privacypolicy_termsandconditions_consent=None,
    )
    test_db_session.add(user)
    await test_db_session.commit()

    response = await async_client.post(
        "/users/me/consent",
        headers=_auth_header(4201),
        json={"privacypolicy_termsandconditions_consent": True},
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"] == {
        "is_privacypolicy_termsandconditions_consent_captured": True,
    }

    await test_db_session.refresh(user)
    row = (
        await test_db_session.execute(select(User).where(User.user_id == 4201))
    ).scalar_one()
    assert row.privacypolicy_termsandconditions_consent is True

    me = await async_client.get("/users/me", headers=_auth_header(4201))
    assert me.status_code == 200
    assert me.json()["data"]["is_privacypolicy_termsandconditions_consent_captured"] is True


@pytest.mark.asyncio
async def test_consent_rejects_false(async_client, test_db_session):
    user = User(user_id=4202, age=30, phone="4202420242", status="active", first_name="A")
    test_db_session.add(user)
    await test_db_session.commit()

    response = await async_client.post(
        "/users/me/consent",
        headers=_auth_header(4202),
        json={"privacypolicy_termsandconditions_consent": False},
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_consent_rejects_missing_field(async_client, test_db_session):
    user = User(user_id=4203, age=30, phone="4203420342", status="active", first_name="A")
    test_db_session.add(user)
    await test_db_session.commit()

    response = await async_client.post(
        "/users/me/consent",
        headers=_auth_header(4203),
        json={},
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "INVALID_INPUT"


def test_privacy_terms_consent_request_requires_true():
    PrivacyTermsConsentRequest(privacypolicy_termsandconditions_consent=True)
    with pytest.raises(Exception):
        PrivacyTermsConsentRequest(privacypolicy_termsandconditions_consent=False)


def test_legacy_apis_do_not_require_consent_field():
    """Consent was removed from onboard/auth request bodies; only POST /me/consent takes it."""
    assert "privacypolicy_termsandconditions_consent" not in VerifyOtpRequest.model_fields
    assert "privacypolicy_termsandconditions_consent" not in PublicUserOnboardRequest.model_fields
    assert "privacypolicy_termsandconditions_consent" not in EngagementUserOnboardRequest.model_fields
    assert "privacypolicy_termsandconditions_consent" not in FamilyOnboardStartRequest.model_fields
    assert "privacypolicy_termsandconditions_consent" not in VifcQuickStartRequest.model_fields
    assert "privacypolicy_termsandconditions_consent" not in EmployeeCreateUserRequest.model_fields
    assert "privacypolicy_termsandconditions_consent" not in SubProfileCreate.model_fields
