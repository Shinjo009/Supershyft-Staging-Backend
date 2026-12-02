"""Variable catalog coverage for platform emergency events."""

from modules.notifications.events_catalog import get_event
from modules.notifications.variable_catalog import (
    VARIABLE_FIELD_META,
    variable_field_meta_for_paths,
    variable_fields_for_recipient,
)


def test_system_emergency_catalog_is_current_platform():
    ev = get_event("system.emergency")
    assert ev is not None
    assert ev.status == "current"
    assert "emergency" in ev.variable_groups
    assert "departments.ops" in ev.default_recipients
    assert "departments.tech" in ev.default_recipients


def test_auto_booking_failed_has_provider_and_emergency_groups():
    ev = get_event("system.auto_booking_failed")
    assert ev is not None
    assert ev.status == "current"
    assert "provider" in ev.variable_groups
    assert "emergency" in ev.variable_groups


def test_emergency_team_recipient_includes_expected_paths():
    ev = get_event("system.emergency")
    fields = variable_fields_for_recipient(ev.variable_groups, "departments.ops")
    assert "emergency.title" in fields
    assert "emergency.severity" in fields
    assert "error.error_message" in fields
    assert "provider.name" in fields
    assert "participant.user_id" in fields


def test_variable_field_meta_for_emergency_paths():
    paths = ("emergency.title", "emergency.severity", "provider.name", "error.traceback_summary")
    meta = variable_field_meta_for_paths(list(paths))
    assert len(meta) == len(paths)
    for row in meta:
        assert row["path"] in VARIABLE_FIELD_META
        assert row["label"]