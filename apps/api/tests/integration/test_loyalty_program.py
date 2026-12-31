"""
The loyalty programme, end to end against a real Postgres.

Progress is a count over `orders`, the reward is a figure inside
`discount_amount`, and two checkouts at once are settled by an advisory lock.
A mocked session can answer none of those, so everything here runs the real
`preview_order` / `create_order` on a real basket. SKIPs unless
`TEST_DATABASE_URL` is set.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import ConflictError
from app.models import Branch, Order, Product
from app.models.base import utcnow
from app.models.cart import Cart, CartItem
from app.models.inventory import Warehouse
from app.models.order import DeliveryMethodEnum, OrderItem, OrderStatusEnum
from app.models.promo_code import DiscountTypeEnum, PromoCode
from app.schemas.order import OrderCreate
from app.schemas.order_preview import OrderPreviewRequest
from app.services.orders import loyalty_service, order_lifecycle, order_service

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]

TAG = uuid.uuid4().hex[:10]
EMAIL = f"loyal-{TAG}@example.com"
PHONE = "+971501112233"
OTHER_PHONE = "+971502223344"
CODE = f"LOY{TAG.upper()}"


@pytest.fixture
async def session(monkeypatch):
    # Nothing here is about email; the confirmations a cash order spawns would
    # outlive the test.
    monkeypatch.setattr(order_service, "_dispatch_confirmation_emails", lambda _o: None)
    engine = create_async_engine(DATABASE_URL)
    yield async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    await engine.dispose()


async def _wipe(db) -> None:
    ids = select(Order.id).where(
        Order.customer_phone.in_((PHONE, OTHER_PHONE)), Order.email == EMAIL
    )
    await db.execute(delete(OrderItem).where(OrderItem.order_id.in_(ids)))
    await db.execute(delete(Order).where(Order.email == EMAIL))


@pytest.fixture
async def shop(session):
    """A pickup shop, a product, a coupon, and the programme at its real terms."""
    async with session() as db:
        branch = Branch(
            name=f"loyal-{uuid.uuid4().hex[:8]}",
            reference=f"ly-{uuid.uuid4().hex[:6]}",
            is_active=True,
            receives_online_orders=True,
        )
        db.add(branch)
        await db.flush()
        db.add(Warehouse(branch_id=branch.id, name="Default", is_default=True))
        product = Product(
            name=f"Loyal brownie {TAG}",
            slug=f"loyal-{uuid.uuid4().hex[:8]}",
            sku=f"LY-{uuid.uuid4().hex[:8]}",
            base_price=Decimal("50.00"),
            is_active=True,
            sales_channels=["web"],
        )
        promo = PromoCode(
            code=CODE,
            discount_type=DiscountTypeEnum.PERCENTAGE,
            discount_value=Decimal("10"),
            current_uses=0,
            is_active=True,
        )
        db.add_all([product, promo])
        settings = await loyalty_service.get_settings(db)
        assert settings is not None, "migration 340 seeds the settings row"
        before = (
            settings.is_active,
            settings.orders_required,
            settings.reward_amount,
            settings.starts_on,
        )
        settings.is_active = True
        settings.orders_required = 4
        settings.reward_amount = Decimal("20.00")
        settings.starts_on = (utcnow() - timedelta(days=30)).date()
        await db.commit()
        ids = (branch.id, product.id, promo.id)

    yield ids

    async with session() as db:
        await _wipe(db)
        await db.execute(delete(Cart).where(Cart.session_id.like(f"{TAG}%")))
        await db.execute(delete(PromoCode).where(PromoCode.code == CODE))
        # Retired, not deleted: other tables may point at them by now.
        await db.execute(
            update(Product).where(Product.id == ids[1]).values(is_active=False)
        )
        await db.execute(
            update(Branch)
            .where(Branch.id == ids[0])
            .values(is_active=False, receives_online_orders=False)
        )
        row = await loyalty_service.get_settings(db)
        (row.is_active, row.orders_required, row.reward_amount, row.starts_on) = before
        await db.commit()


async def _past(session, shop, *statuses, phone=PHONE, **fields) -> list[uuid.UUID]:
    """Website orders already on the books for this number."""
    async with session() as db:
        rows = [
            Order(
                order_number=f"LY-{uuid.uuid4().hex[:12]}",
                email=EMAIL,
                source=fields.get("source", "online"),
                branch_id=shop[0],
                status=status,
                customer_phone=phone,
                delivery_method=DeliveryMethodEnum.PICKUP,
                subtotal=Decimal("50.00"),
                total=Decimal("50.00"),
                delivery_fee=Decimal("0.00"),
                created_at=fields.get("created_at", utcnow() - timedelta(hours=1)),
                delivered_at=fields.get("delivered_at"),
            )
            for status in statuses
        ]
        db.add_all(rows)
        await db.commit()
        return [row.id for row in rows]


async def _basket(session, shop, *, quantity: int = 1) -> str:
    session_id = f"{TAG}-{uuid.uuid4().hex[:8]}"
    async with session() as db:
        cart = Cart(session_id=session_id)
        db.add(cart)
        await db.flush()
        db.add(CartItem(cart_id=cart.id, product_id=shop[1], quantity=quantity))
        await db.commit()
    return session_id


async def _preview(session, shop, session_id, *, promo=None, phone=PHONE):
    async with session() as db:
        response = await order_service.preview_order(
            db,
            OrderPreviewRequest(
                delivery_method=DeliveryMethodEnum.PICKUP,
                pickup_branch_id=shop[0],
                session_id=session_id,
                email=EMAIL,
                phone=phone,
                promo_code=promo,
            ),
            user_id=None,
        )
        await db.commit()
        return response


async def _place(
    session, shop, session_id, *, promo=None, phone=PHONE, method="cod", shown=None
):
    async with session() as db:
        order = await order_service.create_order(
            db,
            OrderCreate(
                email=EMAIL,
                delivery_method=DeliveryMethodEnum.PICKUP,
                pickup_branch_id=shop[0],
                pickup_contact={
                    "first_name": "Loyal",
                    "last_name": "Customer",
                    "phone": phone,
                },
                payment_method=method,
                promo_code=promo,
                session_id=session_id,
                loyalty_discount_shown=shown,
            ),
            user_id=None,
        )
        await db.commit()
        return order


DELIVERED = OrderStatusEnum.DELIVERED


async def test_the_fourth_order_takes_twenty_off_and_the_round_restarts(session, shop):
    """Placed for real, four in a row, then the fifth."""
    totals, steps = [], []
    for _ in range(5):
        basket = await _basket(session, shop)
        preview = await _preview(session, shop, basket)
        order = await _place(session, shop, basket)
        # The screen and the row agree on every order, rewarded or not.
        assert preview.total == order.total
        assert preview.loyalty_discount_amount == order.loyalty_discount_amount
        assert preview.loyalty == order.loyalty
        totals.append(order.total)
        steps.append((order.loyalty.completed, order.loyalty.orders_left))

    assert totals == [50.0, 50.0, 50.0, 30.0, 50.0]
    assert steps == [(1, 3), (2, 2), (3, 1), (4, 4), (1, 3)]


async def test_the_reward_is_part_of_the_discount_and_of_the_vat(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    order = await _place(session, shop, await _basket(session, shop))
    assert (order.discount_amount, order.loyalty_discount_amount) == (20.0, 20.0)
    assert order.promo_code_used is None
    assert order.loyalty.reward_applied
    assert round(order.vat_amount + order.total_excl_vat, 2) == 30.0


async def test_the_reward_never_exceeds_the_goods(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    async with session() as db:
        quote = await loyalty_service.quote(
            db, phone=PHONE, subtotal=Decimal("12.50"), promo_applied=False
        )
    assert quote.discount == Decimal("12.50")


async def test_a_promo_code_and_the_reward_never_meet_and_the_reward_waits(
    session, shop
):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    basket = await _basket(session, shop)
    preview = await _preview(session, shop, basket, promo=CODE)
    order = await _place(session, shop, basket, promo=CODE)
    assert preview.discount_amount == order.discount_amount == 5.0
    assert order.loyalty_discount_amount == 0
    assert preview.loyalty.reward_saved and order.loyalty.reward_saved
    assert order.loyalty.orders_left == 1

    # The fifth takes what the fourth left, and the cadence holds: the reward
    # after it is still the eighth order.
    fifth = await _place(session, shop, await _basket(session, shop))
    assert fifth.loyalty_discount_amount == 20.0
    assert fifth.loyalty.orders_left == 3


async def test_the_table_itself_refuses_both(session, shop):
    [order_id] = await _past(session, shop, DELIVERED)
    async with session() as db:
        with pytest.raises(IntegrityError):
            await db.execute(
                update(Order)
                .where(Order.id == order_id)
                .values(promo_code_used="X", loyalty_discount_amount=20)
            )


async def _next(session, phone=PHONE):
    async with session() as db:
        quote = await loyalty_service.quote(
            db, phone=phone, subtotal=Decimal("50"), promo_applied=False
        )
        return quote.status


@pytest.mark.parametrize(
    "status",
    [
        OrderStatusEnum.CANCELLED,
        OrderStatusEnum.UNDELIVERED,
        OrderStatusEnum.PAYMENT_FAILED,
        OrderStatusEnum.CREATED,
        # Refunded before it ever arrived.
        OrderStatusEnum.REFUNDED,
    ],
)
async def test_an_order_that_did_not_happen_does_not_count(session, shop, status):
    await _past(session, shop, DELIVERED, DELIVERED, status)
    assert not (await _next(session)).reward_applied


@pytest.mark.parametrize(
    "status", [OrderStatusEnum.REFUNDED, OrderStatusEnum.CANCELLED]
)
async def test_a_delivered_order_still_counts_after_its_refund(session, shop, status):
    """An admin's full refund moves a delivered order to `cancelled`."""
    await _past(session, shop, DELIVERED, DELIVERED)
    await _past(session, shop, status, delivered_at=datetime.now(UTC))
    assert (await _next(session)).reward_applied


async def test_cancelling_the_rewarded_order_gives_the_reward_back(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    placed = await _place(session, shop, await _basket(session, shop))
    assert not (await _next(session)).reward_applied
    async with session() as db:
        order = await order_service.get_for_notification(db, placed.id)
        await order_lifecycle.transition(db, order, OrderStatusEnum.CANCELLED)
        response = await order_service.to_response(db, order)
        await db.commit()
    assert response.loyalty is None, "a cancelled order shows no progress"
    assert (await _next(session)).reward_applied


async def test_cancelling_an_earlier_order_after_its_reward_costs_one_more(
    session, shop
):
    """Otherwise three orders could be cancelled once the fourth was cheap."""
    ids = await _past(session, shop, *[OrderStatusEnum.CONFIRMED] * 3)
    await _place(session, shop, await _basket(session, shop))
    async with session() as db:
        await db.execute(
            update(Order)
            .where(Order.id == ids[0])
            .values(status=OrderStatusEnum.CANCELLED)
        )
        await db.commit()
    assert (await _next(session)).orders_left == 4


async def test_only_this_number_website_orders_since_the_start(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED)
    await _past(session, shop, DELIVERED, phone=OTHER_PHONE)
    await _past(session, shop, DELIVERED, source="cashier")
    await _past(session, shop, DELIVERED, created_at=utcnow() - timedelta(days=60))
    status = await _next(session)
    assert (status.completed, status.orders_left) == (3, 1)
    # Typed the local way, it is still the same person.
    assert await _next(session, phone="050 111 2233") == status


async def test_two_checkouts_at_once_spend_one_reward_once(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    baskets = [await _basket(session, shop) for _ in range(2)]
    results = await asyncio.gather(
        *(_place(session, shop, b, shown=Decimal("20")) for b in baskets),
        return_exceptions=True,
    )
    placed = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, ConflictError)]
    assert len(placed) == 1 and len(refused) == 1, results
    assert placed[0].loyalty_discount_amount == 20.0
    # Told, rather than charged AED 20 more than the screen said.
    assert refused[0].code == order_service.LOYALTY_CHANGED


async def test_an_unpaid_card_order_does_not_hold_the_reward(session, shop):
    """Walked away from the payment page, started again."""
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    first = await _place(session, shop, await _basket(session, shop), method="card")
    assert first.status == OrderStatusEnum.CREATED
    # The confirmation page can be reached before the webhook: counted already.
    assert first.loyalty.reward_applied and first.loyalty.orders_left == 4
    second = await _place(session, shop, await _basket(session, shop))
    assert second.loyalty_discount_amount == 20.0


async def test_changing_the_terms_keeps_rewards_already_used(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    await _place(session, shop, await _basket(session, shop))
    async with session() as db:
        settings = await loyalty_service.get_settings(db)
        settings.orders_required, settings.reward_amount = 2, Decimal("35")
        await db.commit()
    status = await _next(session)
    assert (status.orders_required, status.completed, status.orders_left) == (2, 1, 1)
    await _past(session, shop, DELIVERED)
    assert (await _next(session)).discount_amount == 35.0


@pytest.mark.parametrize("off", ["paused", "not started"])
async def test_nothing_is_given_or_shown_while_it_is_not_running(session, shop, off):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    async with session() as db:
        settings = await loyalty_service.get_settings(db)
        if off == "paused":
            settings.is_active = False
        else:
            settings.starts_on = (utcnow() + timedelta(days=3)).date()
        await db.commit()
        assert await loyalty_service.program(db) is None
    order = await _place(session, shop, await _basket(session, shop))
    assert order.total == 50.0 and order.loyalty is None


async def test_the_directory_and_the_orders_list_show_it(session, shop):
    await _past(session, shop, DELIVERED, DELIVERED, DELIVERED)
    rewarded = await _place(session, shop, await _basket(session, shop))
    await _past(session, shop, DELIVERED)
    async with session() as db:
        standings = await loyalty_service.customer_standings(
            db, [PHONE, OTHER_PHONE, None, "52*****98"]
        )
        rows, total = await order_service.get_all_admin(
            db, search=EMAIL, loyalty_reward=True
        )
    assert set(standings) == {PHONE}
    assert standings[PHONE].completed == 1
    assert standings[PHONE].orders_left == 3
    assert standings[PHONE].reward_order_numbers == [rewarded.order_number]
    assert total == 1
    assert rows[0].order_number == rewarded.order_number
    assert rows[0].loyalty_discount_amount == 20.0
