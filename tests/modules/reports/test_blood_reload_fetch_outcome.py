"""JRN-6: get_blood_parameters_for_user reports whether the provider fetch actually ran."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.exceptions import AppError
from modules.reports.service import ReportsService


def _service(monkeypatch, *, provider_side_effect, stored_blob):
    assessments_repo = MagicMock()
    instance = SimpleNamespace(user_id=7, metsights_record_id="rec-1")
    engagement = SimpleNamespace(engagement_id=3, diagnostic_package_id=11)
    assessments_repo.get_instance_for_user_with_engagement = AsyncMock(
        return_value=(instance, None, engagement)
    )
    audit = MagicMock()
    audit.log_event = AsyncMock()
    repo = MagicMock()
    repo.get_individual_report_by_assessment = AsyncMock(return_value=None)
    svc = ReportsService(
        repository=repo,
        assessments_repository=assessments_repo,
        metsights_service=MagicMock(),
        diagnostics_service=MagicMock(),
        audit_service=audit,
    )
    monkeypatch.setattr("modules.reports.service.resolve_diagnostic_package_id", lambda *_a, **_k: 11)
    monkeypatch.setattr(svc, "_get_blood_report_root", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr("modules.reports.service.merged_blood_parameters_blob", lambda _root: stored_blob)
    monkeypatch.setattr(
        "modules.reports.service.has_usable_provider_blood_parameters", lambda blob: bool(blob)
    )
    monkeypatch.setattr(svc, "_fetch_blood_parameters_from_provider", AsyncMock(side_effect=provider_side_effect))
    monkeypatch.setattr(svc, "_persist_provider_blood_data", AsyncMock())
    read = MagicMock()
    read.build_from_canonical_or_legacy_provider = AsyncMock(return_value=["provider"])
    read.build_from_questionnaire_responses = AsyncMock(return_value=["questionnaire"])
    svc._blood_read_service = read
    return svc


async def _call(svc, outcome, *, reload=1):
    return await svc.get_blood_parameters_for_user(
        MagicMock(),
        assessment_id=1,
        user_id=7,
        user_gender="male",
        load_from="provider",
        reload=reload,
        ip_address="",
        user_agent="",
        endpoint="",
        fetch_outcome=outcome,
    )


@pytest.mark.asyncio
async def test_failed_provider_fetch_reports_unavailable_even_with_old_blob(monkeypatch):
    svc = _service(
        monkeypatch,
        provider_side_effect=AppError(404, "BLOOD_PARAMETERS_NOT_FOUND", "not ready"),
        stored_blob={"old": 1},
    )
    outcome: dict = {}
    await _call(svc, outcome)
    assert outcome["provider_fetch"] == "unavailable"


@pytest.mark.asyncio
async def test_successful_provider_fetch_reports_fetched(monkeypatch):
    svc = _service(monkeypatch, provider_side_effect=[{"customer": 1}], stored_blob={"new": 1})
    outcome: dict = {}
    assert await _call(svc, outcome) == ["provider"]
    assert outcome["provider_fetch"] == "fetched"


@pytest.mark.asyncio
async def test_cache_hit_reports_cached(monkeypatch):
    svc = _service(monkeypatch, provider_side_effect=AssertionError("should not fetch"), stored_blob={"old": 1})
    outcome: dict = {}
    await _call(svc, outcome, reload=0)
    assert outcome["provider_fetch"] == "cached"
