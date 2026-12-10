"""Employee discount codes, on a real Postgres.

The staff discount is one promotion ("20% off the check, up to 30 AED, 10 uses
per code per month") that applies only with a staff member's personal code on
the check. These pin what makes it safe at the till:

* a code is typed loosely and matched strictly — trimmed, lowercased;
* the server flow refuses the coupon without a valid code, records whose code it
  was, caps the discount, and clears the code with the coupon;
* a code past its month (completed, discounted checks only) is refused, and
  stops discounting a check it was already on;
* a local-first sale carrying the code re-prices `verified` with the cap, and
  one whose code does not hold re-prices without it — flagged, never silent.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import UnprocessableError
from app.models.branch import Branch
from app.models.device import Device
from app.models.marketing import Promotion
from app.models.pos_order import DiscountSourceEnum
from app.models.product import Product
from app.models.till import Till
from app.models.user import User
from app.services import email_service
from app.services.pos import (
    counter_bundle_service,
    counter_ingest_service,
    employee_code_service,
    pos_order_service,
)

from ._counter_world import World, build_world, device_sale

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]


@pytest.fixture
async def Session():
    engine = create_async_engine(DATABASE_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def alerts(monkeypatch):
    sent: list[dict] = []

    async def fake(**kwargs):
        sent.append(kwargs)

    monkeypatch.setattr(email_service, "send_counter_pricing_mismatch", fake)
    return sent


async def _shop(Session, *, monthly_limit: int | None = 10):
    """A counter world, an employee promotion at its branch, an auto 15% the
    employee coupon must replace, and a staff member holding a code."""
    async with Session() as db:
        world = await build_world(db)
        employee = Promotion(
            name="Employee 20%",
            reward="percentage_off_order",
            reward_value=Decimal("20"),
            trigger="spend",
            trigger_value=Decimal("0"),
            sources=["cashier"],
            coupon_branch_ids=[world.branch_id],
            max_discount_amount=Decimal("30.00"),
            requires_employee_code=True,
            employee_code_monthly_limit=monthly_limit,
        )
        auto = Promotion(
            name="Counter 15%",
            reward="percentage_off_order",
            reward_value=Decimal("15"),
            trigger="spend",
            trigger_value=Decimal("0"),
            sources=["cashier"],
            auto_branch_ids=[world.branch_id],
        )
        staff = User(
            email=f"adar-{uuid.uuid4().hex[:8]}@example.com",
            display_name="Adar Tapsin",
            hashed_password="x",
            is_staff=True,
            is_active=True,
        )
        db.add_all([employee, auto, staff])
        await db.flush()
        code = await employee_code_service.ensure_code(db, staff)
        await db.commit()
        return world, employee.id, staff.id, code


async def _server_check(db, world: World, product_id: uuid.UUID, qty: int = 1):
    branch = await db.get(Branch, world.branch_id)
    cashier = await db.get(User, world.cashier_id)
    till = await db.get(Till, world.till_id)
    order = await pos_order_service.open_order(
        db, branch=branch, user=cashier, till=till
    )
    for _ in range(qty):
        await pos_order_service.add_item(
            db, order=order, user=cashier, product_id=product_id
        )
    return await pos_order_service.get_order(db, order.id)


def _promotion_discounts(order):
    return [
        d
        for d in order.order_discounts
        if d.source == DiscountSourceEnum.PROMOTION.value
    ]


# ─── Codes ────────────────────────────────────────────────────────────────────


async def test_typed_codes_are_trimmed_lowercased_and_unspaced():
    assert employee_code_service.normalise("  Adar977 ") == "adar977"
    assert employee_code_service.normalise("ADAR 977\n") == "adar977"
    assert employee_code_service.normalise(None) == ""


async def test_a_code_starts_with_the_first_name_in_plain_letters():
    assert employee_code_service.first_name("Adar Layling Tapsin") == "adar"
    assert employee_code_service.first_name("  Joséph  ") == "josph"
    assert employee_code_service.first_name(None, "kevin@staff.local") == "kevin"
    assert employee_code_service.first_name("", "") == "staff"


async def test_generated_codes_are_first_name_and_three_digits_and_unique(Session):
    async with Session() as db:
        users = [
            User(
                email=f"m{n}-{uuid.uuid4().hex[:6]}@example.com",
                display_name="Mariam",
                hashed_password="x",
                is_staff=True,
            )
            for n in range(5)
        ]
        db.add_all(users)
        await db.flush()
        codes = [await employee_code_service.ensure_code(db, u) for u in users]
        assert len(set(codes)) == 5
        assert all(employee_code_service.CODE_PATTERN.match(c) for c in codes)
        assert all(
            c.startswith("mariam") and len(c) == len("mariam") + 3 for c in codes
        )
        # Stable once issued.
        assert await employee_code_service.ensure_code(db, users[0]) == codes[0]
        await db.rollback()


# ─── The server flow ──────────────────────────────────────────────────────────


async def test_the_coupon_needs_a_valid_code_and_caps_the_discount(Session):
    world, promo_id, staff_id, code = await _shop(Session)
    async with Session() as db:
        cake = await db.get(Product, world.brownie_id)
        cake.base_price = Decimal("200.00")
        order = await _server_check(db, world, world.brownie_id)
        # The auto 15% applies on its own: 30.00 off 200.
        assert [d.name for d in _promotion_discounts(order)] == ["Counter 15%"]

        for bad in (None, "", "nobody123", code[:-1]):
            with pytest.raises(UnprocessableError):
                await pos_order_service.set_coupon(
                    db, order=order, promotion_id=promo_id, employee_code=bad
                )

        order = await pos_order_service.set_coupon(
            db,
            order=order,
            promotion_id=promo_id,
            employee_code=f"  {code.upper()} ",
        )
        assert order.employee_code_user_id == staff_id
        (discount,) = _promotion_discounts(order)
        assert discount.name == "Employee 20%"
        assert discount.maximum_amount == Decimal("30.00")
        # 20% of 200 is 40; the cap holds it to 30.
        assert discount.amount == Decimal("30.00")
        assert order.total == Decimal("170.00")

        order = await pos_order_service.clear_coupon(db, order=order)
        assert order.employee_code_user_id is None
        assert [d.name for d in _promotion_discounts(order)] == ["Counter 15%"]
        await db.rollback()


async def test_under_the_cap_it_is_a_plain_twenty_percent(Session):
    world, promo_id, _staff, code = await _shop(Session)
    async with Session() as db:
        order = await _server_check(db, world, world.cookie_id, qty=2)
        order = await pos_order_service.set_coupon(
            db, order=order, promotion_id=promo_id, employee_code=code
        )
        (discount,) = _promotion_discounts(order)
        assert discount.amount == Decimal("5.00")  # 20% of 25.00
        assert order.total == Decimal("20.00")
        await db.rollback()


async def test_an_inactive_staff_member_has_no_code(Session):
    world, promo_id, staff_id, code = await _shop(Session)
    async with Session() as db:
        (await db.get(User, staff_id)).is_active = False
        await db.flush()
        order = await _server_check(db, world, world.cookie_id)
        with pytest.raises(UnprocessableError, match="not valid"):
            await pos_order_service.set_coupon(
                db, order=order, promotion_id=promo_id, employee_code=code
            )
        await db.rollback()


async def _close_with_code(Session, world, promo_id, code) -> uuid.UUID:
    async with Session() as db:
        order = await _server_check(db, world, world.cookie_id)
        order = await pos_order_service.set_coupon(
            db, order=order, promotion_id=promo_id, employee_code=code
        )
        cashier = await db.get(User, world.cashier_id)
        till = await db.get(Till, world.till_id)
        await pos_order_service.record_payment(
            db,
            order=order,
            user=cashier,
            payment_method_id=world.card_id,
            amount=order.total,
            till=till,
        )
        await pos_order_service.close_order(db, order=order, user=cashier)
        await db.commit()
        return order.id


async def test_the_monthly_limit_counts_completed_discounted_checks(Session):
    world, promo_id, staff_id, code = await _shop(Session, monthly_limit=2)
    async with Session() as db:
        # An open check holding the code uses nothing yet.
        open_check = await _server_check(db, world, world.cookie_id)
        open_check = await pos_order_service.set_coupon(
            db, order=open_check, promotion_id=promo_id, employee_code=code
        )
        await db.commit()
        open_id = open_check.id

    await _close_with_code(Session, world, promo_id, code)
    async with Session() as db:
        promo = await db.get(Promotion, promo_id)
        branch = await db.get(Branch, world.branch_id)
        checked = await employee_code_service.check(
            db, raw_code=code, promotion=promo, branch=branch
        )
        assert (checked.used_this_month, checked.remaining) == (1, 1)

    await _close_with_code(Session, world, promo_id, code)
    async with Session() as db:
        promo = await db.get(Promotion, promo_id)
        branch = await db.get(Branch, world.branch_id)
        with pytest.raises(UnprocessableError, match="used all 2"):
            await employee_code_service.check(
                db, raw_code=code, promotion=promo, branch=branch
            )
        # The check that was already holding the code loses the discount on
        # its next re-price: the month was spent on other checks.
        open_check = await pos_order_service.get_order(db, open_id)
        open_check = await pos_order_service.recalculate(db, open_check)
        assert [d.name for d in _promotion_discounts(open_check)] == ["Counter 15%"]
        await db.rollback()


# ─── Local-first ──────────────────────────────────────────────────────────────


async def _ingest(Session, world: World, sale):
    async with Session() as db:
        device = await db.get(Device, world.device_id)
        result = await counter_ingest_service.ingest(db, device=device, sale=sale)
        await db.commit()
    return result


async def test_the_bundle_offers_the_coupon_in_employee_mode_with_its_cap(Session):
    world, promo_id, _staff, _code = await _shop(Session)
    async with Session() as db:
        branch = await db.get(Branch, world.branch_id)
        body = counter_bundle_service.body_payload(
            await counter_bundle_service.build_body(db, branch)
        )
    (employee,) = [p for p in body["promotions"] if p["id"] == str(promo_id)]
    assert employee["mode"] == "employee"
    assert employee["max_discount_amount"] == "30.00"
    others = [p for p in body["promotions"] if p["id"] != str(promo_id)]
    assert all(p["max_discount_amount"] is None for p in others)


async def test_a_synced_sale_with_a_code_is_verified_and_attributed(Session, alerts):
    world, promo_id, staff_id, code = await _shop(Session)
    async with Session() as db:
        (await db.get(Product, world.brownie_id)).base_price = Decimal("200.00")
        await db.commit()
    async with Session() as db:
        sale = await device_sale(
            db,
            world,
            lines=[(world.brownie_id, 1)],
            coupon_id=promo_id,
            employee_code=code,
        )
        await db.commit()
    assert sale.totals.promotion_amount == Decimal("30.00")

    result = await _ingest(Session, world, sale)
    assert result.response.pricing_status == "verified", result.response
    assert "unknown_employee_code" not in result.response.flags
    async with Session() as db:
        order = await pos_order_service.get_order(db, sale.id)
        assert order.employee_code_user_id == staff_id
        assert order.total == Decimal("170.00")
    assert alerts == []


async def test_a_synced_sale_with_an_unknown_code_is_flagged(Session, alerts):
    world, promo_id, _staff, _code = await _shop(Session)
    async with Session() as db:
        sale = await device_sale(
            db,
            world,
            lines=[(world.cookie_id, 2)],
            coupon_id=promo_id,
            employee_code="nobody123",
        )
        await db.commit()
    result = await _ingest(Session, world, sale)
    assert "unknown_employee_code" in result.response.flags
    # Re-priced without the coupon (the auto 15% instead): a mismatch.
    assert result.response.pricing_status == "mismatch"
    assert alerts
