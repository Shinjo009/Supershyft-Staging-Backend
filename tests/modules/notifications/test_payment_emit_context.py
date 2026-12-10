"""payments.completed emit context."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.notifications.family_onboard_gift_notify import GIFT_URL
from modules.notifications.payment_emit_context import build_payment_completed_emit_context

_REAL_CARD = "https://bio-ai-reports.supershyft.com/r/Vye9ZhSO26QmoodvboC0YA"


@pytest.mark.asyncio
async def test_payment_completed_context_includes_gift_participant_details(monkeypatch):
    order = SimpleNamespace(
        order_id=1,
        razorpay_order_id="order_test",
        amount_paise=2000,
    )
    booking = SimpleNamespace(
        user_id=20,
        metadata_={"engagement_id": 1112},
    )
    payer = SimpleNamespace(
        user_id=10,
        first_name="Booker",
        last_name="K",
        phone="9000000001",
        email="booker@example.com",
    )
    member = SimpleNamespace(
        user_id=20,
        first_name="Gift",
        last_name="Member",
        phone="9000000002",
        email="gift@example.com",
    )
    participant = SimpleNamespace(booker_relation="child", booker_message="Enjoy!")

    class _Scalars:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

        def first(self):
            return None

    class _FirstNone:
        def first(self):
            return None

    seq = iter([payer, member, _FirstNone(), payer, member, participant])

    async def fake_execute(_stmt):
        value = next(seq, None)
        if hasattr(value, "first"):
            return value
        return _Scalars(value)

    db = MagicMock()
    db.execute = AsyncMock(side_effect=fake_execute)
    db.info = {}

    ctx = await build_payment_completed_emit_context(
        db,
        order=order,
        bookings=[booking],
        payer_user_id=10,
        razorpay_payment_id="pay_test",
    )
    pd = ctx.get("participant_details") or {}
    assert pd.get("booker_name") == "Booker K"
    assert pd.get("recipient_name") == "Gift Member"
    assert pd.get("relationship") == "Child"
    assert pd.get("gift_message") == "Enjoy!"
    # No occasion coupon → generic fallback (admin header {{gift.gift_card_url}})
    assert pd.get("gift_url") == GIFT_URL


@pytest.mark.asyncio
async def test_payment_completed_discount_code_in_payment_block(monkeypatch):
    order = SimpleNamespace(order_id=5, razorpay_order_id="order_x", amount_paise=100)
    booking = SimpleNamespace(user_id=1, metadata_={})

    async def fake_execute(stmt):
        class _R:
            def scalar_one_or_none(self):
                return None

            def first(self):
                return (SimpleNamespace(discount_paise=50), "SUPER99")

        return _R()

    db = MagicMock()
    db.execute = AsyncMock(side_effect=fake_execute)
    db.info = {}

    ctx = await build_payment_completed_emit_context(
        db,
        order=order,
        bookings=[booking],
        payer_user_id=1,
    )
    assert ctx["payment"]["discount_code"] == "SUPER99"


@pytest.mark.asyncio
async def test_payment_completed_superchristmas_uses_bio_gift_card_url(monkeypatch):
    """WA header {{gift.gift_card_url}} must get the bio-ai card, not app.supershyft.com."""
    order = SimpleNamespace(
        order_id=145,
        razorpay_order_id="order_UAHSlsIvOdUrK7",
        amount_paise=149900,
    )
    booking = SimpleNamespace(
        user_id=14738,
        metadata_={"engagement_id": 1372},
    )
    payer = SimpleNamespace(
        user_id=14737,
        first_name="Pratheek",
        last_name="Bedre",
        phone="8762830353",
        email="booker@example.com",
    )
    member = SimpleNamespace(
        user_id=14738,
        first_name="Pratheek",
        last_name="Bedre",
        phone="8762830656",
        email="gift@example.com",
    )
    participant = SimpleNamespace(
        booker_relation="parent",
        booker_message="Because I want you around for every celebration.",
    )

    class _Scalars:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

        def first(self):
            return None

    class _Discount:
        def first(self):
            return (SimpleNamespace(discount_paise=50000), "SUPERCHRISTMAS")

    seq = iter([payer, member, _Discount(), payer, member, participant])

    async def fake_execute(_stmt):
        value = next(seq, None)
        if hasattr(value, "first") and not hasattr(value, "scalar_one_or_none"):
            return value
        if hasattr(value, "scalar_one_or_none"):
            return value
        return _Scalars(value)

    async def fake_resolve(_db, **kwargs):
        assert kwargs.get("discount_code") == "SUPERCHRISTMAS"
        assert int(kwargs.get("engagement_id")) == 1372
        return _REAL_CARD

    monkeypatch.setattr(
        "modules.notifications.family_onboard_gift_notify._resolve_receiver_gift_card_url",
        fake_resolve,
    )

    db = MagicMock()
    db.execute = AsyncMock(side_effect=fake_execute)
    db.info = {}

    ctx = await build_payment_completed_emit_context(
        db,
        order=order,
        bookings=[booking],
        payer_user_id=14737,
        razorpay_payment_id="pay_UAHSyQdbvT3Zs3",
    )
    pd = ctx.get("participant_details") or {}
    assert ctx["payment"]["discount_code"] == "SUPERCHRISTMAS"
    assert pd.get("gift_url") == _REAL_CARD
    assert pd.get("gift_url") != GIFT_URL
    assert pd.get("relationship") == "Parent"
    assert pd.get("gift_message") == "Because I want you around for every celebration."
