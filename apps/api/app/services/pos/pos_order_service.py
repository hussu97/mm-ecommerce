"""
POS order lifecycle.

    open → add/void lines → send to kitchen → discount/charge → pay → close

Totals are never trusted from the client. Every mutation re-prices the whole
order through `pos_pricing.calculate_order`, so a terminal that goes offline
mid-edit and replays its queue cannot drift the bill.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Collection

from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import trading_hours
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    UnprocessableError,
)
from app.core.phone import describe_phone
from app.models.base import utcnow
from app.models.branch import Branch, branch_joined_loads
from app.models.business_settings import BusinessSettings
from app.models.charge import Charge
from app.models.kitchen_flow import KitchenFlow
from app.models.marketing import Promotion
from app.models.order import DeliveryMethodEnum, Order, OrderItem, OrderStatusEnum
from app.models.order_status_event import StatusSourceEnum, acting_as
from app.models.payment_method import PaymentMethod, PaymentMethodTypeEnum
from app.models.pos_order import (
    DiscountSourceEnum,
    KitchenTicket,
    KitchenTicketItem,
    KitchenTicketStatusEnum,
    OrderCharge,
    OrderDiscount,
    OrderItemStatusEnum,
    OrderPayment,
    OrderSourceEnum,
    OrderTax,
    OrderTypeEnum,
    PosOrderStatusEnum,
)
from app.models.pos_table import PosTable, TableStatusEnum
from app.models.product import Product
from app.models.tax import TaxGroup
from app.models.till import DrawerOperationTypeEnum, Till
from app.models.user import User
from app.services import option_snapshot
from app.services.catalog import modifier_rules
from app.services.inventory import inventory_service
from app.services.orders import order_lifecycle, tax_identity_service
from app.services.pos import (
    auto_promotion_service,
    business_day_service,
    counter_pricing,
    employee_code_service,
    pos_pricing,
    till_service,
)
from app.services.pos.pos_pricing import (
    ChargeInput,
    DiscountInput,
    LineInput,
    money,
)

__all__ = [
    "add_item",
    "apply_discount",
    "apply_charge",
    "clear_coupon",
    "close_order",
    "get_order",
    "is_paid_for",
    "may_auto_accept",
    "open_order",
    "paid_for_clause",
    "record_payment",
    "recalculate",
    "send_to_kitchen",
    "set_coupon",
    "void_item",
    "void_order",
]

logger = logging.getLogger(__name__)

OPEN_STATUSES = {
    PosOrderStatusEnum.DRAFT.value,
    PosOrderStatusEnum.PENDING.value,
    PosOrderStatusEnum.ACTIVE.value,
}

LIVE_ITEM_STATUSES = {
    OrderItemStatusEnum.PENDING.value,
    OrderItemStatusEnum.ACTIVE.value,
    OrderItemStatusEnum.CLOSED.value,
}

#: What a storefront order looks like before anybody has paid for it.
#:
#: `created` is a checkout that got as far as writing a row and may never be
#: paid for at all — the browser closed, the card screen was abandoned, the
#: 3-D Secure prompt was ignored. `payment_failed` is one whose card was
#: declined. Neither is work the counter owes anybody.
UNPAID_ONLINE_STATUSES: tuple[OrderStatusEnum, ...] = (
    OrderStatusEnum.CREATED,
    OrderStatusEnum.PAYMENT_FAILED,
)


def is_paid_for(order: Order) -> bool:
    """
    Whether this order is something a register should be looking at.

    Only ever false for the storefront. A counter check sits at `created` for
    its whole life on the register — that is what an order being rung up *is*,
    and the cashier who opened it is standing in front of it. A website order
    at `created` is the opposite: nobody has paid, and nobody at the shop has
    any reason to know it exists.
    """
    if order.source != OrderSourceEnum.ONLINE.value:
        return True
    return order.status not in UNPAID_ONLINE_STATUSES


def paid_for_clause():
    """
    `is_paid_for` as SQL, for every query that feeds a register or a board.

    A filter rather than only a guard on the write path, because the write
    path cannot reach rows that are already wrong. Production has storefront
    orders sitting `is_pos = true, pos_status = pending, status = created`
    from when the attach ran at checkout — an abandoned card payment that has
    been shouting on an iPad ever since. This is what makes them disappear
    without a migration, and what makes them reappear, correctly, if the
    payment ever does land.
    """
    return or_(
        Order.source != OrderSourceEnum.ONLINE.value,
        Order.status.notin_(UNPAID_ONLINE_STATUSES),
    )


def may_auto_accept(
    order: Order,
    window: tuple[str, str] | None,
    closed_dates: Collection[str] = (),
) -> bool:
    """
    Whether a terminal set to accept by itself may accept *this* order by itself.

    Auto-accept stopped being a convenience the moment acceptance began calling
    a driver. It now prints the ticket and books a van in one act — so an order
    placed at 03:00, on a site that sells overnight for the next day, would have
    a Lalamove rider at a dark shutter within fifteen minutes and a receipt on a
    printer nobody is standing next to.

    So the terminal's setting is a *permission*, not an instruction, and this is
    the second condition on it: the order must have been placed while the branch
    was trading. Anything else waits for a person, on every terminal, however
    that terminal is configured — which is the behaviour every terminal had
    before auto-accept existed, applied to exactly the orders that still need it.

    **The placement time, not now.** An order placed at 03:00 and still sitting
    there when the shop opens at 09:00 is not something to accept silently
    either: nobody has looked at it, six hours have passed, and whether it can
    still be made by the promised time is a judgement. The alarm rings, a person
    decides. An order placed at 17:00 that somebody accepts at 17:30 was placed
    in hours and stays eligible, which is what makes this stable rather than a
    flag that flips under the terminal at closing time.

    Counter orders are never in question: a cashier is ringing one up in person,
    which is as accepted as an order gets.

    `window` is the branch's `(opens, closes)` for the placement day, resolved
    from its weekly schedule (`branch_hours_service.effective_window`); `None`
    when the hours are unknown (no schedule, or a sync serialiser with no db to
    resolve them). `closed_dates` carries the branch's closed days — holidays and
    the weekdays it does not trade — so an order placed on a shut day is not
    auto-accepted either. Both default to the always-trading reading.

    Unknown hours resolve to True: refusing would strand the order on a silent
    terminal, while allowing it prints a ticket at a counter that is probably
    staffed. The alarm rings either way now, and `accept_order` re-asks with the
    hours definitely resolved, so an optimistic hint costs a 409, not a rider at
    a dark shop.
    """
    if order.source != OrderSourceEnum.ONLINE.value:
        return True
    placed_at = order.created_at or order.opened_at
    if placed_at is None:  # pragma: no cover — both columns are populated
        return True
    opens_at, closes_at = window if window else (None, None)
    return trading_hours.is_open(placed_at, opens_at, closes_at, closed_dates)


# ─── Loading ──────────────────────────────────────────────────────────────────


async def get_order(db: AsyncSession, order_id: uuid.UUID) -> Order:
    stmt = (
        select(Order)
        .where(Order.id == order_id)
        .options(
            selectinload(Order.items),
            selectinload(Order.payments),
            selectinload(Order.order_charges),
            selectinload(Order.order_discounts),
            selectinload(Order.order_taxes),
            # The register prints the courier and the delivery zone, and the
            # POS response is assembled outside the greenlet that could lazily
            # fetch them.
            selectinload(Order.delivery),
            # The return PIN (`return_info`) of a marketplace order coming back.
            selectinload(Order.marketplace_return),
        )
        # Without this the identity map hands back the order with whatever
        # collections it was first loaded with, so a line added moments ago is
        # invisible and the recalculated totals lag one operation behind.
        .execution_options(populate_existing=True)
    )
    order = (await db.execute(stmt)).scalars().unique().one_or_none()
    if order is None:
        raise NotFoundError("Order not found")
    return order


def _assert_open(order: Order) -> None:
    if order.pos_status not in OPEN_STATUSES:
        raise ConflictError(
            f"Order is {order.pos_status} and can no longer be modified"
        )


def _assert_counter_check(order: Order) -> None:
    """
    Refuse a register re-pricing of an order priced by another channel.

    `recalculate` is the single writer of money on an order and it overwrites
    subtotal, discount, charges, VAT and total from the lines it sees — which is
    exactly right for a counter check and destructive for a website or
    marketplace order, whose delivery fee and web promo discount live nowhere in
    the POS line/charge model. An attached online order sits `pos_status in
    (pending, active)`, so it passes `_assert_open`; every mutation that leads to
    a re-price pairs that with this, so the till can look at such an order but
    never re-price it.

    Only `cashier` orders are the register's to price. `online` and `aggregator`
    orders are priced by whoever rang them up.
    """
    if order.source != OrderSourceEnum.CASHIER.value:
        raise ConflictError(
            "A website or marketplace order is priced by its own channel and "
            "cannot be re-priced at the till"
        )


def _settled_externally(order: Order) -> bool:
    """
    An online/aggregator check is prepaid at its own channel and never writes an
    `OrderPayment`, so its `balance_due` is the whole total for its entire life.
    Only `close_order` consults this, and it only runs on POS orders, so a
    non-`cashier` source here means the order reached the register through an
    `attach_*` path — the only way a website or marketplace order becomes a POS
    check now that the open route refuses to mint one. That is what the close
    guard treats as already settled.
    """
    return order.source in (
        OrderSourceEnum.ONLINE.value,
        OrderSourceEnum.AGGREGATOR.value,
    )


def _close_balance_blocked(order: Order) -> bool:
    """
    The positive close guard: a check that still owes money cannot close, unless
    it settled at its own channel. `balance_due` is `total` minus the
    `OrderPayment` rows a cashier records at the till, so it asks the right
    question of a `cashier` check and the wrong one of an order paid at the
    gateway or by the marketplace — see `_settled_externally`.
    """
    return order.balance_due > 0 and not _settled_externally(order)


def _net_paid(order: Order) -> Decimal:
    """What the shop is still holding for this order, refunds netted off."""
    return money(
        sum(
            (
                (-money(p.amount) if p.is_refund else money(p.amount))
                for p in order.payments
            ),
            Decimal("0"),
        )
    )


# ─── Opening ──────────────────────────────────────────────────────────────────


#: Namespace for the per-branch check-number lock, so it cannot collide with
#: any other advisory lock this application takes. Arbitrary but fixed.
_CHECK_NUMBER_LOCK_NS = 0x4D4D_4348


async def _next_check_number(
    db: AsyncSession, branch_id: uuid.UUID, business_date: str, reset_daily: bool
) -> int:
    """
    Per-branch check number. Resets each trading day when configured, which is
    what customers expect ("order 12" rather than "order 128,431").

    **One counter for all three channels, on purpose.** The counter, the website
    and the aggregator ingest all reach here, so the first website order and the
    first Talabat order of the day are 1 and 2 — not 1 and 1. A per-channel
    counter would put two different orders on two tickets bearing the same
    number, on the same bench, on the same morning.

    **Serialised on the branch, because `MAX + 1` is a race.** Two writers that
    read the same maximum both return the same number and the second insert hits
    `uq_orders_branch_business_date_check_number` — which is exactly the pairing
    this application runs by default: the GrubOps ingest loop polls on its own
    schedule while a customer is checking out. The unique index is what makes
    the failure loud rather than silent, and this lock is what stops it
    happening; deleting either one leaves the other doing half a job.

    Transaction-scoped, so it is released by the same commit that writes the row
    the number went onto, and no path can leak it. Blocking rather than
    `try` — a caller that could not get the lock has no useful second option,
    and the wait is the length of one insert.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :branch)"),
        # `pg_advisory_xact_lock(int4, int4)`, so the branch has to be squeezed
        # into a signed 32-bit key. A hash collision between two branches costs
        # one of them a brief wait and nothing else — the lock is a serialiser,
        # not an identity.
        {
            "ns": _CHECK_NUMBER_LOCK_NS,
            "branch": (branch_id.int & 0x7FFF_FFFF),
        },
    )
    stmt = select(func.max(Order.check_number)).where(Order.branch_id == branch_id)
    if reset_daily:
        stmt = stmt.where(Order.business_date == business_date)
    current = (await db.execute(stmt)).scalar_one_or_none()
    return int(current or 0) + 1


async def _settings(db: AsyncSession) -> BusinessSettings:
    existing = (await db.execute(select(BusinessSettings).limit(1))).scalars().first()
    if existing is None:
        existing = BusinessSettings()
        db.add(existing)
        await db.flush()
    return existing


def display_reference(branch: Branch) -> str:
    """The branch's part of a local-first order number: at most ten characters.

    `orders.order_number` is 40 wide and a local-first number is
    `POS-{ref}-{YYYY-MM-DD}-{T1-0042}`, so the reference is held to ten. A
    reference that already fits is used as is (branch references are unique);
    a longer one keeps its first six characters and four of the branch id, so
    two long references sharing a prefix can never mint the same order number.
    """
    reference = branch.reference or ""
    if len(reference) <= 10:
        return reference
    return f"{reference[:6]}{branch.id.hex[:4]}"


async def open_order(
    db: AsyncSession,
    *,
    branch: Branch,
    user: User,
    order_type: str = OrderTypeEnum.PICKUP.value,
    till: Till | None = None,
    device_id: uuid.UUID | None = None,
    table_id: uuid.UUID | None = None,
    guests: int = 1,
    customer_id: uuid.UUID | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    notes: str | None = None,
    source: str = OrderSourceEnum.CASHIER.value,
    due_at=None,
    business_date: str | None = None,
    order_id: uuid.UUID | None = None,
    client_request_id: uuid.UUID | None = None,
    display_number: str | None = None,
    opened_at: datetime | None = None,
) -> Order:
    """Open a check.

    The keyword-only extras are for a local-first counter sale being booked
    after the fact (`counter_ingest_service`), and each is inert when omitted:

    * `business_date` — file it under that trading day (opened on demand)
      rather than today's.
    * `order_id` / `client_request_id` — the register's own id for the sale, so
      a retried sync lands on the same row.
    * `display_number` — the ticket number the register printed (`T1-0042`);
      the order number becomes `POS-{ref≤10}-{date}-{display_number}`
      (`display_reference`).
      The shared per-branch `check_number` is still drawn under its lock, so
      reports, the sweeper, VAT and inventory treat the sale like any other.
    * `opened_at` — when the check was opened on the device; also its
      `created_at`, which every order list filters on.
    """
    if order_type not in {t.value for t in OrderTypeEnum}:
        raise BadRequestError(f"Unknown order type '{order_type}'")

    settings = await _settings(db)
    if business_date is None:
        day = await business_day_service.get_or_open(db, branch, opened_by=user)
    else:
        day = await business_day_service.get_or_open_for_date(
            db, branch, business_date, opened_by=user
        )
    check_number = await _next_check_number(
        db, branch.id, day.business_date, settings.order_number_reset_daily
    )

    def _number(check: int) -> str:
        if display_number:
            return (
                f"POS-{display_reference(branch)}-{day.business_date}-{display_number}"
            )
        return f"POS-{branch.reference}-{day.business_date}-{check:04d}"

    # Normalised the same way a website number is, so the one column reads one
    # way whoever wrote it.
    _phone = describe_phone(customer_phone)
    opened = opened_at or utcnow()
    order = Order(
        order_number=_number(check_number),
        user_id=customer_id,
        email="",  # POS walk-ins have no email; kept non-null for the web schema
        delivery_method="pickup" if order_type != "delivery" else "delivery",
        delivery_fee=Decimal("0"),
        subtotal=Decimal("0"),
        discount_amount=Decimal("0"),
        total=Decimal("0"),
        status=OrderStatusEnum.CREATED,
        is_pos=True,
        branch_id=branch.id,
        table_id=table_id,
        device_id=device_id,
        till_id=till.id if till else None,
        order_type=order_type,
        source=source,
        pos_status=PosOrderStatusEnum.ACTIVE.value,
        business_date=day.business_date,
        check_number=check_number,
        guests=max(guests, 1),
        creator_id=user.id,
        customer_name=customer_name,
        customer_phone=_phone.e164 or customer_phone,
        customer_phone_country=_phone.country,
        customer_phone_type=_phone.type,
        notes=notes,
        # Ahead orders: when the customer wants it, not when it was rung up.
        due_at=due_at,
        opened_at=opened,
        display_number=display_number,
        client_request_id=client_request_id,
    )
    if order_id is not None:
        order.id = order_id
    if opened_at is not None:
        # Every order list filters on `created_at`; a sale synced an hour late
        # still happened when the device opened it.
        order.created_at = opened_at
    # Two terminals at the same counter read the same `max(check_number)` and
    # both take it. The unique index catches the loser, who re-reads and retries
    # inside a savepoint so the rest of the transaction survives — the same
    # shape `order_service` uses for `order_number`. Without it, one of the two
    # got a 500 from the derived `order_number` collision, and the register
    # showed a failed sale for an order that was fine.
    for attempt in range(3):
        try:
            async with db.begin_nested():
                db.add(order)
                await db.flush()
            break
        except IntegrityError:
            if attempt == 2:
                raise
            check_number = await _next_check_number(
                db, branch.id, day.business_date, settings.order_number_reset_daily
            )
            order.check_number = check_number
            order.order_number = _number(check_number)

    await db.refresh(order)
    return await get_order(db, order.id)


async def attach_online_order(db: AsyncSession, order: Order, branch: Branch) -> Order:
    """
    Put a storefront order onto a branch's register.

    Web and POS orders already share one table; what a storefront order lacked
    was any of the POS columns, so no register could see it. Filling them in is
    the whole difference between an order the kitchen is told about and one that
    exists only in the admin.

    It becomes a genuine POS order — `is_pos` is what `/pos/orders`, the
    dispatch board and the operations screens all filter on, and an order a
    kitchen has to bake is a POS order in every operational sense. `source`
    distinguishes it from one rung at the counter, which is the whole reason
    that column exists.

    It opens `pending` rather than `active`: nobody at the counter has seen it
    yet. Accepting it on the register is what makes it active, and until then it
    is a thing demanding attention rather than an open check.

    The storefront order number is kept. It is on the customer's confirmation
    email and it is what they will say on the phone; a second number would be a
    second thing to reconcile. The check number is allocated alongside it so the
    counter still has its short "order 12".
    """
    # Guarded on the check number, which is the thing that must not be issued
    # twice — and which nothing but this function sets.
    #
    # It used to guard on `branch_id`, and that stopped working the moment
    # `orders.branch_id` became NOT NULL and started being stamped at insert:
    # every storefront order then arrived here already carrying one, returned on
    # this line, and reached no register at all. Silently, because the order
    # itself is perfectly fine — right branch, right price, right courier, just
    # invisible to the kitchen.
    if order.check_number is not None:
        return order

    settings = await _settings(db)
    day = await business_day_service.get_or_open(db, branch)
    check_number = await _next_check_number(
        db, branch.id, day.business_date, settings.order_number_reset_daily
    )

    order.is_pos = True
    order.branch_id = branch.id
    # `source` is stamped at creation, not here — an order that never reaches a
    # register is still a website order.
    #
    # `.value`, not `str()`: `DeliveryMethodEnum` mixes in `str` but is still an
    # Enum, so `str()` gives "DeliveryMethodEnum.DELIVERY" and every comparison
    # against "delivery" quietly fails — which sent delivery orders to the
    # register labelled as pickups.
    method = getattr(order.delivery_method, "value", order.delivery_method)
    order.order_type = (
        OrderTypeEnum.DELIVERY.value
        if method == DeliveryMethodEnum.DELIVERY.value
        else OrderTypeEnum.PICKUP.value
    )
    order.pos_status = PosOrderStatusEnum.PENDING.value
    order.business_date = day.business_date
    order.check_number = check_number
    order.opened_at = utcnow()
    # The counter needs somebody to call. For a DELIVERY order the customer's
    # name lives only on the address snapshot (`_resolve_contact` deliberately
    # leaves `customer_name` null for a delivery, since the admin reads it off
    # the snapshot), so it is lifted onto the order here for the register.
    #
    # A PICKUP order has no address snapshot — its name and number arrive on
    # `pickup_contact` and were already written to `customer_name`/
    # `customer_phone` at creation (`_resolve_contact`). This block used to run
    # unconditionally and re-derive both from the (empty) snapshot, so every
    # website pickup order reached the register with `customer_name` and
    # `customer_phone` nulled — the counter had nobody to call (MM-20260919-002,
    # -003, -004, -005). It now only fills contact from a snapshot that exists;
    # a pickup keeps the contact it already carries.
    address = order.shipping_address_snapshot
    if address:
        customer_name = " ".join(
            str(part).strip()
            for part in (address.get("first_name"), address.get("last_name"))
            if part
        ).strip()
        # Normalised the same way the order's own `customer_phone` already was,
        # so landing on the register does not un-normalise it — the snapshot
        # carries the E.164 `PhoneInput` emitted.
        order.customer_name = customer_name or None
        _phone = describe_phone(str(address.get("phone") or ""))
        order.customer_phone = _phone.e164 or (str(address.get("phone") or "") or None)
        order.customer_phone_country = _phone.country
        order.customer_phone_type = _phone.type
    return order


async def attach_aggregator_order(
    db: AsyncSession, order: Order, branch: Branch
) -> Order:
    """Put an ingested aggregator order onto the branch's register.

    The sibling of `attach_online_order`, for orders that came from GrubOps
    rather than the storefront. Same destination — the incoming queue, alarming
    and waiting for the counter — reached the same way: a business day, a check
    number, `pending`, `opened_at`. The register then treats it like any other
    waiting order, so the alarm, the auto-accept and the MMPOS-styled print all
    work with no change to either the accept endpoint or the iPad.

    What it does *not* do, unlike its sibling, is read a shipping snapshot for
    the customer's name — an aggregator order carries no MM address, so those
    fields are filled by the ingest from the GrubOps customer block and must not
    be cleared here. It also leaves `source` alone: the ingest stamped
    `aggregator` at creation, which is what keeps this off the online-only
    courier and email paths.

    Guarded on `check_number` for idempotency, exactly like the online attach:
    the ingest loop can see the same order many times, and only the first pass
    may hand out a number.
    """
    if order.check_number is not None:
        return order

    settings = await _settings(db)
    day = await business_day_service.get_or_open(db, branch)
    check_number = await _next_check_number(
        db, branch.id, day.business_date, settings.order_number_reset_daily
    )

    order.is_pos = True
    order.order_type = OrderTypeEnum.DELIVERY.value
    order.pos_status = PosOrderStatusEnum.PENDING.value
    order.business_date = day.business_date
    order.check_number = check_number
    order.opened_at = utcnow()
    order.arrives_at = utcnow()
    return order


#: A promoted (scraped) aggregator order is filed after the fact, so its outcome
#: is already known — it is attached with a TERMINAL pos_status, never `pending`.
#: Mirrors GrubOps' `_sync_pos_status` ladder (delivered→closed, cancelled→void).
_PROMOTED_POS_STATUS: dict[str, str] = {
    OrderStatusEnum.DELIVERED.value: PosOrderStatusEnum.CLOSED.value,
    OrderStatusEnum.CANCELLED.value: PosOrderStatusEnum.VOID.value,
}


async def attach_promoted_aggregator_order(
    db: AsyncSession,
    order: Order,
    *,
    placed_at: datetime | None = None,
    delivered_at: datetime | None = None,
) -> Order:
    """Put a PROMOTED (scraped) aggregator order onto the register as a HISTORICAL,
    already-settled POS order — so it appears in the POS order screens, the POS
    reports and the daily sales email exactly like a GrubOps-ingested order, with
    no distinction between the two.

    Unlike `attach_aggregator_order` (which files a live order into the incoming
    queue on TODAY's business day as `pending`), a promoted order was scraped a
    day or more after the fact and its outcome is settled. So it is attached with:
      - its OWN marketplace business date (already on the order from the scrape),
        not today's — the daily report keys on this;
      - a TERMINAL pos_status (delivered→closed, cancelled→void), never `pending`,
        so it never alarms the iPad or sits in the live queue as waiting work;
      - `opened_at`/`closed_at` from the marketplace timeline, not `now`.

    Only terminal orders are attached; a still-in-progress promoted order is left
    off the register and picked up on a later re-promote once it settles. No-op
    (and idempotent) once the order already carries a `check_number`.
    """
    if order.check_number is not None:
        return order
    status_val = getattr(order.status, "value", order.status)
    pos_status = _PROMOTED_POS_STATUS.get(status_val)
    if pos_status is None:
        return order  # not yet terminal — attach on a later re-promote
    if order.branch_id is None:
        return order
    branch = await db.get(Branch, order.branch_id, options=branch_joined_loads())
    if branch is None:
        return order

    settings = await _settings(db)
    business_date = order.business_date
    if not business_date:
        tz = await business_day_service.resolve_timezone(db)
        business_date = business_day_service.business_date_for(
            branch, placed_at or utcnow(), tz
        )
        order.business_date = business_date

    order.is_pos = True
    order.order_type = OrderTypeEnum.DELIVERY.value
    order.pos_status = pos_status
    order.opened_at = placed_at or order.created_at or utcnow()
    if pos_status == PosOrderStatusEnum.CLOSED.value:
        order.closed_at = delivered_at or placed_at or utcnow()

    # The check number is unique per (branch, business_date); two orders filed
    # into the same trading day can read the same max, so assign under a savepoint
    # and retry the loser on the unique-constraint violation — the same shape
    # `create_pos_order` uses. The order row already exists (promotion flushed it),
    # so this is an UPDATE whose flush is what the constraint checks.
    for attempt in range(4):
        order.check_number = await _next_check_number(
            db, branch.id, business_date, settings.order_number_reset_daily
        )
        try:
            async with db.begin_nested():
                await db.flush()
            break
        except IntegrityError:
            if attempt == 3:
                raise
    return order


# ─── Lines ────────────────────────────────────────────────────────────────────


async def _resolve_tax(
    db: AsyncSession, tax_group_id: uuid.UUID | None
) -> tuple[Decimal, str, str | None, bool]:
    """Return (rate, name, tax_id, is_inclusive) for a tax group."""
    if tax_group_id is None:
        return Decimal("0"), "No tax", None, True
    group = (
        (
            await db.execute(
                select(TaxGroup)
                .where(TaxGroup.id == tax_group_id)
                .options(selectinload(TaxGroup.taxes))
            )
        )
        .scalars()
        .unique()
        .one_or_none()
    )
    # A deactivated tax must not be charged. Without this filter, switching a
    # tax off leaves it silently summing into every order that uses its group —
    # which is how a duplicate 5% VAT row would have billed customers 10%. The
    # filter (and the "first live tax names the line, rates are summed" rule)
    # is `counter_pricing.tax_tuple`, shared with the register's config bundle
    # so the local engine taxes a line exactly as this does.
    if group is None:
        return Decimal("0"), "No tax", None, True
    resolved = counter_pricing.tax_tuple(
        counter_pricing.TaxRow(
            id=str(link.tax.id),
            name=link.tax.name,
            rate=Decimal(str(link.tax.rate)),
            type=link.tax.type,
            is_active=bool(link.tax.is_active),
        )
        for link in group.taxes
    )
    return resolved.rate, resolved.name, resolved.tax_id, resolved.inclusive


@dataclass(frozen=True)
class PriceSnapshot:
    """A product's price as a local-first config bundle published it.

    `_build_item` prices a line from this instead of the product row when a
    synced counter sale is booked: the register charged the bundle's price, and
    a price edited since the sale must not reprice a receipt already printed.
    """

    #: Catalogue price per unit (per kilo for a product sold by weight).
    base_price: Decimal
    name: str | None = None
    sku: str | None = None


def _options_snapshot(resolved: list) -> tuple[list[dict], Decimal]:
    """The stored option snapshot and the per-unit options charge of a line."""
    # Checked against `schemas/option_snapshot.OptionSnapshot` before it is
    # stored — the counter dialect of the one column with two of them. A
    # tripwire rather than a filter (every row is built from
    # `modifier_rules.resolve`), placed where the row is made, because a row
    # that no reader can decode takes a whole response down rather than one
    # line of it.
    options = option_snapshot.validated(
        [
            {
                "modifier_option_id": str(choice.option_id),
                "modifier_id": str(choice.modifier_id),
                "modifier_name": choice.modifier_name,
                "name": choice.option_name,
                "sku": choice.option_sku,
                # Per unit, so a receipt can print "2 × Ferrero  +8.00" without
                # having to divide, and `quantity` is what the kitchen reads.
                "price": float(money(choice.unit_price)),
                "quantity": choice.quantity,
            }
            for choice in resolved
        ]
    )
    options_price = money(
        sum((choice.charged_total for choice in resolved), Decimal("0"))
    )
    return options, options_price


async def _build_item(
    db: AsyncSession,
    *,
    order: Order,
    user: User,
    product: Product,
    quantity: int,
    resolved: list,
    unit_price_override: Decimal | None = None,
    weight: Decimal | None = None,
    kitchen_notes: str | None = None,
    price_snapshot: PriceSnapshot | None = None,
    kitchen_flow_id: uuid.UUID | None = None,
    route_to_kitchen: bool = True,
    added_at: datetime | None = None,
    item_id: uuid.UUID | None = None,
) -> OrderItem:
    """Construct (and `db.add`) one order line. No validation, no re-price.

    The shared construction behind `add_item` (which validates first and
    re-prices after) and the local-first ingest (which flags rather than
    refuses, and re-prices once with the bundle). `resolved` is the output of
    `modifier_rules.resolve` / `resolve_links`. The base price is the open price
    when one is given, else `price_snapshot.base_price`, else the product's
    catalogue price — times `weight` when the product is weighed. The kitchen
    station is `kitchen_flow_id` when given, else routed from the catalogue.
    """
    options, options_price = _options_snapshot(resolved)

    is_open_price = unit_price_override is not None
    if is_open_price:
        base_price = money(unit_price_override)
    elif price_snapshot is not None:
        base_price = money(price_snapshot.base_price)
    else:
        base_price = money(product.base_price)

    if weight is not None:
        # The catalogue price is per kilo; what the customer pays is that
        # times what is on the scale. Quantity stays 1: the line is one
        # bag of brownies, not 0.4 of one.
        base_price = counter_pricing.line_base_price(base_price, weight)
    unit_price = money(base_price + options_price)

    if kitchen_flow_id is None and route_to_kitchen:
        kitchen_flow_id = await _route_to_kitchen_flow(db, order, product)

    item = OrderItem(
        order_id=order.id,
        product_id=product.id,
        weight=weight,
        product_name=(price_snapshot.name if price_snapshot else None) or product.name,
        product_sku=(price_snapshot.sku if price_snapshot else None)
        or product.sku
        or "",
        product_translations=product.translations or {},
        quantity=quantity,
        base_price=base_price,
        options_price=options_price,
        unit_price=unit_price,
        total_price=money(unit_price * quantity),
        selected_options_snapshot=options,
        status=OrderItemStatusEnum.ACTIVE.value,
        is_open_price=is_open_price,
        kitchen_notes=kitchen_notes,
        kitchen_flow_id=kitchen_flow_id,
        creator_id=user.id,
        added_at=added_at or utcnow(),
    )
    if item_id is not None:
        item.id = item_id
    db.add(item)
    return item


async def add_item(
    db: AsyncSession,
    *,
    order: Order,
    user: User,
    product_id: uuid.UUID,
    quantity: int = 1,
    unit_price_override: Decimal | None = None,
    selected_options: list[dict] | None = None,
    kitchen_notes: str | None = None,
    weight: Decimal | None = None,
) -> OrderItem:
    _assert_open(order)
    _assert_counter_check(order)
    if quantity < 1:
        raise BadRequestError("Quantity must be at least 1")

    product = await db.get(Product, product_id)
    if product is None:
        raise BadRequestError("Product not found")
    if not product.is_active:
        raise ConflictError(f"{product.name} is not available")

    # The terminal's choices are re-decided here rather than accepted. It sent
    # a price per option, and taking that number meant a device on a counter
    # could ring a paid extra up at zero and nothing in the books would look
    # wrong; it also never counted the picks against the group's minimum and
    # maximum, so a "Box of 3" could leave the till holding one brownie or
    # nine. Prices come from the catalogue and the rules are enforced for
    # every channel in one place — see `modifier_rules`.
    resolved = await modifier_rules.resolve(
        db,
        product=product,
        selections=[
            modifier_rules.Selection(
                option_id=uuid.UUID(str(o["modifier_option_id"])),
                quantity=int(o.get("quantity") or 1),
            )
            for o in (selected_options or [])
            if o.get("modifier_option_id")
        ],
    )
    is_open_price = unit_price_override is not None

    # Open price is a property of the product, not a per-line choice. Keeping
    # the two in step closes a hole at each end: a catalogue item priced by the
    # cashier ("Cake - Customer Specification") would otherwise ring up at
    # 0.00 if the price were simply left out, and an override on an ordinary
    # item would let anyone reprice the menu at the till, sidestepping the
    # discount rules and every report that reconciles against them.
    if product.pricing_method == "open" and not is_open_price:
        raise BadRequestError(f"{product.name} is sold at an open price — enter it")
    if is_open_price and product.pricing_method != "open":
        raise BadRequestError(f"{product.name} has a set price — use a discount")

    if product.is_sold_by_weight:
        if weight is None or weight <= 0:
            raise BadRequestError(
                f"{product.name} is sold by weight — enter the weight"
            )
    elif weight is not None:
        raise BadRequestError(f"{product.name} is not sold by weight")

    item = await _build_item(
        db,
        order=order,
        user=user,
        product=product,
        quantity=quantity,
        resolved=resolved,
        unit_price_override=unit_price_override,
        weight=weight,
        kitchen_notes=kitchen_notes,
    )
    await db.flush()
    await recalculate(db, order)
    await db.refresh(item)
    return item


async def _route_to_kitchen_flow(
    db: AsyncSession, order: Order, product: Product
) -> uuid.UUID | None:
    """
    Pick the kitchen station for a line: the flow whose categories include the
    product's category, else the branch default so nothing is silently dropped.
    """
    if order.branch_id is None:
        return None
    stmt = (
        select(KitchenFlow)
        .where(
            KitchenFlow.branch_id == order.branch_id,
            KitchenFlow.is_active.is_(True),
            KitchenFlow.deleted_at.is_(None),
        )
        .options(selectinload(KitchenFlow.categories))
        .order_by(KitchenFlow.display_order)
    )
    flows = list((await db.execute(stmt)).scalars().unique().all())
    default_flow: KitchenFlow | None = None
    for flow in flows:
        if flow.is_default:
            default_flow = flow
        if flow.order_types and order.order_type not in flow.order_types:
            continue
        category_ids = {link.category_id for link in flow.categories}
        if product.category_id and product.category_id in category_ids:
            return flow.id
    return default_flow.id if default_flow else None


async def void_item(
    db: AsyncSession,
    *,
    order: Order,
    item_id: uuid.UUID,
    user: User,
    reason_id: uuid.UUID | None = None,
) -> Order:
    _assert_open(order)
    _assert_counter_check(order)
    item = next((i for i in order.items if i.id == item_id), None)
    if item is None:
        raise NotFoundError("Order item not found")
    if item.status == OrderItemStatusEnum.VOID.value:
        raise ConflictError("This line is already void")

    item.status = OrderItemStatusEnum.VOID.value
    item.voided_by_id = user.id
    item.voided_at = utcnow()
    item.void_reason_id = reason_id
    await db.flush()

    # Voiding the last live line empties the check. Left as-is it would sit at
    # `created`/`active` with a zero total — a check that owes nothing yet is
    # still open, which is the limbo an all-void order used to show. So cascade
    # to a check void, exactly as if the cashier had voided the whole check: the
    # order becomes VOID + cancelled. Money-safe — only when nothing is held; a
    # check carrying a payment keeps the line void and leaves the explicit void
    # flow (which refunds first) to end it.
    order = await get_order(db, order.id)
    if (
        all(line.status == OrderItemStatusEnum.VOID.value for line in order.items)
        and _net_paid(order) == 0
    ):
        return await _void_open_check(db, order=order, user=user, reason_id=reason_id)
    order = await recalculate(db, order)
    # A payment already covers more than the check now costs. Letting the void
    # through would leave the shop holding money for food it is not serving —
    # and the settled-order sweep would then close the check as fully paid, so
    # nobody would ever be prompted to give it back. Common once a check can be
    # part-paid and still edited (pay-later checks), so refused outright: the
    # request rolls back and the line stays live until the payment is refunded.
    if _net_paid(order) > money(order.total):
        raise ConflictError(
            "A payment already covers this item. Refund the payment before voiding it."
        )
    return order


async def return_item(
    db: AsyncSession,
    *,
    order: Order,
    item_id: uuid.UUID,
    quantity: int,
    user: User,
    reason_id: uuid.UUID | None = None,
) -> Order:
    """Return part or all of a line after the order is closed."""
    _assert_counter_check(order)
    item = next((i for i in order.items if i.id == item_id), None)
    if item is None:
        raise NotFoundError("Order item not found")
    already = item.returned_quantity or 0
    if quantity < 1 or already + quantity > item.quantity:
        raise BadRequestError(
            f"Cannot return {quantity}; only {item.quantity - already} remain"
        )

    item.returned_quantity = already + quantity
    item.void_reason_id = reason_id
    item.voided_by_id = user.id
    if item.returned_quantity >= item.quantity:
        item.status = OrderItemStatusEnum.RETURNED.value
    await db.flush()
    return await recalculate(db, order)


# ─── Discounts and charges ────────────────────────────────────────────────────


async def apply_discount(
    db: AsyncSession,
    *,
    order: Order,
    user: User,
    name: str,
    is_percentage: bool,
    value: Decimal,
    source: str = DiscountSourceEnum.OPEN.value,
    order_item_id: uuid.UUID | None = None,
    reference_id: uuid.UUID | None = None,
) -> Order:
    _assert_open(order)
    _assert_counter_check(order)

    # Authority. The till applies exactly one kind of discount by hand: an
    # `open` one, typed in and gated on `pos.discounts.open`. Everything else on
    # `order_discounts` is written by the promotion engine (`promotion`) — the
    # auto discount and the coupon picked with `PUT .../coupon` — and a client
    # sending either label would forge a row the engine and the reports read as
    # auto-managed, so both are refused here.
    if source == DiscountSourceEnum.PROMOTION.value:
        raise BadRequestError(
            "A promotion is applied by the register itself and cannot be set "
            "at the till"
        )
    if source != DiscountSourceEnum.OPEN.value:
        raise BadRequestError(
            "A coupon is selected with PUT /pos/orders/{id}/coupon, not applied "
            "as a discount"
        )

    if is_percentage and not (0 < value <= 1):
        raise BadRequestError("Percentage discounts are fractions between 0 and 1")
    if not is_percentage and value <= 0:
        raise BadRequestError("Discount amount must be positive")

    # One discount per scope — re-applying replaces rather than stacks, which is
    # what cashiers expect when they correct a mistake.
    for existing in list(order.order_discounts):
        if existing.order_item_id == order_item_id:
            await db.delete(existing)
    await db.flush()

    db.add(
        OrderDiscount(
            order_id=order.id,
            order_item_id=order_item_id,
            source=source,
            name=name,
            reference_id=reference_id,
            is_percentage=is_percentage,
            value=value,
            amount=Decimal("0"),  # filled by recalculate
            applied_by_id=user.id,
        )
    )
    await db.flush()
    return await recalculate(db, order)


async def remove_discount(
    db: AsyncSession, *, order: Order, discount_id: uuid.UUID
) -> Order:
    _assert_open(order)
    _assert_counter_check(order)
    discount = next((d for d in order.order_discounts if d.id == discount_id), None)
    if discount is None:
        raise NotFoundError("Discount not found on this order")
    await db.delete(discount)
    await db.flush()
    return await recalculate(db, order)


async def set_coupon(
    db: AsyncSession,
    *,
    order: Order,
    promotion_id: uuid.UUID,
    employee_code: str | None = None,
) -> Order:
    """Select a coupon-mode promotion on an open counter check, and re-price.

    Refused (422) unless the promotion runs as a coupon at this order's branch.
    Eligibility *now* (min spend, schedule) is not a precondition: an ineligible
    coupon stays selected and simply isn't applied until the check qualifies —
    see `promotion_rules.choose`. One coupon per order; selecting another
    replaces it.

    An `employee` coupon also needs `employee_code`, checked here in full
    (`employee_code_service.check`, 422 in the cashier's words) and recorded
    on the order as whose discount it is. Any other coupon clears that.
    """
    _assert_open(order)
    _assert_counter_check(order)
    promo = await db.get(Promotion, promotion_id)
    mode = (
        promo.applies_at(order.branch_id)
        if promo is not None and promo.deleted_at is None and promo.is_active
        else None
    )
    if mode not in ("coupon", "employee"):
        raise UnprocessableError(
            "That promotion is not available as a coupon at this branch"
        )
    if mode == "employee":
        branch = await db.get(Branch, order.branch_id)
        checked = await employee_code_service.check(
            db,
            raw_code=employee_code,
            promotion=promo,
            branch=branch,
            business_date=order.business_date,
            exclude_order_id=order.id,
        )
        order.employee_code_user_id = checked.user.id
    else:
        order.employee_code_user_id = None
    order.applied_coupon_promotion_id = promo.id
    await db.flush()
    return await recalculate(db, order)


async def clear_coupon(db: AsyncSession, *, order: Order) -> Order:
    """Deselect the check's coupon (idempotent), and re-price — the auto
    promotion, if any, comes back. An employee code goes with it."""
    _assert_open(order)
    _assert_counter_check(order)
    order.applied_coupon_promotion_id = None
    order.employee_code_user_id = None
    await db.flush()
    return await recalculate(db, order)


async def apply_charge(
    db: AsyncSession,
    *,
    order: Order,
    charge_id: uuid.UUID | None = None,
    name: str | None = None,
    charge_type: str = "fixed",
    value: Decimal = Decimal("0"),
) -> Order:
    _assert_open(order)
    _assert_counter_check(order)

    if charge_id is not None:
        charge = await db.get(Charge, charge_id)
        if charge is None or charge.deleted_at is not None:
            raise BadRequestError("Charge not found")
        if order.order_type and not charge.applies_to(order.order_type):
            raise ConflictError(
                f"{charge.name} does not apply to {order.order_type} orders"
            )
        name, charge_type, value = charge.name, charge.type, Decimal(str(charge.value))

    if not name:
        raise BadRequestError("An open charge needs a name")

    db.add(
        OrderCharge(
            order_id=order.id,
            charge_id=charge_id,
            name=name,
            type=charge_type,
            value=value,
            amount=Decimal("0"),  # filled by recalculate
        )
    )
    await db.flush()
    return await recalculate(db, order)


# ─── Repricing ────────────────────────────────────────────────────────────────


def _cap(discount: OrderDiscount) -> Decimal | None:
    """A discount row's cap as `pos_pricing` takes it (None = uncapped)."""
    cap = getattr(discount, "maximum_amount", None)
    return None if cap is None else Decimal(str(cap))


async def recalculate(
    db: AsyncSession,
    order: Order,
    *,
    at: datetime | None = None,
    ctx: counter_pricing.PricingContext | None = None,
) -> Order:
    """
    Re-price the order from its lines and persist every derived total.

    `at` is the instant the promotion schedules are read at (default: now).

    `ctx` is a local-first counter config bundle (`counter_bundle_service`).
    Without it — every caller but the counter ingest — this reads its inputs from
    the database exactly as it always has. With it, every *pricing input* comes
    from the bundle instead: the cash-rounding step, the counter entity's VAT
    registration, each product's tax group / category / non-revenue flag, the
    tax groups themselves, the promotions and the shop's time zone. That is what
    lets a sale the register priced offline be re-priced here against exactly
    what the register saw (`counter_pricing.price_check` is the same arithmetic
    as a pure function, and the golden vectors pin the two together).

    This is the single writer of money on an order — no other function sets
    subtotal, tax or total, so the invariant
    `total_excl_tax + tax + rounding == total` holds by construction.
    """
    order = await get_order(db, order.id)

    entity = None
    if ctx is None:
        settings = await _settings(db)
        rounding_step = Decimal(str(settings.cash_rounding_step or 0))
        # The legal entity this counter check trades under. A branch whose
        # counter is not VAT-registered (Barsha → Najm AlShamal) zeroes the tax
        # below; the resolved entity is stamped so the receipt and reports read
        # its brand/TRN.
        entity = await tax_identity_service.resolve(
            db,
            branch_id=getattr(order, "branch_id", None),
            source=getattr(order, "source", None),
        )
        entity_registered = tax_identity_service.is_vat_registered(entity)
    else:
        rounding_step = Decimal(str(ctx.rounding_step or 0))
        entity_registered = ctx.vat_registered

    # Standing promotions (e.g. "every counter order is 15% off") add or remove
    # their order-level discount here, before the basket is priced, so the saving
    # tracks the lines as they change. Idempotent, and a no-op unless a promotion
    # actually qualifies — see `auto_promotion_service`.
    await auto_promotion_service.sync_auto_discounts(db, order, at=at, ctx=ctx)

    live_items = [
        i
        for i in order.items
        if (i.status or OrderItemStatusEnum.ACTIVE.value)
        != OrderItemStatusEnum.VOID.value
    ]

    per_item_discounts: dict[uuid.UUID, list[OrderDiscount]] = {}
    order_level: OrderDiscount | None = None
    for discount in order.order_discounts:
        if discount.order_item_id is None:
            order_level = discount
        else:
            per_item_discounts.setdefault(discount.order_item_id, []).append(discount)

    tax_cache: dict[uuid.UUID | None, tuple[Decimal, str, str | None, bool]] = {}
    lines: list[LineInput] = []
    for item in live_items:
        if ctx is None:
            product = (
                await db.get(Product, item.product_id) if item.product_id else None
            )
            tax_group_id = getattr(product, "tax_group_id", None) if product else None
            if tax_group_id not in tax_cache:
                tax_cache[tax_group_id] = await _resolve_tax(db, tax_group_id)
            rate, tax_name, tax_id, inclusive = tax_cache[tax_group_id]
            is_non_revenue = bool(product and product.is_non_revenue)
        else:
            bundled = ctx.tax_for(item.product_id)
            rate, tax_name, tax_id, inclusive = (
                bundled.rate,
                bundled.name,
                bundled.tax_id,
                bundled.inclusive,
            )
            is_non_revenue = ctx.facts_for(item.product_id).is_non_revenue
        # A branch trading this channel under a non-VAT-registered license
        # charges no VAT: the rate goes to zero, and because the price is
        # inclusive the customer's total is unchanged (`split_inclusive_tax(x,0)
        # -> (x,0)`). `calculate_order` then emits no tax row for the line.
        # (`counter_pricing.effective_tax` — the one rule, shared.)
        rate = counter_pricing.effective_tax(
            counter_pricing.TaxTuple(rate, tax_name, tax_id, inclusive),
            entity_registered,
        ).rate

        lines.append(
            LineInput(
                quantity=item.quantity,
                unit_price=Decimal(str(item.base_price)),
                options_price=Decimal(str(item.options_price)),
                tax_rate=rate,
                tax_is_inclusive=inclusive,
                tax_id=tax_id,
                tax_name=tax_name,
                returned_quantity=item.returned_quantity or 0,
                is_non_revenue=is_non_revenue,
                discounts=[
                    DiscountInput(
                        name=d.name,
                        source=d.source,
                        is_percentage=d.is_percentage,
                        value=Decimal(str(d.value)),
                        maximum_amount=_cap(d),
                    )
                    for d in per_item_discounts.get(item.id, [])
                ],
            )
        )

    charge_inputs: list[ChargeInput] = []
    for charge in order.order_charges:
        # A charge carries its own tax group — a service charge and a delivery
        # fee are not necessarily rated the same, and `Charge.tax_group_id` is
        # where that is configured. This used to read `tax_cache.get(None, ...)`,
        # whose only possible value is the "No tax" tuple `_resolve_tax(None)`
        # returns, so *every* charge was zero-rated unconditionally. The pricing
        # engine handles charge tax correctly and the unit tests pass it an
        # explicit rate, so the tests stayed green while production
        # under-declared VAT on every service and delivery charge it took.
        charge_tax_group_id = None
        if charge.charge_id is not None:
            configured = await db.get(Charge, charge.charge_id)
            charge_tax_group_id = getattr(configured, "tax_group_id", None)
        if charge_tax_group_id not in tax_cache:
            tax_cache[charge_tax_group_id] = await _resolve_tax(db, charge_tax_group_id)
        rate, tax_name, tax_id, inclusive = tax_cache[charge_tax_group_id]
        if not entity_registered:
            rate = Decimal("0")
        charge_inputs.append(
            ChargeInput(
                name=charge.name,
                type=charge.type,
                value=Decimal(str(charge.value)),
                tax_rate=rate,
                tax_is_inclusive=inclusive,
                tax_id=tax_id,
                tax_name=tax_name,
            )
        )

    totals = pos_pricing.calculate_order(
        lines,
        charges=charge_inputs,
        order_discount=(
            DiscountInput(
                name=order_level.name,
                source=order_level.source,
                is_percentage=order_level.is_percentage,
                value=Decimal(str(order_level.value)),
                maximum_amount=_cap(order_level),
            )
            if order_level
            else None
        ),
        cash_rounding_step=rounding_step,
    )

    # Write the computed amounts back onto the persisted rows.
    for item, line_total in zip(live_items, totals.lines):
        item.discount_amount = line_total.discount
        item.tax_amount = line_total.tax
        item.tax_exclusive_unit_price = line_total.unit_tax_exclusive
        item.tax_exclusive_total_price = line_total.tax_exclusive
        item.total_price = line_total.net_of_discount

        # Stamp each of the line's discounts with the amount IT actually took, not
        # the line's whole discount. Two discounts on one line stack — the second
        # applies to what the first left — so writing the line total onto both
        # made "Discounts by name" count the saving twice (F-POS-25). The
        # per-discount figures come from `_line_totals`, in the same order the
        # LineInput's discounts were built (from `per_item_discounts[item.id]`).
        item_discounts = per_item_discounts.get(item.id, [])
        for od, applied in zip(item_discounts, line_total.discount_breakdown):
            od.amount = applied

    if order_level is not None:
        order_level.amount = totals.order_discount

    for charge, amount in zip(order.order_charges, totals.charge_amounts):
        charge.amount = amount

    # Replace the tax breakdown wholesale — rates and lines may both have changed.
    for existing in list(order.order_taxes):
        await db.delete(existing)
    await db.flush()
    for tax_line in totals.taxes:
        db.add(
            OrderTax(
                order_id=order.id,
                tax_id=uuid.UUID(tax_line.tax_id) if tax_line.tax_id else None,
                name=tax_line.name,
                rate=tax_line.rate,
                taxable_amount=tax_line.taxable_amount,
                amount=tax_line.amount,
            )
        )

    order.subtotal = totals.subtotal
    order.discount_amount = totals.discount_total
    order.charges_amount = totals.charges
    order.vat_amount = totals.tax_total
    order.total_excl_vat = totals.total_excl_tax
    # `recalculate` historically never wrote `vat_rate` — the column kept its
    # 0.0500 default, correct only while every product sat in one 5% group. Now
    # a non-VAT-registered channel produces no tax rows and must read 0, not a
    # phantom 5%, so the rate is derived here like the storefront does: the one
    # bucket's exact configured rate when there is a single rate (no rounding
    # drift), the blended effective rate for a mixed basket, and zero when there
    # is no tax at all.
    order.vat_rate = counter_pricing.order_vat_rate(totals)
    order.rounding_amount = totals.rounding
    order.total = totals.total

    # Freeze the legal entity this check was issued under, so the receipt and the
    # reports read its brand/TRN/logo. With a bundle, the entity it names.
    if ctx is None:
        tax_identity_service.stamp(order, entity)
    elif ctx.legal_entity_id is not None:
        order.legal_entity_id = ctx.legal_entity_id

    await db.flush()
    return await get_order(db, order.id)


# ─── Kitchen ──────────────────────────────────────────────────────────────────


async def send_to_kitchen(db: AsyncSession, *, order: Order) -> list[KitchenTicket]:
    """
    Fire every line not yet sent, grouped into one ticket per kitchen station.
    Re-firing is safe — already-sent lines are skipped.
    """
    _assert_open(order)
    pending = [
        i
        for i in order.items
        if i.sent_to_kitchen_at is None and i.status != OrderItemStatusEnum.VOID.value
    ]
    if not pending:
        raise ConflictError("Every line has already been sent to the kitchen")

    by_flow: dict[uuid.UUID | None, list[OrderItem]] = {}
    for item in pending:
        by_flow.setdefault(item.kitchen_flow_id, []).append(item)

    now = utcnow()
    # Number the new tickets after the highest this order already has. Two fires
    # of the same check racing — a double-tapped "send", the same check fired
    # from two stations — both read the same high-water mark and pick the same next
    # number. The (order_id, sequence) unique constraint (migration 219,
    # F-POS-31) catches the loser, who re-reads the mark and retries inside a
    # savepoint so the rest of the transaction survives, the same shape
    # create_pos_order uses for check_number. Rebuilding the tickets each attempt
    # is deliberate: a savepoint rollback discards the objects it added.
    ticket_ids: list[uuid.UUID] = []
    for attempt in range(3):
        try:
            async with db.begin_nested():
                sequence = int(
                    (
                        await db.execute(
                            select(
                                func.coalesce(func.max(KitchenTicket.sequence), 0)
                            ).where(KitchenTicket.order_id == order.id)
                        )
                    ).scalar_one()
                )
                tickets: list[KitchenTicket] = []
                for flow_id, items in by_flow.items():
                    sequence += 1
                    tickets.append(
                        await _record_kitchen_ticket(
                            db,
                            order=order,
                            flow_id=flow_id,
                            items=items,
                            sequence=sequence,
                            sent_at=now,
                        )
                    )
                await db.flush()
                ticket_ids = [t.id for t in tickets]
            break
        except IntegrityError:
            if attempt == 2:
                raise

    # Re-load with items eagerly attached. The tickets were just constructed, so
    # their `items` collections are unloaded, and serialising them would trigger
    # a lazy load with no greenlet to run it on.
    refreshed = (
        (
            await db.execute(
                select(KitchenTicket)
                .where(KitchenTicket.id.in_(ticket_ids))
                .options(selectinload(KitchenTicket.items))
                .order_by(KitchenTicket.sequence)
            )
        )
        .scalars()
        .unique()
        .all()
    )
    return list(refreshed)


async def _record_kitchen_ticket(
    db: AsyncSession,
    *,
    order: Order,
    flow_id: uuid.UUID | None,
    items: list[OrderItem],
    sequence: int,
    sent_at: datetime,
    printed_at: datetime | None = None,
    origin: str = "server",
) -> KitchenTicket:
    """Write one kitchen ticket for `items` at one station, and mark them sent.

    `send_to_kitchen` fires through here (`origin="server"`); the local-first
    ingest records the dockets a register already printed (`origin="device"`,
    with the device's `sent_at` and `printed_at`). The caller owns the
    sequence and the savepoint.
    """
    ticket = KitchenTicket(
        order_id=order.id,
        kitchen_flow_id=flow_id,
        branch_id=order.branch_id,
        sequence=sequence,
        status=KitchenTicketStatusEnum.NEW.value,
        sent_at=sent_at,
        printed_at=printed_at,
        origin=origin,
    )
    db.add(ticket)
    await db.flush()
    for item in items:
        db.add(
            KitchenTicketItem(
                ticket_id=ticket.id,
                order_item_id=item.id,
                product_name=item.product_name,
                quantity=item.quantity,
                modifiers_summary=_summarise_options(item),
                notes=_ticket_notes(item),
                status=KitchenTicketStatusEnum.NEW.value,
            )
        )
        item.sent_to_kitchen_at = sent_at
    return ticket


def _summarise_options(item: OrderItem) -> str | None:
    """
    The one-line description of a line's choices, for a kitchen ticket.

    Quantities are spelled out. A mixed box reads "2 × Ferrero, Fudge"; naming
    each option once would have the kitchen pack one of each and be short by
    one brownie, with nothing on the ticket to show why.
    """
    parts: list[str] = []
    for option in item.selected_options_snapshot or []:
        name = option.get("name")
        if not name:
            continue
        quantity = int(option.get("quantity") or 1)
        parts.append(f"{quantity} × {name}" if quantity > 1 else str(name))
    return ", ".join(parts) if parts else None


def _ticket_notes(item: OrderItem) -> str | None:
    """
    Everything on this line somebody has to read, in one field.

    `KitchenTicketItem` has a single `notes` column and two things now want it:
    the cashier's instruction and the customer's message. Both are printed, so
    neither can be dropped — but they must not read as one sentence either. The
    message is labelled and quoted, because it is the one string on the ticket
    that has to be reproduced exactly, spelling and all, and a packer needs to
    see where it starts and stops.
    """
    parts: list[str] = []
    if item.kitchen_notes:
        parts.append(item.kitchen_notes.strip())
    if item.personalisation_note:
        parts.append(f'✎ Write: "{item.personalisation_note.strip()}"')
    return "\n".join(parts) if parts else None


# ─── Payment and close ────────────────────────────────────────────────────────


async def _replayed_payment(
    db: AsyncSession, order: Order, idempotency_key: str | None
) -> OrderPayment | None:
    """
    The payment a given idempotency key already produced, or `None`.

    Raises if the key was used on a different order — the same key naming two
    checks is a client bug, not a replay to wave through.
    """
    if not idempotency_key:
        return None
    existing = (
        (
            await db.execute(
                select(OrderPayment).where(
                    OrderPayment.idempotency_key == idempotency_key
                )
            )
        )
        .scalars()
        .first()
    )
    if existing is None:
        return None
    if existing.order_id != order.id:
        raise ConflictError(
            "This idempotency key was already used on a different order"
        )
    logger.info(
        "Replayed payment %s on order %s — returning the original",
        idempotency_key,
        order.order_number,
    )
    return existing


async def record_payment(
    db: AsyncSession,
    *,
    order: Order,
    user: User,
    payment_method_id: uuid.UUID,
    amount: Decimal,
    tendered: Decimal | None = None,
    tips: Decimal = Decimal("0"),
    till: Till | None = None,
    is_refund: bool = False,
    reference: str | None = None,
    idempotency_key: str | None = None,
    recorded_at: datetime | None = None,
    allow_closed_till: bool = False,
    allow_inactive_method: bool = False,
) -> OrderPayment:
    """Record one tender (or refund) against a check.

    The last three keywords are for a local-first counter sale booked after the
    fact, and each is inert when omitted: `recorded_at` stamps the tender (and
    its drawer row) with when the device took it; `allow_closed_till` lets a
    cash tender land on a till that closed before the sale synced (the caller
    restates the till's totals — `till_service.restamp_closed_till`);
    `allow_inactive_method` accepts a method switched off or removed since the
    sale, because the money already moved on it.
    """
    # A retry of a payment the server already took is not a second payment.
    # `RegisterModel.pay` is three calls over a 15-second timeout, so a
    # successful write can time out on the way back and the cashier — looking at
    # a check that still reads unpaid — takes the money again. Looked up first as
    # a cheap short-circuit, and AGAIN under the lock below: a racing terminal's
    # payment may only commit while this one waits for the row, and by then the
    # balance has already dropped, so the outstanding guard would raise on a
    # replay instead of returning the original.
    replay = await _replayed_payment(db, order, idempotency_key)
    if replay is not None:
        return replay

    # Serialise concurrent tenders on this check. `outstanding` below is read
    # from the order's own payment collection, so two terminals that both read
    # an unpaid check each take the full amount and the shop is overpaid. The
    # row lock makes the second caller wait for the first to commit; re-reading
    # through `get_order` (populate_existing) then gives it a balance that
    # already reflects the first payment, and the `amount > outstanding` guard
    # turns it back.
    await db.execute(select(Order.id).where(Order.id == order.id).with_for_update())
    order = await get_order(db, order.id)

    # Re-check the idempotency key now the lock is held: a replay that raced the
    # winner would have found nothing above, waited for the row, and must return
    # the winner rather than fall through to the outstanding guard on a balance
    # the winner already reduced.
    replay = await _replayed_payment(db, order, idempotency_key)
    if replay is not None:
        return replay

    # A voided or closed check is not something a cashier may take money into —
    # `void_order` marks the check void but leaves its `balance_due` positive, so
    # without this the drawer would happily accept cash against a cancelled sale.
    # A refund is the one payment that must still be allowed once a check is
    # settled, so it is exempt.
    if not is_refund:
        _assert_open(order)

    method = await db.get(PaymentMethod, payment_method_id)
    if method is None or (
        not allow_inactive_method
        and (method.deleted_at is not None or not method.is_active)
    ):
        raise BadRequestError("Payment method not available")

    amount = money(amount)
    if amount <= 0:
        raise BadRequestError("Payment amount must be positive")

    outstanding = order.balance_due
    if is_refund:
        net_paid = _net_paid(order)
        if amount > net_paid:
            raise ConflictError(
                f"Refund of {amount} exceeds the {net_paid} paid on this order"
            )
    elif amount > outstanding:
        raise ConflictError(
            f"Payment of {amount} exceeds the outstanding balance of {outstanding}"
        )

    tendered_amount = money(tendered if tendered is not None else amount)
    change = money(max(tendered_amount - amount, Decimal("0")))

    # Which drawer this tender lands in. Cash MUST reach a drawer or the till
    # cannot reconcile, so a cash tender with no till falls back to the cashier's
    # own open drawer and is refused when there is none — a cash payment that
    # silently skipped the ledger left the till short and the money unaccounted
    # (F-POS-15; prod had 6 such NULL-till cash rows). Non-cash tenders keep the
    # old behaviour: the passed till, else the order's.
    drawer = till
    if method.type == PaymentMethodTypeEnum.CASH.value and drawer is None:
        drawer = await till_service.get_open_till(
            db, user_id=user.id, branch_id=order.branch_id
        )
        if drawer is None:
            raise ConflictError(
                "A cash payment needs an open till. Open a drawer, or record the "
                "tender on the till it belongs to."
            )

    payment = OrderPayment(
        order_id=order.id,
        payment_method_id=method.id,
        till_id=drawer.id if drawer else order.till_id,
        user_id=user.id,
        amount=amount,
        tendered=tendered_amount,
        tips=money(tips),
        change_given=change,
        business_date=order.business_date or "",
        is_refund=is_refund,
        reference=reference,
        idempotency_key=idempotency_key,
        recorded_at=recorded_at or utcnow(),
    )
    db.add(payment)

    # Two calls carrying the same idempotency key can both clear the pre-check
    # above before either has flushed, and the partial unique index on
    # `idempotency_key` catches the loser. Take the insert in a savepoint so that
    # loss aborts only this write, then hand back the winner's row — a replayed
    # payment returns the original rather than raising (this folds in F-POS-11).
    try:
        async with db.begin_nested():
            await db.flush()
    except IntegrityError:
        if idempotency_key:
            winner = (
                (
                    await db.execute(
                        select(OrderPayment).where(
                            OrderPayment.idempotency_key == idempotency_key
                        )
                    )
                )
                .scalars()
                .first()
            )
            if winner is not None:
                logger.info(
                    "Payment %s raced its own idempotency key on order %s — "
                    "returning the winner",
                    idempotency_key,
                    order.order_number,
                )
                return winner
        raise

    # Stamp the order's tender so the console and reports read true — a counter
    # order used to leave `payment_method` empty ("unknown") even though the
    # cashier picked a method, because it lived only on the OrderPayment rows. A
    # real (non-refund) payment sets it to the method's type; a second payment of a
    # different type marks the sale `mixed` rather than overwriting the first.
    if not is_refund:
        if order.payment_method and order.payment_method not in ("", method.type):
            order.payment_method = "mixed"
        else:
            order.payment_method = method.type

    # Cash movements must hit the drawer ledger, or the till will not reconcile.
    # What stays in the drawer is `amount`: the customer hands over `tendered`
    # and takes `change` back, and tendered - change == amount by construction.
    # Recording amount - change would understate every over-tendered sale and
    # can even go negative.
    if method.type == PaymentMethodTypeEnum.CASH.value:
        # `drawer` is guaranteed above: a cash tender either carries a till or
        # resolves the cashier's open one, or the payment was refused.
        await till_service.add_drawer_operation(
            db,
            till=drawer,
            user=user,
            op_type=(
                DrawerOperationTypeEnum.RETURN.value
                if is_refund
                else DrawerOperationTypeEnum.SALES.value
            ),
            amount=amount,
            order_id=order.id,
            notes=f"Order {order.order_number}",
            recorded_at=recorded_at,
            allow_closed_till=allow_closed_till,
        )

    if tips:
        order.tips_amount = money(Decimal(str(order.tips_amount)) + money(tips))

    await db.flush()
    await db.refresh(payment)
    return payment


async def close_order(
    db: AsyncSession,
    *,
    order: Order,
    user: User,
    closed_at: datetime | None = None,
) -> Order:
    """Close a fully-settled check and release its table.

    `closed_at` is when the check was actually closed — a local-first counter
    sale syncs after the fact and keeps the device's close time on the order
    and its status events. Default: now.
    """
    order = await get_order(db, order.id)
    _assert_open(order)

    # The balance guard is POSITIVE: a check that still owes money does not
    # close. The one exception is an order that settled at its own channel — an
    # `online` order paid at the gateway, an `aggregator` order paid to the
    # marketplace — neither of which writes an `OrderPayment`, so `balance_due`
    # is the whole total for its entire life and blocking on it is exactly why an
    # online check could never close. `_close_balance_blocked` folds both facts
    # in: it blocks a `cashier` check with money still owed, and lets an
    # externally-settled online/aggregator order (reached through an `attach_*`
    # path) through. Phrasing it the other way round — "only block a cashier
    # check" — is what let a register mint a `source="online"` check and close it
    # for free; the schema now also refuses to open a non-cashier check.
    # Collecting a store-pickup order (`mark_collected`) closes through here, so
    # the guard has to know the difference.
    if _close_balance_blocked(order):
        raise ConflictError(f"Order still has {order.balance_due} outstanding")

    order.pos_status = PosOrderStatusEnum.CLOSED.value
    # Stamp the close time in the SAME breath as `pos_status='closed'`, before
    # the transitions below. `ck_orders_closed_has_closed_at` (migration 141)
    # rejects any row that is `closed` with a null `closed_at`, and the CONFIRMED
    # transition runs the inventory acceptance whose first SELECT triggers a
    # SQLAlchemy autoflush. Setting `closed_at` only after the transitions let
    # that autoflush write the half-finished `(closed, null)` row, the constraint
    # rejected it, and the whole close rolled back — leaving every counter sale
    # stranded at `created` (paid, no receipt) from the day the constraint and
    # branch inventory shipped together. The two must move as one.
    order.closer_id = user.id
    order.closed_at = closed_at or utcnow()
    # A counter sale lives at `created` until the till settles it; closing is
    # its confirmation. `on_invalid="skip"` covers the other thing a register
    # closes: an online order being handed over, which is already `confirmed`
    # — or already `packed`, which closing must not walk backwards. This used
    # to force-write `"confirmed"` from any state at all, which is exactly the
    # regression the skip refuses.
    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note="check closed",
        at=closed_at,
    ):
        await order_lifecycle.transition(
            db, order, OrderStatusEnum.CONFIRMED, on_invalid="skip"
        )

    # A counter sale is collected the instant it is paid for — the customer is
    # standing at the till with the box — so closing a cashier check takes it
    # all the way to `delivered`, rendered "Collected" since every counter order
    # is pickup. An online order closed at the counter as a hand-over is left
    # where it is: its delivery lifecycle is driven by the courier/admin, so the
    # guard on `source` and `on_invalid="skip"` keep this from jumping it ahead.
    if order.source == OrderSourceEnum.CASHIER.value:
        with acting_as(
            StatusSourceEnum.POS.value,
            actor_id=user.id,
            actor_label=user.email,
            note="counter collected",
            at=closed_at,
        ):
            await order_lifecycle.transition(
                db, order, OrderStatusEnum.DELIVERED, on_invalid="skip"
            )

    for item in order.items:
        if item.status == OrderItemStatusEnum.ACTIVE.value:
            item.status = OrderItemStatusEnum.CLOSED.value

    await _release_table(db, order)
    await db.flush()

    # The counter's total is only final at close — lines get added, voided and
    # discounted right up to it — so this is where the order's fees get stamped
    # rather than at open. A cash sale stamps a zero payment fee, which is the
    # true answer and not the "we do not know" a null would claim.
    #
    # Imported here rather than at the top because `order_fees` reads
    # `order_pricing`, which imports this module: a module-level import closes
    # the cycle and the whole application fails to start. Same reason, and same
    # shape, as the deferred imports elsewhere in this package.
    from app.services.orders import order_fees

    await order_fees.stamp(db, order)

    # Consume recipe ingredients after the order is marked closed. Expected
    # inventory-domain failures are savepoint-atomic and recorded as sequenced
    # no-movement exceptions; an actual database failure must roll this request
    # back rather than commit a closed order with no durable source event.
    await inventory_service.deplete_for_order(db, order=order, user=user)

    return await get_order(db, order.id)


async def _refund_all_payments(db: AsyncSession, *, order: Order, user: User) -> None:
    """
    Give back everything still held on a check, tender by tender, so a post-sale
    void nets to zero.

    Each refund goes back on the method it was taken on — cash to the drawer
    (which must therefore be open), a card refund recorded against the card —
    and is capped at what is still held, so a sale a cashier already part-
    refunded by hand is not over-returned. The idempotency key is per tender so
    a replayed void cannot stack a second set of refunds. The card refund is a
    recorded `OrderPayment`, not a gateway call: at the counter the physical
    refund is the cashier's action on the card terminal, and this books it.
    """
    remaining = _net_paid(order)
    if remaining <= 0:
        return
    # Snapshot the real tenders before `record_payment` adds refund rows to the
    # same collection under us.
    tenders = [p for p in order.payments if not p.is_refund]
    for tender in tenders:
        if remaining <= 0:
            break
        take = money(min(money(tender.amount), remaining))
        if take <= 0:
            continue
        await record_payment(
            db,
            order=order,
            user=user,
            payment_method_id=tender.payment_method_id,
            amount=take,
            is_refund=True,
            reference="Void refund",
            # Keyed off the tender's own id so a replayed void cannot stack a
            # second refund. Kept short: `order_payments.idempotency_key` is
            # varchar(64), and a "void:{order}:refund:{tender}" form overran it.
            idempotency_key=f"void-refund:{tender.id}",
        )
        remaining = money(remaining - take)


async def _finish_void(
    db: AsyncSession, *, order: Order, user: User, reason_id: uuid.UUID | None
) -> Order:
    """The shared tail of every check void: stamp the void, mark every line void,
    free the table and reprice to nothing. The caller has already moved the order
    through the lifecycle (and, for a post-sale void, refunded and restocked)."""
    order.voided_at = utcnow()
    order.void_reason_id = reason_id
    order.closer_id = user.id
    for item in order.items:
        item.status = OrderItemStatusEnum.VOID.value
        item.voided_by_id = user.id
        item.voided_at = utcnow()

    await _release_table(db, order)
    await db.flush()
    # Re-price with every line now void: the check's `balance_due` used to stay
    # at the full total after a void, which is a positive balance held against a
    # cancelled sale. `recalculate` reprices from the (now empty) live lines, so
    # the voided check owes nothing.
    return await recalculate(db, order)


async def _void_open_check(
    db: AsyncSession, *, order: Order, user: User, reason_id: uuid.UUID | None
) -> Order:
    """Void an OPEN counter check: cancel it through the lifecycle, then finish.

    The caller has already confirmed the check is open and holds no money — an
    open check consumed no inventory and took no payment, so there is nothing to
    restock or refund, unlike the post-sale void in ``void_order``.
    """
    # Register-side ending first, so `transition`'s own pairing finds it done.
    order.pos_status = PosOrderStatusEnum.VOID.value
    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note="check voided",
    ):
        await order_lifecycle.transition(
            db,
            order,
            OrderStatusEnum.CANCELLED,
            on_invalid="skip",
        )
    return await _finish_void(db, order=order, user=user, reason_id=reason_id)


async def void_order(
    db: AsyncSession, *, order: Order, user: User, reason_id: uuid.UUID | None = None
) -> Order:
    order = await get_order(db, order.id)

    # A CLOSED counter sale is the one order that can be voided after it is done:
    # the customer changed their mind once the sale was already rung off and
    # collected. It is a different operation from voiding an open check — the
    # money has to go back and the ingredients the sale consumed have to be put
    # back on the shelf — so it takes its own path here. Everything else (an open
    # draft/active check, or an attached online order) keeps the original rules.
    post_sale = (
        order.pos_status == PosOrderStatusEnum.CLOSED.value
        and order.source == OrderSourceEnum.CASHIER.value
    )

    if post_sale:
        # Give the money back first: a full refund of whatever is still held,
        # which nets the check to zero — the same zero-balance state a plain void
        # requires — before the void proceeds.
        await _refund_all_payments(db, order=order, user=user)
    else:
        _assert_open(order)
        # What blocks a void is money still held against the order, not the fact
        # that money once moved. Testing for payment rows means an order that has
        # been fully refunded — net zero, nothing owed to anyone — can never be
        # voided, and the refund itself is a payment row, so following the
        # error's own instruction leaves the cashier exactly where they started.
        if _net_paid(order) != 0:
            raise ConflictError("This order has payments — refund them before voiding")

    # The register-side ending first, so `transition`'s own pairing (which
    # voids any check still open) finds the work already done.
    order.pos_status = PosOrderStatusEnum.VOID.value
    # Cancelling through the lifecycle brings the cancellation's consequences
    # with it: an attached online order gets its claimed stock back and its
    # card payment refunded — both of which voiding at the till used to skip.
    #
    # For a post-sale counter void the order sits at `delivered` ("Collected"),
    # which the map lets reach `cancelled` only through the admin `extra_from`
    # hatch — so this caller names it, exactly as the console does. The
    # cancellation logs a disposition-required exception against the consumed
    # inventory, which the restock below resolves.
    #
    # `on_invalid="skip"`: the map does not let a packed *online* order be
    # cancelled — that is the console's call, with a refund conversation attached
    # — so a till voiding one ends the *check* while the web order keeps its
    # status for an admin to settle.
    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note="check voided",
    ):
        await order_lifecycle.transition(
            db,
            order,
            OrderStatusEnum.CANCELLED,
            extra_from=(OrderStatusEnum.DELIVERED,) if post_sale else (),
            on_invalid="skip",
        )

    # Put the ingredients a completed counter sale consumed back on the shelf.
    # An open check consumed nothing, so this is only for the post-sale void.
    if post_sale:
        await inventory_service.restock_for_void(db, order=order, user=user)

    # Belt to the `_assert_open` guard's braces on `record_payment`: the shared
    # tail reprices the now-empty check to a zero balance.
    return await _finish_void(db, order=order, user=user, reason_id=reason_id)


async def split_order(
    db: AsyncSession,
    *,
    order: Order,
    user: User,
    item_ids: list[uuid.UUID],
) -> tuple[Order, Order]:
    """
    Move some lines onto a new check, for a table that wants to pay separately.

    The new check inherits the table, so both halves stay seated, and points
    back at the original through `original_order_id` so the pair can be traced
    after the fact. Order-level discounts and charges are deliberately not
    carried across: they were negotiated against a basket that no longer
    exists, and apportioning them silently would change what each guest owes.
    The cashier re-applies them to whichever check should bear them.
    """
    _assert_open(order)
    _assert_counter_check(order)
    if order.payments:
        raise ConflictError("Take the split before any payment is recorded")

    wanted = set(item_ids)
    if not wanted:
        raise BadRequestError("Choose at least one item to move")

    moving = [i for i in order.items if i.id in wanted]
    if len(moving) != len(wanted):
        raise BadRequestError("Some of those items are not on this check")
    if len(moving) == len(order.items):
        raise BadRequestError("Move fewer items — a split cannot empty the check")

    branch = await db.get(Branch, order.branch_id, options=branch_joined_loads())
    child = await open_order(
        db,
        branch=branch,
        user=user,
        order_type=order.order_type,
        till=await db.get(Till, order.till_id) if order.till_id else None,
        device_id=order.device_id,
        # Both checks stay on the table; it is one party, not two seatings.
        table_id=order.table_id,
        guests=1,
        customer_name=order.customer_name,
        customer_phone=order.customer_phone,
    )
    child.original_order_id = order.id

    for item in moving:
        item.order_id = child.id
    await db.flush()

    return await recalculate(db, await get_order(db, order.id)), await recalculate(
        db, await get_order(db, child.id)
    )


async def join_orders(
    db: AsyncSession, *, target: Order, source: Order, user: User
) -> Order:
    """
    Merge `source` into `target` — one table, one bill.

    The source is marked `joined` rather than deleted so the check number it
    burned stays accounted for; a gap in the sequence is the kind of thing an
    auditor asks about.
    """
    _assert_open(target)
    _assert_open(source)
    if target.id == source.id:
        raise BadRequestError("Cannot join a check to itself")
    if source.payments or target.payments:
        raise ConflictError("Join before either check takes a payment")
    if source.branch_id != target.branch_id:
        raise BadRequestError("Checks are at different branches")
    # A website order's lines carry things a join would quietly break: the
    # stock they claimed at checkout, the payment session opened against their
    # total, and the emails keyed to their order number. Moving them onto
    # another check leaves all three pointing at a cancelled shell.
    if OrderSourceEnum.ONLINE.value in (source.source, target.source):
        raise ConflictError("Website orders cannot be joined to another check")

    for item in list(source.items):
        item.order_id = target.id
    source.pos_status = PosOrderStatusEnum.JOINED.value
    # The guards above keep the cancellation's consequences inert here: no
    # payments means nothing to refund, and only counter sales can be joined,
    # so there is no checkout-claimed stock to release.
    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note=f"joined into {target.order_number}",
    ):
        await order_lifecycle.transition(
            db, source, OrderStatusEnum.CANCELLED, on_invalid="skip"
        )
    source.original_order_id = target.id
    source.closer_id = user.id
    source.closed_at = utcnow()
    target.guests = (target.guests or 1) + (source.guests or 0)

    # Only free the table if the source was sitting somewhere else; the target
    # may well be on the same one.
    if source.table_id and source.table_id != target.table_id:
        await _release_table(db, source)

    await db.flush()
    await recalculate(db, await get_order(db, source.id))
    return await recalculate(db, await get_order(db, target.id))


async def change_table(
    db: AsyncSession, *, order: Order, table_id: uuid.UUID | None
) -> Order:
    """Move an open check to another table, or off the floor entirely.

    Dine-in was retired — every counter order is now `pickup`, so no check ever
    sits at a table. The route and the register's latent `moveToTable` still
    resolve here, so this stays as a guard that always refuses rather than
    silently reintroducing table service for pickup checks.
    """
    _assert_open(order)
    raise BadRequestError("Only a dine-in check sits at a table")


async def park_order(db: AsyncSession, *, order: Order) -> Order:
    """
    Set a check aside without closing it.

    A queue forms, the customer is still deciding, and the till is needed for
    the person behind them. The table stays held — the party has not left —
    and the lines already fired stay fired, because the kitchen has started
    them.
    """
    _assert_open(order)
    if order.payments:
        raise ConflictError("Cannot park a check that already has a payment")
    order.pos_status = PosOrderStatusEnum.DRAFT.value
    await db.flush()
    return await get_order(db, order.id)


async def resume_order(db: AsyncSession, *, order: Order) -> Order:
    """Bring a parked check back to the register."""
    if order.pos_status != PosOrderStatusEnum.DRAFT.value:
        raise ConflictError("That check is not parked")
    order.pos_status = PosOrderStatusEnum.ACTIVE.value
    await db.flush()
    return await get_order(db, order.id)


async def _release_table(db: AsyncSession, order: Order) -> None:
    if order.table_id is None:
        return
    table = await db.get(PosTable, order.table_id)
    if table is not None:
        table.status = TableStatusEnum.FREE.value
