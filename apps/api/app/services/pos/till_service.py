"""
Till lifecycle and cash reconciliation.

The drawer-operation ledger is the single source of truth for cash. Cash taken as
payment is written as a `sales` operation and cash refunded as a `return`, so the
expected drawer contents can always be recomputed from scratch:

    estimated_cash = opening_amount + Σ signed(drawer operations)

Nothing is incremented in place, so a terminal that crashes mid-sale cannot leave
the till permanently out of balance.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy import true as sa_true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError
from app.core.money import money
from app.models.base import utcnow
from app.models.branch import Branch, branch_joined_loads
from app.models.device import Device, DeviceStatusEnum
from app.models.order import Order, OrderItem
from app.models.payment_method import PaymentMethod
from app.models.pos_order import OrderPayment, PosOrderStatusEnum
from app.models.till import (
    DRAWER_SIGN,
    DrawerOperation,
    DrawerOperationTypeEnum,
    Till,
    TillStatusEnum,
)
from app.models.user import User
from app.services.pos import business_day_service

__all__ = [
    "add_drawer_operation",
    "build_report",
    "close_till",
    "estimated_cash",
    "get_open_till",
    "handover_on_device",
    "open_till",
    "open_till_on_device",
    "require_register_at_branch",
    "restamp_closed_till",
]

ZERO = Decimal("0.00")


async def get_open_till(
    db: AsyncSession, *, user_id: uuid.UUID, branch_id: uuid.UUID | None = None
) -> Till | None:
    stmt = select(Till).where(
        Till.user_id == user_id, Till.status == TillStatusEnum.OPEN.value
    )
    if branch_id is not None:
        stmt = stmt.where(Till.branch_id == branch_id)
    return (await db.execute(stmt.order_by(Till.opened_at.desc()))).scalars().first()


async def open_till_on_device(
    db: AsyncSession, device_id: uuid.UUID | None
) -> Till | None:
    """The till open on this terminal, whoever it belongs to."""
    if device_id is None:
        return None
    return (
        (
            await db.execute(
                select(Till).where(
                    Till.device_id == device_id,
                    Till.status == TillStatusEnum.OPEN.value,
                )
            )
        )
        .scalars()
        .first()
    )


async def require_register_at_branch(
    db: AsyncSession, device_id: uuid.UUID | None, branch: Branch
) -> None:
    """Refuse a till on a terminal that is not one of *branch*'s paired registers.

    The device id arrives in the request body, and opening a till on a device
    first hands over whatever till is open there — closing another cashier's
    shift on the caller's count. So the id must name a register that is paired
    (not a spare row, not disabled) and belongs to the branch the till is for:
    a cashier at one shop cannot close a till at another by quoting its iPad.
    No device (an older build) is still allowed; there is nothing to hand over.
    """
    if device_id is None:
        return
    device = await db.get(Device, device_id)
    if device is None or device.branch_id != branch.id:
        raise ForbiddenError("This device is not a register at this branch")
    if device.status != DeviceStatusEnum.USED.value:
        raise ForbiddenError(
            "This device is not paired as a register. Pair it in Terminals first."
        )


async def handover_on_device(
    db: AsyncSession,
    *,
    device_id: uuid.UUID | None,
    user: User,
    counted: Decimal,
    device_pending_sales: int = 0,
) -> Till | None:
    """
    Hand a terminal from the cashier who left it open to the one signing in.

    Returns the till it closed, or `None` when there was nothing to hand over.

    A shop shares one iPad across a shift change, and the outgoing cashier does
    not always close their till before going home. Until this existed that
    stranded the terminal: `/tills/current` is scoped to the caller, so the
    incoming cashier is shown "Open your till" with no till of their own, and
    opening one was refused because the *device* already had one. They could not
    reach the register to close the other person's either — Close till lives
    behind an open till — so the counter iPad was dead until the original
    cashier came back and signed in.

    The drawer is counted exactly once at a handover, and that one count means
    both things: it is what the outgoing till closed on, and what the incoming
    one opens with. So the amount the new cashier types is passed straight
    through as the old till's closing amount, which is what produces its
    variance and its Z report — the handover is reconciled, not waved through.

    Deliberately not gated on a permission or a business date. Whoever is
    standing at the terminal with the drawer counted is the person who can say
    what is in it, and a till left open across midnight is the same problem as
    one left open across a shift. What it does *not* do is close over unsettled
    checks: `close_till` refuses that without `pos.till.manage`, and its refusal
    names the number of open checks, which is a far better place to be stuck
    than a screen with no way forward.
    """
    outgoing = await open_till_on_device(db, device_id)
    if outgoing is None or outgoing.user_id == user.id:
        return None
    # A local-first register still holding unsynced sales would hand over a
    # drawer counted without them — the same refusal a plain close makes.
    ensure_can_close_over_pending(user, device_pending_sales)

    return await close_till(
        db,
        till=outgoing,
        closed_by=user,
        closing_amount=counted,
        notes=(
            "Closed at handover by "
            f"{user.display_name or user.email}, who counted the drawer."
        ),
    )


async def open_till(
    db: AsyncSession,
    *,
    user: User,
    branch: Branch,
    device_id: uuid.UUID | None,
    opening_amount: Decimal,
    notes: str | None = None,
) -> Till:
    """
    Open a till for `user` at `branch`.

    One open till per cashier: reopening while another is live would split their
    takings across two reconciliations.
    """
    existing = await get_open_till(db, user_id=user.id)
    if existing is not None:
        raise ConflictError(
            "You already have an open till. Close it before opening another."
        )

    # A till still open on this terminal belongs to somebody else — the caller's
    # own was caught above. `handover_on_device` is what clears it, and the
    # endpoint runs that first so it can audit the close; this is the net that
    # catches a caller who did not.
    if await open_till_on_device(db, device_id) is not None:
        raise ConflictError("This device already has an open till")

    day = await business_day_service.get_or_open(db, branch, opened_by=user)

    till = Till(
        branch_id=branch.id,
        device_id=device_id,
        user_id=user.id,
        business_date=day.business_date,
        status=TillStatusEnum.OPEN.value,
        opened_at=utcnow(),
        opening_amount=money(opening_amount),
        estimated_cash=money(opening_amount),
        variance=ZERO,
        notes=notes,
    )
    # Read-then-insert is a race: two terminals (or one retried request) both
    # clear the checks above and both insert. The partial unique indexes
    # (migration 202) catch the loser here; take the insert in a savepoint so the
    # violation aborts only this write, then hand back the till the winner opened
    # — an idempotent open rather than a 500.
    try:
        async with db.begin_nested():
            db.add(till)
            await db.flush()
    except IntegrityError:
        winner = await get_open_till(db, user_id=user.id) or await open_till_on_device(
            db, device_id
        )
        if winner is None:
            raise
        return winner
    await db.refresh(till)
    return till


async def estimated_cash(db: AsyncSession, till: Till) -> Decimal:
    """Recompute expected drawer contents from the ledger."""
    rows = (
        await db.execute(
            select(DrawerOperation.type, func.sum(DrawerOperation.amount))
            .where(DrawerOperation.till_id == till.id)
            .group_by(DrawerOperation.type)
        )
    ).all()

    total = money(till.opening_amount)
    for op_type, amount in rows:
        total += money(amount) * DRAWER_SIGN.get(op_type, 0)
    return money(total)


async def add_drawer_operation(
    db: AsyncSession,
    *,
    till: Till,
    user: User,
    op_type: str,
    amount: Decimal,
    reason_id: uuid.UUID | None = None,
    order_id: uuid.UUID | None = None,
    notes: str | None = None,
    recorded_at=None,
    allow_closed_till: bool = False,
) -> DrawerOperation:
    """Write one drawer movement and refresh the till's expected cash.

    `recorded_at` (default now) and `allow_closed_till` are for a local-first
    counter sale synced after its till closed: the cash really went into that
    drawer, so it is booked there and the caller restates the closed till's
    figures with `restamp_closed_till`. Everyone else keeps the refusal.
    """
    # Lock the till row for the life of the transaction so a drawer write and a
    # concurrent close serialise on it (F-POS-23): a payment committing between a
    # close's `estimated_cash` snapshot and its commit otherwise left the shift's
    # variance computed against a drawer total that was already stale. Re-reads
    # `status` under the lock too, so a close that won the race is seen here.
    await db.refresh(till, with_for_update=True)
    if till.status != TillStatusEnum.OPEN.value and not allow_closed_till:
        raise ConflictError("Cannot record drawer operations on a closed till")
    if op_type not in DRAWER_SIGN:
        raise ConflictError(f"Unknown drawer operation type '{op_type}'")

    # A no-sale drawer open carries no money; forcing zero keeps the ledger honest.
    recorded_amount = (
        ZERO if op_type == DrawerOperationTypeEnum.OPEN_DRAWER.value else money(amount)
    )

    operation = DrawerOperation(
        till_id=till.id,
        user_id=user.id,
        type=op_type,
        amount=recorded_amount,
        reason_id=reason_id,
        order_id=order_id,
        notes=notes,
        recorded_at=recorded_at or utcnow(),
    )
    db.add(operation)
    await db.flush()

    till.estimated_cash = await estimated_cash(db, till)
    await db.flush()
    await db.refresh(operation)
    return operation


#: Register states that still owe the till something. `closed`, `void` and
#: `joined` are finished and do not hold a shift open.
_UNSETTLED = (
    PosOrderStatusEnum.DRAFT.value,
    PosOrderStatusEnum.PENDING.value,
    PosOrderStatusEnum.ACTIVE.value,
)


async def _open_order_count(db: AsyncSession, till: Till) -> int:
    """Checks still open against this till."""
    return int(
        (
            await db.execute(
                select(func.count(Order.id)).where(
                    Order.till_id == till.id,
                    Order.pos_status.in_(_UNSETTLED),
                )
            )
        ).scalar()
        or 0
    )


async def close_till(
    db: AsyncSession,
    *,
    till: Till,
    closed_by: User,
    closing_amount: Decimal,
    notes: str | None = None,
    device_pending_sales: int = 0,
) -> Till:
    """Close a till on the counted drawer and freeze its report.

    `device_pending_sales` is what a local-first register says it still holds
    unsynced (0 when the caller does not say — every older build). Closing over
    unsynced sales would count the drawer without them, so it is refused unless
    the closer has `pos.till.manage`, the same authority that closes over open
    checks. A sale that syncs after the close anyway is booked and the till
    restated (`restamp_closed_till`).
    """
    # Lock the till row before reading the ledger or flipping the status, so a
    # payment's `add_drawer_operation` cannot commit between the `estimated_cash`
    # snapshot below and this close's commit and leave the variance stale
    # (F-POS-23). The two now serialise on the same row lock.
    await db.refresh(till, with_for_update=True)
    if till.status != TillStatusEnum.OPEN.value:
        raise ConflictError("This till is already closed")

    # A till closed over an unpaid check strands that sale: the money was never
    # taken, the drawer is counted without it, and the check stays open against
    # a shift that has been reported and signed off. `pos.till.manage` (then
    # `pos.till.close_with_active_orders`) covers exactly this, and the register only
    # ever disabled the button for the one check on screen — so a split check,
    # which by construction leaves a half the cashier cannot see, was precisely
    # the case that slipped through.
    open_orders = await _open_order_count(db, till)
    if open_orders and not (closed_by.is_admin or closed_by.can("pos.till.manage")):
        raise ConflictError(
            f"{open_orders} check(s) are still open on this till. "
            "Settle or void them first, or ask a manager to close over them."
        )

    if device_pending_sales and device_pending_sales > 0:
        ensure_can_close_over_pending(closed_by, device_pending_sales)

    expected = await estimated_cash(db, till)
    counted = money(closing_amount)

    till.estimated_cash = expected
    till.closing_amount = counted
    till.variance = money(counted - expected)
    till.closed_at = utcnow()
    till.closed_by_id = closed_by.id
    till.status = TillStatusEnum.CLOSED.value
    if notes:
        till.notes = notes

    till.totals = await _frozen_totals(db, till)

    await db.flush()
    await db.refresh(till)
    return till


def ensure_can_close_over_pending(user: User, pending: int) -> None:
    """Refuse to close a till (or hand one over) while its register still holds
    unsynced local-first sales, unless the user may close over them."""
    if pending > 0 and not (user.is_admin or user.can("pos.till.manage")):
        raise ConflictError(
            f"{pending} sale(s) on this terminal have not synced yet. Wait for "
            "them to sync, or ask a manager to close the till."
        )


async def restamp_closed_till(db: AsyncSession, till: Till) -> Till:
    """Restate a closed till after a late sale landed on it.

    A local-first counter sale can sync after its till closed. The sale is still
    booked on that till (the money went into that drawer), so the figures the
    close froze are stale: expected cash, variance against the count, and the
    X/Z totals. They are recomputed from the ledger exactly as the close
    computed them, the count itself is left alone, and `totals_restated_at`
    records that the printed Z-report no longer matches.
    """
    await db.refresh(till, with_for_update=True)
    if till.status != TillStatusEnum.CLOSED.value:
        return till
    expected = await estimated_cash(db, till)
    till.estimated_cash = expected
    if till.closing_amount is not None:
        till.variance = money(money(till.closing_amount) - expected)
    till.totals = await _frozen_totals(db, till)
    till.totals_restated_at = utcnow()
    await db.flush()
    return till


async def _frozen_totals(db: AsyncSession, till: Till) -> dict:
    """The X/Z figures a close freezes onto `till.totals`."""
    report = await build_report(db, till)
    return {
        "orders_count": report["orders_count"],
        "gross_sales": str(report["gross_sales"]),
        "discounts": str(report["discounts"]),
        "returns": str(report["returns"]),
        "charges": str(report["charges"]),
        "taxes": str(report["taxes"]),
        "net_sales": str(report["net_sales"]),
        "tips": str(report["tips"]),
        "payments_by_method": {
            k: str(v) for k, v in report["payments_by_method"].items()
        },
        "drawer_totals": {k: str(v) for k, v in report["drawer_totals"].items()},
        "cash_enabled": report["cash_enabled"],
        "channels": [
            {
                "key": c["key"],
                "label": c["label"],
                "orders": c["orders"],
                "revenue": str(c["revenue"]),
                "refunds": str(c["refunds"]),
            }
            for c in report["channels"]
        ],
        "total_orders": report["total_orders"],
        "total_revenue": str(report["total_revenue"]),
        "total_refunds": str(report["total_refunds"]),
        "net_payments": str(report["net_payments"]),
    }


async def build_report(db: AsyncSession, till: Till) -> dict:
    """
    The till report: a read mid-shift, the close report once the till is closed.
    There is no separate "Z report" — a close is the same figures with an end
    time and, on a cash branch, the drawer reconciliation.

    Sales figures are sourced from the drawer ledger and the POS order engine.
    Until an order carries POS payments (added with the order engine), the cash
    figures below are still exact because every cash movement is a drawer row.
    """
    drawer_rows = (
        await db.execute(
            select(DrawerOperation.type, func.sum(DrawerOperation.amount))
            .where(DrawerOperation.till_id == till.id)
            .group_by(DrawerOperation.type)
        )
    ).all()
    drawer_totals: dict[str, Decimal] = {
        op_type: money(amount) for op_type, amount in drawer_rows
    }

    payments_by_method, sales = await _payment_breakdown(db, till)
    channels = await _channel_breakdown(db, till)

    branch = await db.get(Branch, till.branch_id, options=branch_joined_loads())
    cash_enabled = bool(branch.cash_enabled) if branch is not None else True

    return {
        "till_id": till.id,
        "branch_id": till.branch_id,
        "business_date": till.business_date,
        "user_id": till.user_id,
        "opened_at": till.opened_at,
        "closed_at": till.closed_at,
        "cash_enabled": cash_enabled,
        "opening_amount": money(till.opening_amount),
        "estimated_cash": await estimated_cash(db, till),
        "closing_amount": (
            money(till.closing_amount) if till.closing_amount is not None else None
        ),
        "variance": money(till.variance) if till.closed_at else None,
        "orders_count": sales["orders_count"],
        "gross_sales": sales["gross_sales"],
        "discounts": sales["discounts"],
        "returns": sales["returns"],
        "charges": sales["charges"],
        "taxes": sales["taxes"],
        "net_sales": sales["net_sales"],
        "tips": sales["tips"],
        "payments_by_method": payments_by_method,
        "drawer_totals": drawer_totals,
        "channels": channels["channels"],
        "total_orders": channels["total_orders"],
        "total_revenue": channels["total_revenue"],
        "total_refunds": channels["total_refunds"],
        "net_payments": channels["net_payments"],
    }


async def _channel_breakdown(db: AsyncSession, till: Till) -> dict:
    """
    Revenue and order count per sales channel for this till's shift.

    Grouped on the same `_CHANNEL_COLUMN` the sales reports use, so each
    marketplace stands on its own line (Talabat, Noon Food, Keeta…) beside
    Website and Counter, named through the one `courier_catalog`-backed labeller
    they all share — the till-close report and the day's channel report cannot
    disagree about what an order's channel is called.

    Attribution is per till, NOT per branch-window (F-POS-22). A counter order
    counts for the till that rang it up (`till_id`); an un-tilled order — website
    or aggregator, which nobody rings up — counts for the till that was open when
    it arrived (`_covering_till`, the most-recently-opened covering till, so
    exactly ONE till claims it). Scoping the whole thing to the branch and the
    open window instead meant two tills open together each reported the WHOLE
    branch's revenue, and a close-out double-counted the day. Each row is labelled
    with its `attribution`: `"till"` for this shift's own counter sales, `"branch"`
    for the branch-wide online/marketplace trade this till happened to be covering
    — so a cashier's Z-report does not read as if they personally rang up the
    website.
    """
    # Imported here rather than at module top: the reports package pulls in a
    # wide slice of the model layer, and a till is opened and closed on hot
    # paths that have no need to drag that in.
    from app.services.pos.pos_reports._base import (
        _CHANNEL_COLUMN,
        _COMPLETED_SALE,
        _channel_labels,
        _covering_till,
    )

    when = func.coalesce(Order.closed_at, Order.created_at)
    upper = till.closed_at or utcnow()
    covering = _covering_till()
    rows = (
        await db.execute(
            select(
                _CHANNEL_COLUMN.label("key"),
                Order.source.label("source"),
                func.count(Order.id),
                func.coalesce(func.sum(Order.total), 0),
                func.coalesce(func.sum(Order.refunded_amount), 0),
            )
            .select_from(Order)
            .outerjoin(covering, sa_true())
            .where(
                Order.is_pos.is_(True),
                Order.branch_id == till.branch_id,
                _COMPLETED_SALE,
                when >= till.opened_at,
                when <= upper,
                or_(
                    # This till's own counter sales.
                    Order.till_id == till.id,
                    # Un-tilled trade covered by this till and no other.
                    and_(Order.till_id.is_(None), covering.c.id == till.id),
                ),
            )
            .group_by(_CHANNEL_COLUMN, Order.source)
        )
    ).all()

    labels = _channel_labels([(r[0],) for r in rows])
    channels = [
        {
            "key": str(key),
            "label": labels.get(str(key), str(key)),
            "orders": int(count or 0),
            "revenue": money(revenue),
            "refunds": money(refunds),
            # This shift's own takings vs the branch-wide trade it is covering.
            "attribution": "till" if source == "cashier" else "branch",
        }
        for key, source, count, revenue, refunds in rows
        if key is not None
    ]
    # Biggest earner first, so two prints of the same shift read identically and
    # the manager's eye lands on the channel that matters.
    channels.sort(key=lambda c: (c["revenue"], c["label"]), reverse=True)

    total_revenue = money(sum((c["revenue"] for c in channels), ZERO))
    total_refunds = money(sum((c["refunds"] for c in channels), ZERO))
    return {
        "channels": channels,
        "total_orders": sum(c["orders"] for c in channels),
        "total_revenue": total_revenue,
        "total_refunds": total_refunds,
        "net_payments": money(total_revenue - total_refunds),
    }


async def _payment_breakdown(
    db: AsyncSession, till: Till
) -> tuple[dict[str, Decimal], dict]:
    """
    Sales and tender breakdown for a till.

    Read from the orders closed on this till, not from the drawer ledger: the
    ledger only ever sees cash, so a shift paid half on card reported no card
    tender, no VAT and no discounts on its X and Z reports. Cash reconciliation
    still comes from the ledger — see `estimated_cash` — because that is the
    only thing the drawer contents can be checked against.

    Figures use the same definitions as `pos_reports.sales_summary`, so
    a Z report and the day's sales report agree.
    """
    row = (
        await db.execute(
            select(
                func.count(Order.id),
                func.coalesce(func.sum(Order.subtotal), 0),
                func.coalesce(func.sum(Order.discount_amount), 0),
                func.coalesce(func.sum(Order.charges_amount), 0),
                func.coalesce(func.sum(Order.vat_amount), 0),
                func.coalesce(func.sum(Order.tips_amount), 0),
                func.coalesce(func.sum(Order.total), 0),
            ).where(
                Order.till_id == till.id,
                Order.pos_status == PosOrderStatusEnum.CLOSED.value,
            )
        )
    ).one()
    orders_count, subtotal, discounts, charges, vat, tips, total = row

    returns = money(
        (
            await db.execute(
                select(
                    func.coalesce(
                        func.sum(OrderItem.returned_quantity * OrderItem.unit_price), 0
                    )
                )
                # The select list only mentions OrderItem, so the left side of
                # the join has to be stated explicitly.
                .select_from(Order)
                .join(OrderItem, OrderItem.order_id == Order.id)
                .where(
                    Order.till_id == till.id,
                    Order.pos_status == PosOrderStatusEnum.CLOSED.value,
                )
            )
        ).scalar_one()
    )

    # Every tender that touched this till, named as the cashier saw it.
    # Filtered on the payment's own till, not the order's: a check opened on one
    # till can be settled on another, and the money belongs where it was taken.
    # Refunds are netted off rather than counted as takings.
    tender_rows = (
        await db.execute(
            select(
                PaymentMethod.name,
                func.coalesce(
                    func.sum(
                        case(
                            (OrderPayment.is_refund.is_(True), -OrderPayment.amount),
                            else_=OrderPayment.amount,
                        )
                    ),
                    0,
                ),
            )
            .select_from(OrderPayment)
            .join(PaymentMethod, PaymentMethod.id == OrderPayment.payment_method_id)
            .where(OrderPayment.till_id == till.id)
            .group_by(PaymentMethod.name)
        )
    ).all()

    payments_by_method = {name: money(amount) for name, amount in tender_rows}
    # Same funnel convention as `pos_reports.sales_summary` (F-POS-16): `subtotal`
    # is stored post-return, so `gross_sales` is stated PRE-return as
    # `subtotal + returns` and the returns line is subtracted once, not twice. The
    # Z-report and the day's sales report cannot disagree about gross.
    sales = {
        "orders_count": int(orders_count or 0),
        "gross_sales": money(subtotal + returns),
        "discounts": money(discounts),
        "returns": returns,
        "charges": money(charges),
        "taxes": money(vat),
        "net_sales": money(total),
        "tips": money(tips),
    }
    return payments_by_method, sales


async def require_till(db: AsyncSession, till_id: uuid.UUID) -> Till:
    till = await db.get(Till, till_id)
    if till is None:
        raise NotFoundError("Till not found")
    return till
