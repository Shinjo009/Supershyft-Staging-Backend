"""Tests for consultation confirmed notification on portal confirm."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock

import pytest

from modules.diagnostics.models import DiagnosticPackage
from modules.engagements.enums import ConsultationMode
from modules.engagements.models import Engagement, EngagementParticipant, OnboardingAssistantAssignment
from modules.experts.models import ConsultationBooking, Expert
from modules.experts.repository import (
    ExpertAvailabilityOverrideRepository,
    ExpertAvailabilityRepository,
    ExpertsRepository,
)
from modules.experts.schemas import ConsultationConfirmRequest
from modules.experts.service import ExpertAvailabilityService
from modules.partners.models import Partner
from modules.users.models import User


@pytest.mark.asyncio
async def test_confirm_consultation_triggers_confirmed_notify(test_db_session, monkeypatch):
    existing_diag = await test_db_session.get(DiagnosticPackage, 1)
    if existing_diag is None:
        test_db_session.add(
            DiagnosticPackage(
                diagnostic_package_id=1,
                reference_id="REF1",
                package_name="Diag Package",
                diagnostic_provider="test_provider",
                status="active",
                bookings_count=0,
            )
        )

    participant_user_id = 78701
    engagement_id = 78701
    participant_id = 78701
    expert_id = 78701
    partner_id = 78701
    book_date = date.today() + timedelta(days=1)

    test_db_session.add(
        User(
            user_id=participant_user_id,
            age=30,
            phone="787010000000",
            first_name="Confirm",
            last_name="User",
            email="confirm@example.com",
            status="active",
        )
    )
    test_db_session.add(
        Partner(
            partner_id=partner_id,
            name="Dr Portal",
            phone="787020000000",
            email="dr-portal@example.com",
            role="expert",
            status="active",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Expert(
            expert_id=expert_id,
            partner_id=partner_id,
            expert_type="doctor",
            specialization="General",
            status="active",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        Engagement(
            engagement_id=engagement_id,
            engagement_name="Confirm Alert",
            engagement_code="CF78701",
            engagement_type=1,
            consultations={"doctor": True},
            consultation_mode=ConsultationMode.online,
            assessment_package_id=1,
            diagnostic_package_id=1,
            city="BLR",
            slot_duration=20,
            start_date=date.today(),
            end_date=date.today() + timedelta(days=7),
            status="running",
        )
    )
    await test_db_session.flush()
    test_db_session.add(
        EngagementParticipant(
            engagement_participant_id=participant_id,
            engagement_id=engagement_id,
            user_id=participant_user_id,
            booked_by_user_id=participant_user_id,
        )
    )
    test_db_session.add(
        ConsultationBooking(
            consultation_id=78701,
            engagement_participant_id=participant_id,
            expert_type="doctor",
            want=True,
            consultation_date=book_date,
            consultation_slot="10:00",
        )
    )
    test_db_session.add(
        OnboardingAssistantAssignment(
            engagement_id=engagement_id,
            partner_id=partner_id,
        )
    )
    await test_db_session.commit()

    notify_mock = AsyncMock()
    monkeypatch.setattr(
        "modules.notifications.consultation_confirmed_notify.notify_participant_on_consultation_confirmed",
        notify_mock,
    )

    service = ExpertAvailabilityService(
        experts_repository=ExpertsRepository(),
        availability_repository=ExpertAvailabilityRepository(),
        override_repository=ExpertAvailabilityOverrideRepository(),
    )
    monkeypatch.setattr(service, "_slot_is_available", AsyncMock(return_value=True))

    payload = ConsultationConfirmRequest(
        user_id=participant_user_id,
        engagement_id=engagement_id,
        expert_type="doctor",
        date=book_date,
        slot="10:00",
        expert_id=expert_id,
    )

    from modules.partners.repository import PartnersRepository

    partner = await PartnersRepository().get_by_id(test_db_session, partner_id)
    result = await service.confirm_consultation_request(
        test_db_session,
        partner=partner,
        payload=payload,
    )

    assert "confirmed" in result["message"].lower()
    notify_mock.assert_awaited_once()
    kwargs = notify_mock.await_args.kwargs
    assert kwargs["participant_user_id"] == participant_user_id
    assert kwargs["expert"].expert_id == expert_id