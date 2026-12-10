"""
Counter promotions — the discounts the register puts on a check.

A promotion runs at a branch in one of two modes (`Promotion.auto_branch_ids` /
`coupon_branch_ids`): **auto**, a standing discount the pricing engine adds to
every qualifying check on its own, or **coupon**, a one-tap chip the cashier
selects (`Order.applied_coupon_promotion_id`). A selected, eligible coupon
replaces the auto one — one promotion per order. The one the shop runs is
"every counter order is 15% off cookies, brownies and cookie melts", but the
mechanism is general: any order-level promotion (`percentage_off_order` /
`fixed_off_order`) fired on a `spend` trigger, scoped by
channel/branch/type/schedule.

The rules themselves — mode, scope, schedule, min spend, which promotion wins,
which lines it covers — are pure functions in `promotion_rules`. This module is
the DB edge around them: it fetches the promotions and reconciles the order's
`OrderDiscount` rows to the one `promotion_rules.choose` picks.

A promotion with `category_ids` is confined to those categories: the discount is
written as one per-item `OrderDiscount` per matching line (so 15% comes off each
cookie and brownie and nothing else), which `recalculate` prices as line
discounts. Without `category_ids` it stays a single order-level discount spread
across the whole check, the original behaviour.

`sync_auto_discounts` is the whole of it, and it is called from
`pos_order_service.recalculate` — the single writer of money — so it re-runs
after every mutation and the discount tracks the basket as lines come and go.
It is deliberately idempotent: it reconciles the order to *exactly one*
auto-managed promotion discount (or none), so running it twice changes nothing
the second time.

Two invariants it respects, both inherited from how `recalculate` prices:

* **One order-level discount.** `pos_pricing.calculate_order` takes a single
  order-level discount, so a cashier's manual order-level discount and an
  auto-promotion cannot both be the order discount. The cashier wins: if a
  manual order-level discount is present, the auto one is removed and not
  re-added. A promotion is a floor the counter can override, not a thing that
  fights the person at the till.
* **Closed checks are frozen.** A closed/void order's discounts are history;
  this only touches an order still open.

A promotion with a `usage_limit` stops being offered once that many completed
orders carry it, across every branch (`usage_counts`). The count is read from
the orders themselves, so a void never uses one up and nothing needs
decrementing. It gates what is *offered*: the server's re-price, the coupon
list and the register's pricing bundle all leave an exhausted promotion out.
An order is counted only once it completes, so a check still open when the
last use goes, or a till that has not refreshed its bundle yet (it does so
every minute), can take the promotion one past its limit. That order's printed
receipt still stands.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.marketing import Promotion
from app.models.order import Order, OrderItem, OrderItemStatusEnum
from app.models.pos_order import (
    DiscountSourceEnum,
    OrderDiscount,
    PosOrderStatusEnum,
)
from app.models.product import Product
from app.services.pos import (
    business_day_service,
    counter_pricing,
    employee_code_service,
    promotion_rules,
)
from app.services.pos.pos_reports._base import _COMPLETED_SALE

logger = logging.getLogger(__name__)

#: The rewards an auto-apply promotion may carry. Both reduce to one order-level
#: `OrderDiscount` the engine can add unattended; a product-scoped or free-item
#: reward cannot, and the API refuses `auto_apply` on those (see `marketing.py`).
_AUTO_REWARDS = promotion_rules.ORDER_LEVEL_REWARDS

_OPEN_STATUSES = {
    PosOrderStatusEnum.DRAFT.value,
    PosOrderStatusEnum.PENDING.value,
    PosOrderStatusEnum.ACTIVE.value,
}


def _is_auto_managed(discount) -> bool:
    """A discount this service owns — a promotion it applied.

    Covers both shapes it can leave behind: the single order-level row a
    whole-order promotion adds, and the per-item rows a category-scoped one adds
    (one per matching line, `order_item_id` set). A promotion row is always this
    service's — nothing else writes `source == promotion` on an order — so the
    reconciler can safely add, update or clear any of them.
    """
    return (
        discount.source == DiscountSourceEnum.PROMOTION.value
        and discount.reference_id is not None
    )


def _has_manual_order_discount(order: Order) -> bool:
    """
    A cashier-applied order-level discount (an open one).

    Its presence means the cashier has already set the order discount by hand,
    and the one-order-level-discount rule says the auto promotion stands down.
    """
    return any(
        d.order_item_id is None and not _is_auto_managed(d)
        for d in order.order_discounts
    )


def _billable_items(order: Order) -> list[OrderItem]:
    """The lines that actually cost money — not voided, with units left to bill.

    The same set `recalculate` prices and `_spend_basis` sums, so a per-item
    discount is offered on exactly the lines a whole-order one would have covered.
    """
    live: list[OrderItem] = []
    for item in order.items:
        status = item.status or OrderItemStatusEnum.ACTIVE.value
        if status == OrderItemStatusEnum.VOID.value:
            continue
        if max(item.quantity - (item.returned_quantity or 0), 0) <= 0:
            continue
        live.append(item)
    return live


def _spend_basis(order: Order) -> Decimal:
    """
    What the check is worth before any discount — the figure a `spend` trigger
    is measured against. Voided lines and returned units do not count, matching
    how `recalculate` decides what is billable.
    """
    total = Decimal("0")
    for item in _billable_items(order):
        billable = max(item.quantity - (item.returned_quantity or 0), 0)
        unit = Decimal(str(item.base_price)) + Decimal(str(item.options_price))
        total += unit * billable
    return total


async def _fetch_promotions(
    db: AsyncSession, order: Order, coupon_id: uuid.UUID | None
) -> list[Promotion]:
    """The promotions that could apply at this order's branch.

    A coarse DB-side filter — auto at this branch, or the selected coupon — so
    the sweep does not load every promotion ever written. `promotion_rules`
    re-checks mode, scope, schedule and spend on what comes back.
    """
    if order.branch_id is None:
        return []
    reach = [Promotion.auto_branch_ids.any(order.branch_id)]
    if coupon_id is not None:
        reach.append(Promotion.id == coupon_id)
    return list(
        (
            await db.execute(
                select(Promotion).where(
                    Promotion.is_active.is_(True),
                    Promotion.deleted_at.is_(None),
                    or_(*reach),
                )
            )
        )
        .scalars()
        .all()
    )


async def usage_counts(
    db: AsyncSession, promotion_ids: list[uuid.UUID] | None = None
) -> dict[uuid.UUID, int]:
    """Completed orders that carry each promotion, across every branch.

    One per order, however many lines a category-scoped promotion discounted. A
    completed order is a sale that stands (`_COMPLETED_SALE`): a draft, an open
    check or a void doesn't count. Narrowed to `promotion_ids` when given.
    Promotions no order carries yet are absent (read them as 0).
    """
    stmt = (
        select(OrderDiscount.reference_id, func.count(func.distinct(Order.id)))
        .join(Order, Order.id == OrderDiscount.order_id)
        .where(
            OrderDiscount.source == DiscountSourceEnum.PROMOTION.value,
            OrderDiscount.reference_id.is_not(None),
            _COMPLETED_SALE,
        )
        .group_by(OrderDiscount.reference_id)
    )
    if promotion_ids is not None:
        if not promotion_ids:
            return {}
        stmt = stmt.where(OrderDiscount.reference_id.in_(promotion_ids))
    return {pid: int(n) for pid, n in (await db.execute(stmt)).all()}


def spent(caps: dict[uuid.UUID, int], used: dict[uuid.UUID, int]) -> set[uuid.UUID]:
    """The ids in `caps` (id → usage limit) whose `used` count reached it."""
    return {pid for pid, cap in caps.items() if used.get(pid, 0) >= cap}


async def exhausted_ids(db: AsyncSession, promos: list[Promotion]) -> set[uuid.UUID]:
    """The promotions among `promos` whose usage limit is used up."""
    limited = {p.id: p.usage_limit for p in promos if p.usage_limit}
    if not limited:
        return set()
    return spent(limited, await usage_counts(db, list(limited)))


async def without_exhausted(
    db: AsyncSession, promos: list[Promotion]
) -> list[Promotion]:
    """`promos` less the ones whose usage limit is used up."""
    spent = await exhausted_ids(db, promos)
    return [p for p in promos if p.id not in spent]


async def _local_clock(db: AsyncSession, at: datetime | None) -> datetime:
    """The shop's wall clock at `at` (default: now) — what schedules read."""
    tz = await business_day_service.resolve_timezone(db)
    return (at or datetime.now(tz)).astimezone(tz)


def _rules(promos: list[Promotion]) -> list[promotion_rules.PromoRule]:
    rules: list[promotion_rules.PromoRule] = []
    for promo in promos:
        # An order-level promotion with no channel scope would apply to every
        # channel — the counter, the website AND every marketplace. The API
        # refuses to create one, but a row written before the guard (or straight
        # to the table) must not be honoured; `promotion_rules` skips it, and it
        # is worth a line in the log.
        if not promo.sources and promo.reward in _AUTO_REWARDS:
            logger.warning(
                "Skipping unscoped counter promotion %s (%s): no sources "
                "would discount every channel",
                promo.id,
                promo.name,
            )
        rules.append(promotion_rules.rule_from(promo))
    return rules


def order_facts(order: Order) -> promotion_rules.OrderFacts:
    """The plain facts `promotion_rules` judges this order by."""
    return promotion_rules.OrderFacts(
        source=order.source,
        branch_id=order.branch_id,
        order_type=order.order_type,
        spend=_spend_basis(order),
    )


async def sync_auto_discounts(
    db: AsyncSession,
    order: Order,
    *,
    at: datetime | None = None,
    promos: list[Promotion] | None = None,
    ctx: counter_pricing.PricingContext | None = None,
) -> None:
    """
    Reconcile `order` to the single promotion it gets: the selected coupon if it
    qualifies, otherwise the auto winner, otherwise none.

    Mutates `order.order_discounts` in place (the collection `recalculate` is
    about to price) and flushes. A no-op on a closed order, on a non-POS order,
    or when a manual order-level discount is already present.

    `at` prices the check as of that instant (default: now) and `promos`
    replaces the DB fetch — both for callers that already hold them (tests,
    the local-first ingest re-price).

    `ctx` (a config bundle's `PricingContext`) replaces every DB read at once:
    the promotions, the shop's time zone and each product's category all come
    from the bundle, so a synced counter sale is re-priced with exactly the
    inputs the register priced it with.
    """
    if not order.is_pos or order.pos_status not in _OPEN_STATUSES:
        return

    managed = [d for d in order.order_discounts if _is_auto_managed(d)]

    # The cashier has the wheel: a hand-applied order discount replaces the
    # promotion outright (coupon or auto), and we clear any we had left behind.
    if _has_manual_order_discount(order):
        for stale in managed:
            order.order_discounts.remove(stale)
        await db.flush()
        return

    # The coupon the cashier tapped, if any. `getattr` because a caller may hand
    # us an order-shaped object from before the column existed.
    coupon_id = getattr(order, "applied_coupon_promotion_id", None)
    if ctx is not None:
        rules = list(ctx.promotions)
        local = (at or datetime.now(ctx.zone)).astimezone(ctx.zone)
    else:
        # The bundle path above is left alone on purpose. A synced counter sale
        # is re-priced with exactly the promotions its till priced it with, and
        # the bundle already left out any whose limit was used up at the time.
        if promos is None:
            promos = await _fetch_promotions(db, order, coupon_id)
        promos = await without_exhausted(db, promos)
        rules = _rules(promos)
        local = await _local_clock(db, at)
    # An employee coupon applies only while the staff code on the check holds
    # up — asked of the database on every re-price, so a code whose month ran
    # out on another till, or whose owner was deactivated, stops discounting.
    employee_code_ok = False
    selected = next((r for r in rules if r.id == coupon_id), None)
    if selected is not None and selected.requires_employee_code:
        employee_code_ok = await employee_code_service.order_code_ok(
            db, order, selected.id
        )
    chosen = promotion_rules.choose(
        rules,
        order_facts(order),
        local,
        coupon_id=coupon_id,
        employee_code_ok=employee_code_ok,
    )

    if chosen is None:
        for stale in managed:
            order.order_discounts.remove(stale)
        await db.flush()
        return

    # The same `value` drives both shapes: a per-item percentage row takes it
    # off each matching line, an order-level one off the whole check.
    is_percentage, value = promotion_rules.discount_value(chosen)

    if chosen.category_ids:
        await _apply_per_category(
            db, order, chosen, is_percentage, value, managed, ctx=ctx
        )
    else:
        _apply_order_level(
            order,
            chosen,
            is_percentage,
            value,
            managed,
            cap=promotion_rules.discount_cap(chosen),
        )

    await db.flush()


async def available_at(
    db: AsyncSession, branch_id: uuid.UUID, *, at: datetime | None = None
) -> list[tuple[Promotion, promotion_rules.Mode, bool]]:
    """The counter promotions that run at `branch_id`, best first.

    `(promotion, mode, is_live_now)` for every active, counter-shaped
    promotion (order-level reward, spend trigger, a `sources` scope naming
    `cashier`) whose `branch_ids` scope covers the branch and which the branch
    runs in some mode. `is_live_now` is the schedule at `at`; min spend is the
    check's business, not the list's.
    """
    rows = list(
        (
            await db.execute(
                select(Promotion).where(
                    Promotion.is_active.is_(True),
                    Promotion.deleted_at.is_(None),
                    or_(
                        Promotion.auto_branch_ids.any(branch_id),
                        Promotion.coupon_branch_ids.any(branch_id),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    rows = await without_exhausted(db, rows)
    local = await _local_clock(db, at)
    out: list[tuple[Promotion, promotion_rules.Mode, bool, tuple]] = []
    for promo in rows:
        rule = promotion_rules.rule_from(promo)
        mode = promotion_rules.mode_at(rule, branch_id)
        if mode is None or not promotion_rules.is_counter_shape(rule):
            continue
        if "cashier" not in rule.sources:
            continue
        if rule.branch_ids and branch_id not in rule.branch_ids:
            continue
        live = promotion_rules.is_live(rule, local)
        out.append((promo, mode, live, promotion_rules.rank(rule)))
    out.sort(key=lambda row: row[3])
    return [(promo, mode, live) for promo, mode, live, _ in out]


def _sync_managed_row(
    row: OrderDiscount,
    chosen: promotion_rules.PromoRule,
    is_percentage: bool,
    value: Decimal,
    cap: Decimal | None = None,
) -> None:
    """Point an existing managed row at the chosen promotion, in place.

    Updating rather than delete+add keeps the discount's id stable across the
    re-prices `recalculate` runs on every mutation.
    """
    row.name = chosen.name
    row.reference_id = chosen.id
    row.is_percentage = is_percentage
    row.value = value
    row.maximum_amount = cap


def _new_managed_row(
    chosen: promotion_rules.PromoRule,
    is_percentage: bool,
    value: Decimal,
    *,
    order_item_id=None,
    cap: Decimal | None = None,
) -> OrderDiscount:
    return OrderDiscount(
        order_item_id=order_item_id,
        source=DiscountSourceEnum.PROMOTION.value,
        name=chosen.name,
        reference_id=chosen.id,
        is_percentage=is_percentage,
        value=value,
        maximum_amount=cap,
        amount=Decimal("0"),  # filled by recalculate
        applied_by_id=None,  # nobody applied it; the engine did
    )


def _apply_order_level(
    order: Order,
    chosen: promotion_rules.PromoRule,
    is_percentage: bool,
    value: Decimal,
    managed: list[OrderDiscount],
    *,
    cap: Decimal | None = None,
) -> None:
    """The whole-order discount: exactly one row, `order_item_id` NULL, carrying
    the promotion's cap (`maximum_amount`) for `recalculate` to price with.

    Also the migration path off a category-scoped config — any per-item managed
    rows left behind are cleared so only the single order-level one remains.
    """
    order_level = [d for d in managed if d.order_item_id is None]
    for stale in managed:
        if stale.order_item_id is not None:
            order.order_discounts.remove(stale)

    keep = order_level[0] if order_level else None
    for extra in order_level[1:]:
        order.order_discounts.remove(extra)

    if keep is None:
        order.order_discounts.append(
            _new_managed_row(chosen, is_percentage, value, cap=cap)
        )
    else:
        _sync_managed_row(keep, chosen, is_percentage, value, cap)


async def _apply_per_category(
    db: AsyncSession,
    order: Order,
    chosen: promotion_rules.PromoRule,
    is_percentage: bool,
    value: Decimal,
    managed: list[OrderDiscount],
    *,
    ctx: counter_pricing.PricingContext | None = None,
) -> None:
    """Discount only the lines whose product sits in the chosen categories.

    One managed `OrderDiscount` per matching line (`order_item_id` set), which
    `recalculate` prices as a per-line discount — so 15% comes off each cookie,
    brownie and cookie-melt line and nothing else. Reconciles to exactly that
    set: rows for lines that no longer match (or an order-level row from a
    previous whole-order config) are cleared, missing ones are added.
    """
    live = _billable_items(order)
    product_ids = {item.product_id for item in live if item.product_id is not None}

    category_by_product: dict = {}
    if ctx is not None:
        category_by_product = {
            pid: ctx.facts_for(pid).category_id for pid in product_ids
        }
    elif product_ids:
        rows = (
            await db.execute(
                select(Product.id, Product.category_id).where(
                    Product.id.in_(product_ids)
                )
            )
        ).all()
        category_by_product = {pid: cid for pid, cid in rows}

    matching_item_ids = (
        promotion_rules.per_line_targets(
            chosen,
            [
                promotion_rules.LineFacts(
                    id=item.id,
                    category_id=(
                        category_by_product.get(item.product_id)
                        if item.product_id is not None
                        else None
                    ),
                )
                for item in live
            ],
        )
        or set()
    )

    # Reconcile the rows we already own against the lines that should have one.
    seen: set = set()
    for row in managed:
        if row.order_item_id in matching_item_ids and row.order_item_id not in seen:
            _sync_managed_row(row, chosen, is_percentage, value)
            seen.add(row.order_item_id)
        else:
            # A line that no longer qualifies, a duplicate, or the order-level
            # row from a previous whole-order configuration.
            order.order_discounts.remove(row)

    for item_id in matching_item_ids - seen:
        order.order_discounts.append(
            _new_managed_row(chosen, is_percentage, value, order_item_id=item_id)
        )
