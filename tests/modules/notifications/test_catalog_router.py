"""Catalog HTTP tests."""

import pytest

from modules.notifications.bindings_service import NotificationBindingsService


def test_catalog_service_lists_catalog_events():
    service = NotificationBindingsService()
    events = service.list_catalog_events()
    assert len(events) == 34
    assert events[0].recipient_payload_hints.get("user")


def test_catalog_includes_recipient_payload_hints():
    service = NotificationBindingsService()
    events = service.list_catalog_events()
    registered = next(e for e in events if e.code == "users.registered")
    assert "user_id" in registered.recipient_payload_hints.get("user", "")


def test_catalog_includes_emergency_event_with_variable_meta():
    service = NotificationBindingsService()
    events = service.list_catalog_events()
    emergency = next(e for e in events if e.code == "system.emergency")
    assert emergency.name == "Emergency alert"
    assert any(m.path == "emergency.title" for m in emergency.variable_field_meta)


def test_catalog_http_event_includes_payload_contact_fields():
    service = NotificationBindingsService()
    events = service.list_catalog_events()
    payments = next(e for e in events if e.code == "payments.completed")
    assert payments.allows_payload_recipient is True
    paths = {f.path for f in payments.payload_contact_fields}
    assert "booker.phone" in paths
