"""Unit tests for WhatAPI webhook payload extraction."""

from __future__ import annotations

from modules.notifications.whatapi_webhook_handler import (
    _walk_for_queue_status,
    extract_status_events,
)


def test_walk_finds_queue_id_and_message_status():
    payload = {
        "message": {
            "queue_id": "q-1",
            "message_status": "failed",
            "errors": [{"title": "Template mismatch"}],
        }
    }
    pairs = _walk_for_queue_status(payload)
    assert ("q-1", "failed", "Template mismatch") in pairs


def test_walk_meta_statuses_with_ancestor_queue_id():
    payload = {
        "queue_id": "q-2",
        "entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}],
    }
    pairs = _walk_for_queue_status(payload)
    assert any(q == "q-2" and status == "delivered" for q, status, _ in pairs)


def test_extract_meta_wamid_failed_status():
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [
                                {
                                    "id": "wamid.HBgMOTEwMDAwMDE3MDAwFQIAERgSNjBEREI4MzI0MkJCNEUyRjk3AA==",
                                    "status": "failed",
                                    "recipient_id": "910000017000",
                                    "errors": [{"title": "Message undeliverable"}],
                                }
                            ],
                        }
                    }
                ]
            }
        ],
    }
    events = extract_status_events(payload)
    meta = [e for e in events if e.source == "meta"]
    assert len(meta) == 1
    assert meta[0].wamid.startswith("wamid.")
    assert meta[0].status == "failed"
    assert meta[0].recipient_id == "910000017000"
    assert meta[0].detail == "Message undeliverable"


def test_extract_whatapi_failed_queue_reads_sibling_response_error():
    """Prod camp13 failures nest Meta #132018 under response.error next to message."""
    payload = {
        "message": {
            "queue_id": "162d8ead-34c5-4688-aaad-bba43c65cf87",
            "message_status": "failed",
        },
        "response": {
            "error": {
                "code": 132018,
                "type": "OAuthException",
                "message": "(#132018) There's an issue with the parameters in your template",
                "error_data": {
                    "details": (
                        "Param text cannot have new-line/tab characters "
                        "or more than 4 consecutive spaces"
                    ),
                    "messaging_product": "whatsapp",
                },
            }
        },
        "messaging_channel": "whatsapp",
    }
    events = extract_status_events(payload)
    failed = [e for e in events if e.status == "failed" and e.source == "whatapi"]
    assert len(failed) == 1
    assert failed[0].queue_id == "162d8ead-34c5-4688-aaad-bba43c65cf87"
    assert failed[0].detail is not None
    assert "new-line" in failed[0].detail


def test_walk_ignores_wamid_only_for_queue_walker():
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "statuses": [{"id": "wamid.xxx", "status": "failed"}],
                        }
                    }
                ]
            }
        ]
    }
    assert _walk_for_queue_status(payload) == []
    assert len(extract_status_events(payload)) == 1
