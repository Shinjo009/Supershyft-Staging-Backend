"""Tests for POST /webhooks/redcliffe."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from core.config import settings
from tests.modules.engagements.test_blood_booking_id_validation import (
    _seed_engagement,
    _seed_participant,
)

_AUTH_HEADER = "Authorization"
_AUTH_VALUE = "redcliffe-webhook-test-secret"
_BOOKING_ID = "18919204"


def _sample_payload(
    *,
    webhook_type: str = "phlebo_started_journey",
    booking_id: int | str = _BOOKING_ID,
    client_refid: str | None = None,
) -> dict:
    return {
        "data": {
            "booking_id": booking_id,
            "type": "status_updated",
            "client_refid": client_refid,
            "data": {
                "payment_status": "credit",
                "paid_amount": 2190.0,
                "booking_status": "5",
            },
        },
        "webhook_type": webhook_type,
    }


def _configure_webhook_auth(monkeypatch, *, header: str = _AUTH_HEADER, value: str = _AUTH_VALUE) -> None:
    monkeypatch.setattr(settings, "REDCLIFFE_WEBHOOK_AUTH_HEADER", header)
    monkeypatch.setattr(settings, "REDCLIFFE_WEBHOOK_AUTH_VALUE", value)


async def _post_redcliffe_webhook(async_client, payload: dict, *, extra_headers: dict | None = None):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"content-type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    return await async_client.post("/webhooks/redcliffe", content=body, headers=headers)


@pytest.mark.asyncio
async def test_valid_payload_creates_integration_sync_log(async_client, test_db_session):
    payload = _sample_payload()
    response = await _post_redcliffe_webhook(async_client, payload)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["received"] is True
    assert data["webhook_type"] == "phlebo_started_journey"
    sync_log_id = data["sync_log_id"]

    row = (
        await test_db_session.execute(
            text(
                "SELECT provider, status, api_endpoint_url, request_payload, response_payload "
                "FROM integration_sync_logs WHERE sync_log_id = :sync_log_id"
            ),
            {"sync_log_id": sync_log_id},
        )
    ).mappings().one()

    assert row["provider"] == "redcliffe"
    assert row["status"] in (2, "success")
    assert row["api_endpoint_url"] == "/webhooks/redcliffe"
    req = row["request_payload"]
    assert req["direction"] == "inbound"
    assert req["api_name"] == "redcliffe_inbound_webhook"
    assert req["webhook_type"] == "phlebo_started_journey"
    assert req["body"]["webhook_type"] == "phlebo_started_journey"
    resp = row["response_payload"]
    assert resp["handler_result"]["received"] is True


@pytest.mark.asyncio
async def test_unknown_webhook_type_still_logs(async_client):
    payload = _sample_payload(webhook_type="future_redcliffe_event")
    response = await _post_redcliffe_webhook(async_client, payload)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["webhook_type"] == "future_redcliffe_event"


@pytest.mark.asyncio
async def test_invalid_json_returns_400(async_client):
    response = await async_client.post(
        "/webhooks/redcliffe",
        content=b"{not-json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error_code"] == "INVALID_PAYLOAD"


@pytest.mark.asyncio
async def test_enriches_engagement_and_user_from_pbb(async_client, test_db_session):
    engagement_id = 8803
    ep_id = 88031
    user_id = 88032

    await _seed_engagement(test_db_session, engagement_id, "RCL8803")
    await _seed_participant(test_db_session, ep_id=ep_id, engagement_id=engagement_id, user_id=user_id)
    await test_db_session.execute(
        text(
            "INSERT INTO participant_blood_bookings "
            "(id, engagement_participant_id, relation, status, booking_id, diagnostic_provider) "
            "VALUES (880311, :ep, 'primary', 1, :bid, 'redcliffe') "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"ep": ep_id, "bid": _BOOKING_ID},
    )
    await test_db_session.commit()

    response = await _post_redcliffe_webhook(async_client, _sample_payload())
    assert response.status_code == 200, response.text
    sync_log_id = response.json()["data"]["sync_log_id"]

    row = (
        await test_db_session.execute(
            text(
                "SELECT engagement_id, user_id FROM integration_sync_logs "
                "WHERE sync_log_id = :sync_log_id"
            ),
            {"sync_log_id": sync_log_id},
        )
    ).mappings().one()
    assert row["engagement_id"] == engagement_id
    assert row["user_id"] == user_id


@pytest.mark.asyncio
async def test_resolves_from_reference_data(async_client, test_db_session, monkeypatch):
    _configure_webhook_auth(monkeypatch, header="", value="")
    engagement_id = 8804
    user_id = 88041
    await _seed_engagement(test_db_session, engagement_id, "RCL8804")
    await _seed_participant(test_db_session, ep_id=88042, engagement_id=engagement_id, user_id=user_id)
    await test_db_session.commit()

    payload = _sample_payload(client_refid=f"{engagement_id}:{user_id}")
    response = await _post_redcliffe_webhook(async_client, payload)
    assert response.status_code == 200, response.text
    sync_log_id = response.json()["data"]["sync_log_id"]

    row = (
        await test_db_session.execute(
            text("SELECT user_id FROM integration_sync_logs WHERE sync_log_id = :id"),
            {"id": sync_log_id},
        )
    ).mappings().one()
    assert row["user_id"] == user_id


@pytest.mark.asyncio
async def test_auth_required_when_configured(async_client, test_db_session, monkeypatch):
    _configure_webhook_auth(monkeypatch)
    before = (
        await test_db_session.execute(
            text("SELECT COUNT(*) AS n FROM integration_sync_logs WHERE provider = 'redcliffe'")
        )
    ).scalar_one()

    response = await _post_redcliffe_webhook(async_client, _sample_payload())
    assert response.status_code == 401, response.text
    assert response.json()["error_code"] == "AUTH_FAILED"

    after = (
        await test_db_session.execute(
            text("SELECT COUNT(*) AS n FROM integration_sync_logs WHERE provider = 'redcliffe'")
        )
    ).scalar_one()
    assert after == before


@pytest.mark.asyncio
async def test_auth_succeeds_with_matching_header(async_client, monkeypatch):
    _configure_webhook_auth(monkeypatch)
    response = await _post_redcliffe_webhook(
        async_client,
        _sample_payload(),
        extra_headers={_AUTH_HEADER: _AUTH_VALUE},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["received"] is True