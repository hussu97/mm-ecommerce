"""
The website loyalty programme: every Nth order takes a flat amount off.

**Nothing here is stored progress.** A customer's standing is counted off
`orders` each time it is asked for, so an order that is cancelled or comes back
undelivered simply stops being counted. There is no balance to reverse, and so
none that can be reversed twice or forgotten.

**The arithmetic is a balance.** Every order that counts adds one; every order
that took the reward also spends what the reward cost when it was given
(`orders.loyalty_orders_required`). The next order takes the reward when
`balance + 1` reaches the number required. Three things follow, all wanted:

* The reward never expires. Use a promo code on the 4th order and the balance
  stays at 4, so the 5th takes it.
* Cancelling an earlier order after its reward was used leaves the balance
  short, so the next reward is one order further away.
* Changing the terms does not re-price rewards already used.

**Who is who is the phone number**, as the shop asked: guests order without an
account, and the number is the one thing every website order carries.

**What counts** is a website order the shop accepted and did not lose. An order
that was delivered still counts if it is refunded afterwards. That has to be
read off `delivered_at`, because a full refund moves a delivered order to
`cancelled`.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import advisory_lock
from app.core.money import money, to_decimal
from app.core.phone import normalise_phone, phone_identities
from app.core.trading_hours import DELIVERY_TIMEZONE
from app.models.base import utcnow
from app.models.loyalty import LoyaltySettings
from app.models.order import Order, OrderStatusEnum
from app.models.pos_order import OrderSourceEnum
from app.schemas.loyalty import (
    CustomerLoyalty,
    LoyaltyProgramResponse,
    LoyaltyStatus,
)

__all__ = [
    "LoyaltyQuote",
    "customer_standings",
    "for_order",
    "get_settings",
    "known_phone",
    "live_settings",
    "program",
    "quote",
    "start_moment",
]

TZ = ZoneInfo(DELIVERY_TIMEZONE)
ZERO = Decimal("0.00")

#: Accepted and still on its way to, or with, the customer. `created` is absent
#: (nothing has been paid) and so is `undelivered`, which rejoins by itself if
#: the box goes out again.
_COUNTED_STATUSES = (
    OrderStatusEnum.CONFIRMED,
    OrderStatusEnum.ARRIVED_AT_POS,
    OrderStatusEnum.PACKED,
    OrderStatusEnum.OUT_FOR_DELIVERY,
    OrderStatusEnum.DELIVERED,
)


@dataclass(frozen=True)
class LoyaltyQuote:
    """What the programme makes of an order that has not been placed yet."""

    #: Null when the programme is not running or the number is not one.
    status: LoyaltyStatus | None = None
    discount: Decimal = ZERO
    #: What the reward costs, to stamp on the order. Null when none applies.
    orders_required: int | None = None


# ── The terms ─────────────────────────────────────────────────────────────────


async def get_settings(db: AsyncSession) -> LoyaltySettings | None:
    """The one settings row (migration 340 seeds it)."""
    return (
        (
            await db.execute(
                select(LoyaltySettings).order_by(LoyaltySettings.created_at).limit(1)
            )
        )
        .scalars()
        .first()
    )


def start_moment(settings: LoyaltySettings) -> datetime:
    """Midnight on the shop's clock at the start of `starts_on`."""
    return datetime.combine(settings.starts_on, time.min, tzinfo=TZ)


async def live_settings(db: AsyncSession) -> LoyaltySettings | None:
    """The terms while the programme is switched on and has started."""
    settings = await get_settings(db)
    if settings is None or not settings.is_active:
        return None
    return settings if start_moment(settings) <= utcnow() else None


async def program(db: AsyncSession) -> LoyaltyProgramResponse | None:
    """What the storefront may advertise, or None when there is nothing to."""
    settings = await live_settings(db)
    return LoyaltyProgramResponse.model_validate(settings) if settings else None


# ── The count ─────────────────────────────────────────────────────────────────


def _scope(settings: LoyaltySettings) -> tuple:
    """Which rows the programme counts, as WHERE clauses."""
    return (
        Order.source == OrderSourceEnum.ONLINE.value,
        Order.created_at >= start_moment(settings),
        or_(
            Order.status.in_(_COUNTED_STATUSES),
            Order.delivered_at.is_not(None),
        ),
    )


def _balance_column():
    """Orders counted, less what the rewards among them cost."""
    spent = case(
        (Order.loyalty_discount_amount > 0, Order.loyalty_orders_required), else_=0
    )
    return func.count(Order.id) - func.coalesce(func.sum(spent), 0)


async def _balance(
    db: AsyncSession,
    settings: LoyaltySettings,
    phone: str,
    *,
    excluding: uuid.UUID | None = None,
) -> int:
    stmt = select(_balance_column()).where(
        Order.customer_phone.in_(phone_identities(phone)), *_scope(settings)
    )
    if excluding is not None:
        stmt = stmt.where(Order.id != excluding)
    return int(await db.scalar(stmt) or 0)


def _orders_left(required: int, balance: int) -> int:
    """Orders still to place until the discounted one, itself included."""
    return max(1, required - balance)


# ── Before the order ──────────────────────────────────────────────────────────


async def quote(
    db: AsyncSession,
    *,
    phone: str | None,
    subtotal: Decimal,
    promo_applied: bool,
    lock: bool = False,
) -> LoyaltyQuote:
    """
    What the programme gives an order placed now under this number.

    One function for the basket, the preview and the order itself, which is what
    keeps the discount shown and the discount charged the same.

    `lock=True` is order creation. A reward about to be handed out is serialised
    per phone number until the order commits and counted again under the lock, so
    two checkouts at the same moment cannot both spend one reward. An unpaid
    card order holds nothing: the customer who walked away from the payment page
    and started again keeps the reward. If both are paid after all, the second
    is spent from the balance and earned back before the next one.
    """
    number = normalise_phone(phone)
    if not number:
        return LoyaltyQuote()
    settings = await live_settings(db)
    if settings is None:
        return LoyaltyQuote()

    required = settings.orders_required
    balance = await _balance(db, settings, number)
    if lock and not promo_applied and balance + 1 >= required:
        async with advisory_lock.held_for_request(db, _lock_key(number)):
            balance = await _balance(db, settings, number)

    after = balance + 1
    earned = after >= required
    discount = ZERO
    if earned and not promo_applied:
        # Goods only, and never more than they cost: no fee is ever paid for by
        # the reward, and no total goes below its fees.
        discount = min(money(settings.reward_amount), max(ZERO, money(subtotal)))
    applied = discount > 0
    if applied:
        after -= required

    status = LoyaltyStatus(
        orders_required=required,
        reward_amount=float(settings.reward_amount),
        completed=required if earned else max(0, after),
        orders_left=_orders_left(required, after),
        reward_applied=applied,
        reward_saved=earned and promo_applied,
        discount_amount=float(discount),
    )
    return LoyaltyQuote(
        status=status,
        discount=discount,
        orders_required=required if applied else None,
    )


def _lock_key(number: str) -> int:
    digest = hashlib.sha256(f"loyalty:{number}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


async def known_phone(
    db: AsyncSession, *, given: str | None, user_id: uuid.UUID | None, own: str | None
) -> str | None:
    """
    The number to count under when the basket is not sure of one.

    The browser's first, then the account's, then the one on this account's
    latest website order — a customer who signed up without a number has still
    given one every time they ordered.
    """
    for candidate in (given, own):
        if normalise_phone(candidate):
            return candidate
    if user_id is None:
        return None
    return await db.scalar(
        select(Order.customer_phone)
        .where(
            Order.user_id == user_id,
            Order.source == OrderSourceEnum.ONLINE.value,
            Order.customer_phone.is_not(None),
        )
        .order_by(Order.created_at.desc())
        .limit(1)
    )


# ── After the order ───────────────────────────────────────────────────────────


async def for_order(db: AsyncSession, order: Order) -> LoyaltyStatus | None:
    """
    Where the customer stands with this order counted, for the confirmation
    page and the emails. None where the order does not count.

    This order is added in from the object in hand rather than counted in SQL:
    the caller has often just changed its status and not flushed yet. A
    `created` order is counted as placed, because a card customer reaches the
    confirmation page before the gateway's webhook does.
    """
    if order.source != OrderSourceEnum.ONLINE.value or order.created_at is None:
        return None
    if not (
        order.status in _COUNTED_STATUSES
        or order.status == OrderStatusEnum.CREATED
        or order.delivered_at is not None
    ):
        return None
    number = normalise_phone(order.customer_phone)
    if not number:
        return None
    settings = await live_settings(db)
    if settings is None or order.created_at < start_moment(settings):
        return None

    required = settings.orders_required
    discount = to_decimal(order.loyalty_discount_amount)
    applied = discount > 0
    balance = await _balance(db, settings, number, excluding=order.id) + 1
    if applied:
        balance -= order.loyalty_orders_required or required
    return LoyaltyStatus(
        orders_required=required,
        reward_amount=float(settings.reward_amount),
        completed=required if applied else min(max(0, balance), required),
        orders_left=_orders_left(required, balance),
        reward_applied=applied,
        reward_saved=not applied and balance >= required,
        discount_amount=float(discount),
    )


async def customer_standings(
    db: AsyncSession, phones: Iterable[str | None]
) -> dict[str, CustomerLoyalty]:
    """
    The loyalty columns for a page of the customer directory, keyed by the phone
    as given. One query per page, however long the page. A number with no
    website order since the programme started has no entry.
    """
    by_number: dict[str, set[str]] = defaultdict(set)
    spellings: set[str] = set()
    for phone in phones:
        number = normalise_phone(phone)
        if phone and number:
            by_number[number].add(phone)
            spellings.update(phone_identities(phone))
    if not spellings:
        return {}
    settings = await get_settings(db)
    if settings is None or not settings.is_active:
        return {}

    rows = (
        await db.execute(
            select(
                Order.customer_phone,
                Order.order_number,
                Order.loyalty_discount_amount,
                Order.loyalty_orders_required,
            )
            .where(Order.customer_phone.in_(spellings), *_scope(settings))
            .order_by(Order.created_at.desc())
        )
    ).all()
    balances: dict[str, int] = defaultdict(int)
    rewards: dict[str, list[str]] = defaultdict(list)
    for phone, order_number, discount, cost in rows:
        number = normalise_phone(phone)
        balances[number] += 1
        if to_decimal(discount) > 0:
            balances[number] -= cost or 0
            rewards[number].append(order_number)

    required = settings.orders_required
    return {
        phone: CustomerLoyalty(
            orders_required=required,
            completed=min(max(0, balance), required - 1),
            orders_left=_orders_left(required, balance),
            reward_order_numbers=rewards[number],
        )
        for number, balance in balances.items()
        for phone in by_number.get(number, ())
    }
