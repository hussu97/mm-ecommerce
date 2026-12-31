"""
The loyalty reward where it meets something else: free delivery, the payment
page's wording and the emails.

The counting and the money are proved against a real database in
`tests/integration/test_loyalty_program.py`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models.delivery_settings import DeliverySettings
from app.models.order import DeliveryMethodEnum, OrderStatusEnum
from app.schemas.loyalty import LoyaltyStatus
from app.schemas.order import OrderResponse
from app.services import email_service
from app.services.delivery.delivery_service import DeliveryPrice
from app.services.orders import order_pricing
from app.services.providers import stripe_provider

SETTINGS = DeliverySettings(
    pickup_fee=Decimal("0"),
    low_order_fee=Decimal("15"),
    low_order_threshold=Decimal("35"),
)


async def _price(**discounts) -> tuple[order_pricing.OrderTotals, Decimal]:
    """An AED 80 basket to a zone that is AED 20, free from AED 75."""
    asked: list[Decimal] = []

    async def price(_db, subtotal, **_kwargs):
        asked.append(subtotal)
        return DeliveryPrice(
            zone=None,
            base_fee=Decimal("20"),
            free_applied=subtotal >= 75,
            free_available=True,
            serviceable=True,
            is_dynamic=False,
            free_threshold=Decimal("75"),
        )

    with (
        patch.object(order_pricing.delivery_service, "price", price),
        patch.object(
            order_pricing.pos_order_service,
            "_resolve_tax",
            AsyncMock(return_value=(Decimal("0.05"), "VAT", uuid.uuid4(), True)),
        ),
    ):
        totals = await order_pricing.compute_order_totals(
            AsyncMock(),
            lines=[(None, Decimal("80"))],
            delivery_method=DeliveryMethodEnum.DELIVERY,
            latitude=25,
            longitude=55,
            settings=SETTINGS,
            **discounts,
        )
    return totals, asked[0]


async def test_the_reward_does_not_cost_the_basket_its_free_delivery():
    """Or a flat AED 20 off would come back as a AED 20 delivery fee."""
    totals, basis = await _price(loyalty_discount=Decimal("20"))
    assert basis == Decimal("80")
    assert totals.delivery_fee == 0
    assert totals.total == Decimal("60")
    assert totals.discount_amount == totals.loyalty_discount == Decimal("20")


async def test_a_coupon_is_still_judged_on_what_was_paid():
    totals, basis = await _price(discount_amount=Decimal("20"))
    assert basis == Decimal("60")
    assert totals.delivery_fee == Decimal("20")
    assert totals.loyalty_discount == 0


@pytest.mark.parametrize(
    ("reward", "code", "name"),
    [
        (Decimal("20"), None, "Loyalty reward"),
        (Decimal("0"), "NEW", "Promo: NEW"),
    ],
)
def test_the_payment_page_names_the_discount(reward, code, name):
    order = SimpleNamespace(loyalty_discount_amount=reward, promo_code_used=code)
    assert stripe_provider._discount_name(order) == name


def _order(loyalty: LoyaltyStatus | None, *, locale="en", reward=0.0, **fields):
    now = datetime.now(UTC)
    return OrderResponse(
        **{
            "id": uuid.uuid4(),
            "order_number": "MM-20270101-001",
            "user_id": None,
            "email": "sara@example.com",
            "delivery_method": DeliveryMethodEnum.PICKUP,
            "delivery_fee": 0,
            "subtotal": 50,
            "discount_amount": reward,
            "loyalty_discount_amount": reward,
            "total": 50 - reward,
            "status": OrderStatusEnum.CONFIRMED,
            "promo_code_used": None,
            "shipping_address_snapshot": None,
            "payment_method": "card",
            "payment_provider": "stripe",
            "payment_id": None,
            "vat_rate": 0.05,
            "vat_amount": 1.0,
            "total_excl_vat": 20.0,
            "notes": None,
            "created_at": now,
            "updated_at": now,
            "locale": locale,
            "source": "online",
            "customer_name": "Sara",
            "loyalty": loyalty,
            **fields,
        }
    )


def _status(completed: int, left: int, **fields) -> LoyaltyStatus:
    return LoyaltyStatus(
        orders_required=4,
        reward_amount=20,
        completed=completed,
        orders_left=left,
        **fields,
    )


def _html(order: OrderResponse, template: str) -> str:
    locale = email_service.locale_of(order)
    return email_service._render(
        template,
        order.email,
        locale=locale,
        **email_service._order_context(order, locale=locale),
    )


HAPPY = [
    "order_confirmation.html",
    "order_packed.html",
    "order_out_for_delivery.html",
    "order_delivered.html",
]


@pytest.mark.parametrize("template", HAPPY)
def test_every_happy_email_shows_what_is_done_and_what_is_left(template):
    html = _html(_order(_status(2, 2)), template)
    assert "2 of 4" in html
    assert "2 more orders until your AED 20 reward." in html
    assert "/en/loyalty" in html


def test_the_last_step_and_the_reward_have_their_own_words():
    assert "Your next order gets AED 20 off, automatically." in _html(
        _order(_status(3, 1)), HAPPY[0]
    )
    rewarded = _html(
        _order(_status(4, 4, reward_applied=True, discount_amount=20), reward=20.0),
        HAPPY[0],
    )
    assert "Your reward took AED 20.00 off this order." in rewarded
    assert "Loyalty reward</td>" in rewarded


def test_the_arabic_email_is_arabic():
    html = _html(_order(_status(2, 2), locale="ar"), HAPPY[0])
    assert "2 من 4" in html
    assert "/ar/loyalty" in html
    assert "loyalty progress" not in html


@pytest.mark.parametrize("template", ["order_cancelled.html", "order_undelivered.html"])
def test_bad_news_does_not_talk_about_rewards(template):
    html = _html(_order(_status(2, 2)), template)
    assert "/en/loyalty" not in html


@pytest.mark.parametrize("template", HAPPY)
def test_no_programme_no_block(template):
    assert "/en/loyalty" not in _html(_order(None), template)
