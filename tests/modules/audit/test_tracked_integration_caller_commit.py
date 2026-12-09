"""Regression: successful audit rows must survive caller-commit failures."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.audit import cron_sync_logging
from modules.audit.cron_sync_logging import tracked_integration_call
from modules.audit.repository import AuditRepository


@pytest.mark.asyncio
async def test_update_sync_log_status_refuses_success_to_failed_downgrade():
    captured: dict = {}

    async def fake_execute(query):
        compiled = query.compile()
        captured["sql"] = str(compiled)
        captured["params"] = compiled.params
        return MagicMock()

    db = AsyncMock()
    db.execute = fake_execute
    db.flush = AsyncMock()

    await AuditRepository().update_sync_log_status(
        db,
        sync_log_id=42,
        status="failed",
        error_message="caller commit failed",
    )
    assert "status" in captured["sql"].lower()
    # Guard clause must exclude rows already marked success.
    assert "IS NULL OR integration_sync_logs.status !=" in captured["sql"]
    assert "success" in captured["params"].values()


@pytest.mark.asyncio
async def test_tracked_integration_call_caller_commit_failure_does_not_downgrade_success():
    finalize_calls: list[dict] = []

    async def fake_persist(**_kwargs) -> int:
        return 55

    async def fake_finalize(**kwargs) -> None:
        finalize_calls.append(dict(kwargs))

    async def operation() -> dict[str, bool]:
        return {"ok": True}

    db = AsyncMock()
    db.commit = AsyncMock(side_effect=RuntimeError("caller commit failed"))

    with (
        patch.object(cron_sync_logging, "persist_integration_sync_log_isolated", fake_persist),
        patch.object(cron_sync_logging, "finalize_integration_sync_log_isolated", fake_finalize),
    ):
        with pytest.raises(RuntimeError, match="caller commit failed"):
            await tracked_integration_call(
                db,
                provider="bio_ai_reports",
                api_url="https://bio-ai-reports.example/api/reports/pdf",
                engagement_id=1,
                user_id=2,
                request_payload={"assessment_instance_id": 3},
                operation=operation,
                persist=True,
            )

    assert len(finalize_calls) == 1
    assert finalize_calls[0]["status"] == "success"
    assert finalize_calls[0]["sync_log_id"] == 55
    assert all(call["status"] == "success" for call in finalize_calls)
