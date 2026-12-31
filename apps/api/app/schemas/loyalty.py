from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class LoyaltyProgramResponse(BaseModel):
    """The programme as the storefront advertises it. Public."""

    model_config = ConfigDict(from_attributes=True)

    #: The reward lands on every Nth order.
    orders_required: int
    #: AED off the goods on that order.
    reward_amount: float
    #: The first day (UAE) whose orders count.
    starts_on: date


class LoyaltySettingsResponse(LoyaltyProgramResponse):
    """The same terms with the switch, for the console."""

    is_active: bool


class LoyaltySettingsUpdate(BaseModel):
    is_active: bool | None = None
    orders_required: int | None = Field(default=None, ge=2, le=50)
    reward_amount: Decimal | None = Field(
        default=None, gt=0, le=1000, max_digits=10, decimal_places=2
    )
    starts_on: date | None = None


class LoyaltyStatus(BaseModel):
    """
    Where one customer stands, counting one particular order.

    On a basket the order is the one they are about to place; on a placed order
    it is that order. Everything is worked out server-side so the basket, the
    checkout, the confirmation and the emails cannot count differently.
    """

    orders_required: int
    reward_amount: float
    #: Steps filled in this round once the order counts: 0 to `orders_required`.
    completed: int
    #: How many more orders until the discounted one. 1 means the very next.
    orders_left: int
    #: This order carries the reward.
    reward_applied: bool = False
    #: The reward is earned but not on this order, because a promo code is.
    #: It waits for the next one.
    reward_saved: bool = False
    #: What the reward takes off this order, in AED. Capped at the goods.
    discount_amount: float = 0.0


class LoyaltyStatusRequest(BaseModel):
    """What the basket knows about who is shopping."""

    #: Omitted where the browser holds no number; a signed-in customer's own is
    #: then used.
    phone: str | None = Field(default=None, max_length=40)
    order_subtotal: Decimal = Field(default=Decimal("0"), ge=0)
    #: A promo code is on the basket, so a reward would wait.
    promo_applied: bool = False


class CustomerLoyalty(BaseModel):
    """One row of the customer directory's loyalty columns."""

    orders_required: int
    completed: int
    #: 1 means their next website order takes the reward.
    orders_left: int
    #: Orders that took the reward, newest first.
    reward_order_numbers: list[str] = []
