"""The cap and employee-code fields on a promotion: where they are allowed.

A cap reaches the register's engine only through the `employee` mode (see
`counter_pricing`'s docstring), so it is refused anywhere else; and an
employee coupon is a coupon — nobody is there to type a code for an auto one.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.marketing import PromotionCreate

BRANCH = uuid.uuid4()


def _create(**overrides) -> PromotionCreate:
    fields = dict(
        name="Employee 20%",
        reward="percentage_off_order",
        reward_value=Decimal("20"),
        sources=["cashier"],
        coupon_branch_ids=[BRANCH],
        requires_employee_code=True,
        max_discount_amount=Decimal("30"),
        employee_code_monthly_limit=10,
    )
    fields.update(overrides)
    return PromotionCreate(**fields)


def test_the_employee_promotion_is_valid():
    promo = _create()
    assert promo.max_discount_amount == Decimal("30")


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"requires_employee_code": False}, "only supported on an employee"),
        (
            {"requires_employee_code": False, "max_discount_amount": None},
            "monthly limit per code",
        ),
        ({"reward": "fixed_off_order"}, "percentage_off_order"),
        ({"category_ids": [uuid.uuid4()]}, "whole check"),
        (
            {"auto_branch_ids": [BRANCH], "coupon_branch_ids": []},
            "cannot apply automatically",
        ),
        ({"max_discount_amount": Decimal("0")}, "greater than 0"),
        ({"employee_code_monthly_limit": 0}, "greater than or equal to 1"),
    ],
)
def test_misplaced_fields_are_refused(overrides, message):
    with pytest.raises(ValidationError, match=message):
        _create(**overrides)
