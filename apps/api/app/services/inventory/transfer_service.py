"""
Inter-branch transfers and production.

**Transfers** separate the *request* from the *movement*, exactly as Foodics
does. A transfer order is raised by the receiving branch, accepted (possibly for
a reduced quantity) by the source, then sent and received. Only sending and
receiving touch stock, which is what lets a branch dispute a short delivery
without the books already having moved.

Stock in flight is deliberately visible: sending decrements the source
immediately, receiving increments the destination. The gap between the two is
real — the goods are on a van.

**Production** turns ingredients into a finished item. It is two linked
transactions: a production receipt for the output and a consumption issue for
the inputs, so cost flows from one to the other rather than appearing from
nowhere.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import BadRequestError, ConflictError, NotFoundError

# Aliased to the existing private names: the implementation is shared,
# the call sites stay put, and `quantity` is already a local variable in
# both of these files.
from app.core.money import quantity as _q
from app.core.money import unit_cost as _c
from app.models.base import utcnow
from app.models.branch import Branch
from app.models.inventory import (
    InventoryItem,
    InventoryTransaction,
    InventoryTransactionItem,
    InventoryTransactionTypeEnum,
    TransactionStatusEnum,
)
from app.models.inventory_v2 import BranchInventorySettings, RecipeBasisEnum
from app.models.operations import (
    ProductionLine,
    ProductionLineStatusEnum,
    ProductionOrder,
    ProductionOrderOriginEnum,
    ProductionOrderStatusEnum,
    Transfer,
    TransferKindEnum,
    TransferLine,
    TransferOrder,
    TransferOrderStatusEnum,
    TransferStatusEnum,
)
from app.models.user import User
from app.services.inventory import (
    inventory_service,
    recipe_service,
    source_event_service,
)
from app.services.pos import business_day_service

__all__ = [
    "production_output",
    "production_unit_cost",
    "create_return_order",
    "create_transfer_order",
    "create_production_order",
    "load_transfer",
    "load_transfer_order",
    "load_production_order",
    "mark_transfer_sent",
    "produce",
    "produce_line",
    "produce_all",
    "cancel_production_line",
    "receive_transfer",
]


def production_output(quantity: Decimal, yield_percentage: Decimal) -> Decimal:
    """
    How much actually comes out of a batch.

    A recipe with a 0.9 yield loses 10% in the process, so a 100-unit batch
    produces 90. Modelling the loss on the output (rather than inflating the
    inputs) keeps the recipe readable and makes the waste visible in cost.
    """
    factor = Decimal(str(yield_percentage or 1))
    if factor <= 0:
        factor = Decimal("1")
    return _q(Decimal(str(quantity)) * factor)


def production_unit_cost(input_cost: Decimal, net_output: Decimal) -> Decimal:
    """
    Cost of one produced unit: the whole input cost spread over what survived.

    Because yield loss shrinks the denominator, a wasteful recipe correctly
    reports a *higher* cost per unit rather than silently losing the value.
    """
    if net_output <= 0:
        return _c(0)
    return _c(Decimal(str(input_cost)) / Decimal(str(net_output)))


async def next_transfer_order_reference(db: AsyncSession) -> str:
    """A parent order reference (TO-…)."""
    return await inventory_service.next_inventory_reference(db, "TO")


async def next_transfer_reference(db: AsyncSession) -> str:
    """A child transfer reference (TRF-…). One per destination branch."""
    return await inventory_service.next_inventory_reference(db, "TRF")


async def load_transfer_order(db: AsyncSession, order_id: uuid.UUID) -> TransferOrder:
    """A parent order with its children and their lines."""
    order = (
        (
            await db.execute(
                select(TransferOrder)
                .where(TransferOrder.id == order_id)
                .options(
                    selectinload(TransferOrder.children).selectinload(Transfer.items)
                )
            )
        )
        .scalars()
        .unique()
        .one_or_none()
    )
    if order is None:
        raise NotFoundError("Transfer order not found")
    return order


async def load_transfer(db: AsyncSession, transfer_id: uuid.UUID) -> Transfer:
    """One child transfer with its lines."""
    transfer = (
        (
            await db.execute(
                select(Transfer)
                .where(Transfer.id == transfer_id)
                .options(selectinload(Transfer.items))
            )
        )
        .scalars()
        .unique()
        .one_or_none()
    )
    if transfer is None:
        raise NotFoundError("Transfer not found")
    return transfer


async def _lock_transfer(db: AsyncSession, transfer_id: uuid.UUID) -> Transfer:
    """Serialize every state transition and stock movement for one child."""
    transfer = (
        (
            await db.execute(
                select(Transfer)
                .where(Transfer.id == transfer_id)
                .options(selectinload(Transfer.items))
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .unique()
        .one_or_none()
    )
    if transfer is None:
        raise NotFoundError("Transfer not found")
    return transfer


# ─── Create (admin fan-out) ────────────────────────────────────────────────────
#
# An admin raises one order from a single source branch, allocating quantities to
# several destinations at once; it fans out into one child `Transfer` per
# destination. Nothing moves at create time — each child is shipped from the
# source till later (`mark_transfer_sent`), one at a time, and received at the
# destination (`receive_transfer`). Movement lives in the child's two link
# columns, not its status; the parent status is derived from its children.


async def _recompute_parent_status(db: AsyncSession, order_id: uuid.UUID) -> None:
    """Roll the children's statuses up onto the parent, under a parent lock so two
    children transitioning at once cannot race to a wrong answer."""
    order = (
        await db.execute(
            select(TransferOrder)
            .where(TransferOrder.id == order_id)
            .options(selectinload(TransferOrder.children))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None:
        return
    live = [c for c in order.children if c.status != TransferStatusEnum.CANCELLED.value]
    S = TransferStatusEnum
    P = TransferOrderStatusEnum
    if not live:
        order.status = P.CANCELLED.value
    elif all(c.status == S.CLOSED.value for c in live):
        order.status = P.CLOSED.value
    elif any(c.status == S.CLOSED.value for c in live):
        order.status = P.PARTIALLY_RECEIVED.value
    elif all(c.status == S.SENT.value for c in live):
        order.status = P.SENT.value
    elif any(c.status == S.SENT.value for c in live):
        order.status = P.PARTIALLY_SENT.value
    else:
        order.status = P.PENDING.value
    await db.flush()


async def _reverse_unshipped_shortfall_topups(
    db: AsyncSession, order_id: uuid.UUID, user: User
) -> None:
    """Net out the part of a create-time shortfall top-up that never shipped.

    ``create_transfer_order`` raises the source's on-hand up front to cover the
    *requested* fan-out (the override "shortfall top-up"). The later send can ship
    less than that — a picker drops a line, or ships a partial — and there is no
    accept or cancel step that would ever put the difference back. Left alone, the
    unshipped remainder is phantom stock the source keeps forever (the bug behind
    ADJ-003147/ADJ-003148: two lines topped up +2 each, then sent 0, leaving +2
    each on the source's books).

    Once no child is ``pending`` — every leg has been sent or cancelled — compare
    each topped-up item's total top-up against what actually left across the
    order's children and reverse the excess with a matching negative
    ``QUANTITY_ADJUSTMENT`` under the same ``adjustment_group_id`` so the report
    reads the top-up and its reversal together. Only a send or a cancel can clear
    the last pending child (a receive cannot), and both callers hold the source's
    inventory lock when they call this.

    Guards that keep this from writing a *different* wrong number:
    * a physical count or opening balance for the item after the top-up already
      re-measured reality (both set an absolute quantity), so the top-up is no
      longer what is inflating on-hand — skip it;
    * the reversal is clamped to current on-hand so it can never drive the level
      negative, which ``post_transaction``'s prevent-negative guard would reject;
    * items already reversed for this group are skipped, so repeated calls within
      one send are idempotent.
    """
    order = (
        await db.execute(
            select(TransferOrder)
            .where(TransferOrder.id == order_id)
            .options(selectinload(TransferOrder.children))
        )
    ).scalar_one_or_none()
    if order is None or order.adjustment_group_id is None:
        return
    if any(c.status == TransferStatusEnum.PENDING.value for c in order.children):
        return  # more sends may still draw the top-up down

    group = order.adjustment_group_id

    # Per item: how much was topped up, and when the last top-up landed.
    topups = (
        await db.execute(
            select(
                InventoryTransactionItem.item_id,
                func.sum(InventoryTransactionItem.signed_quantity),
                func.max(InventoryTransaction.occurred_at),
            )
            .join(
                InventoryTransaction,
                InventoryTransaction.id == InventoryTransactionItem.transaction_id,
            )
            .where(
                InventoryTransaction.correction_group_id == group,
                InventoryTransaction.source_type == "transfer_shortfall_adjustment",
            )
            .group_by(InventoryTransactionItem.item_id)
        )
    ).all()
    if not topups:
        return

    # Items already reversed for this group — keeps the pass idempotent.
    already = set(
        (
            await db.execute(
                select(InventoryTransactionItem.item_id)
                .join(
                    InventoryTransaction,
                    InventoryTransaction.id == InventoryTransactionItem.transaction_id,
                )
                .where(
                    InventoryTransaction.correction_group_id == group,
                    InventoryTransaction.source_type == "transfer_shortfall_reversal",
                )
            )
        )
        .scalars()
        .all()
    )

    # What actually left the source across every child's send leg.
    sent_txn_ids = [
        c.sent_transaction_id
        for c in order.children
        if c.sent_transaction_id is not None
    ]
    sent_by_item: dict[uuid.UUID, Decimal] = {}
    if sent_txn_ids:
        for item_id, total in (
            await db.execute(
                select(
                    InventoryTransactionItem.item_id,
                    func.sum(InventoryTransactionItem.signed_quantity),
                )
                .where(InventoryTransactionItem.transaction_id.in_(sent_txn_ids))
                .group_by(InventoryTransactionItem.item_id)
            )
        ).all():
            # Send lines are signed negative; flip to a positive "shipped".
            sent_by_item[item_id] = -_q(total)

    source = await db.get(Branch, order.source_branch_id)
    if source is None:
        return

    for item_id, topped_up, topped_up_at in topups:
        if item_id in already:
            continue
        excess = _q(topped_up) - sent_by_item.get(item_id, _q(0))
        if excess <= 0:
            continue
        # A count or opening balance after the top-up already set an absolute
        # quantity, so the phantom is no longer what is inflating on-hand.
        recount = (
            await db.execute(
                select(InventoryTransaction.id)
                .join(
                    InventoryTransactionItem,
                    InventoryTransactionItem.transaction_id == InventoryTransaction.id,
                )
                .where(
                    InventoryTransaction.branch_id == order.source_branch_id,
                    InventoryTransaction.warehouse_id == order.source_warehouse_id,
                    InventoryTransactionItem.item_id == item_id,
                    InventoryTransaction.type.in_(
                        [
                            InventoryTransactionTypeEnum.INVENTORY_COUNT.value,
                            InventoryTransactionTypeEnum.OPENING_BALANCE.value,
                        ]
                    ),
                    InventoryTransaction.occurred_at > topped_up_at,
                )
                .limit(1)
            )
        ).first()
        if recount is not None:
            continue
        level = await inventory_service.level_for(
            db, item_id, order.source_warehouse_id
        )
        reverse_qty = min(excess, _q(level.quantity))
        if reverse_qty <= 0:
            continue
        await inventory_service.adjust_level(
            db,
            branch=source,
            user=user,
            item_id=item_id,
            quantity_delta=-reverse_qty,
            warehouse_id=order.source_warehouse_id,
            source_type="transfer_shortfall_reversal",
            source_id=str(order.id),
            correction_group_id=group,
            notes=f"Unshipped shortfall reversal for {order.reference}",
        )


async def _require_open_branches(db: AsyncSession, branch_ids: set) -> None:
    """Refuse a new transfer or return that names a closed branch.

    Pickers already offer only active branches, but the API is the contract: a
    stale form or a direct call must not ship stock to (or from) a branch that no
    longer trades, where nothing would ever receive or sell it.
    """
    closed = (
        (
            await db.execute(
                select(Branch.name).where(
                    Branch.id.in_(branch_ids),
                    or_(Branch.is_active.is_(False), Branch.deleted_at.is_not(None)),
                )
            )
        )
        .scalars()
        .all()
    )
    if closed:
        raise BadRequestError(f"{', '.join(sorted(closed))} is not an active branch")


async def create_transfer_order(
    db: AsyncSession,
    *,
    source_branch: Branch,
    user: User,
    items: list,
    kind: str = TransferKindEnum.TRANSFER.value,
    notes: str | None = None,
    required_date=None,
    client_request_id: str | None = None,
    production_items: list | None = None,
) -> TransferOrder:
    """Raise a parent order from one source branch, fanning out to many.

    ``items`` is a list of per-item allocations, each carrying ``item_id``,
    ``unit``, an ``override`` flag and ``allocations`` — a list of
    ``(branch_id, quantity)`` for the destinations this item goes to. One child
    ``Transfer`` is created per destination that receives a nonzero quantity of
    any item, each with its own lines. **No stock moves here.**

    ``production_items`` is the production half of a combined "transfer and
    production order": a list of ``(item_id, quantity, unit)`` for items to be
    *made* at the source branch. It creates a sibling :class:`ProductionOrder`
    with one pending line per item — again moving no stock (production posts when
    the source till marks a line produced). Each item must genuinely produce
    something (have a recipe); a non-recipe item is refused. An order may be
    production-only (no transfer ``items``).

    When the total of an item across all destinations exceeds the source's
    on-hand, the admin must set ``override=True`` on that item: a shortfall
    top-up ``QUANTITY_ADJUSTMENT`` is posted to the source at create time
    (grouped under the order's ``adjustment_group_id``, so the mini
    stock-adjustment report can read them back), raising on-hand to exactly cover
    the fan-out so no later send goes negative. Without the flag the create is
    refused, naming the shortfall.
    """
    production_items = production_items or []
    if not items:
        raise BadRequestError("A transfer order needs at least one line")
    await _require_open_branches(
        db,
        {source_branch.id}
        | {a.branch_id for entry in items for a in entry.allocations},
    )

    if client_request_id:
        existing = (
            await db.execute(
                select(TransferOrder).where(
                    TransferOrder.client_request_id == client_request_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return await load_transfer_order(db, existing.id)

    # Read on-hand and issue any override top-up under the source's inventory
    # lock — the same lock the sends will take — so the on-hand the override
    # corrects is the on-hand the sends draw down.
    await source_event_service.lock_branch_inventory(db, source_branch.id)
    source_warehouse = await inventory_service.default_warehouse(db, source_branch.id)

    resolved: list[dict] = []
    for entry in items:
        item = await db.get(InventoryItem, entry.item_id)
        if item is None:
            raise BadRequestError(f"Inventory item {entry.item_id} not found")
        unit = getattr(entry, "unit", "storage")
        factor = (
            Decimal("1")
            if unit == "ingredient"
            else Decimal(str(item.storage_to_ingredient_factor))
        )
        allocations = [
            (a.branch_id, _q(a.quantity))
            for a in entry.allocations
            if _q(a.quantity) > 0
        ]
        if not allocations:
            continue
        if any(branch_id == source_branch.id for branch_id, _ in allocations):
            raise BadRequestError("A branch cannot transfer to itself")
        total_ingredient = sum((qty * factor for _b, qty in allocations), Decimal("0"))
        resolved.append(
            {
                "item": item,
                "unit": unit,
                "factor": factor,
                "allocations": allocations,
                "override": bool(getattr(entry, "override", False)),
                "total_ingredient": total_ingredient,
            }
        )

    if not resolved:
        raise BadRequestError("A transfer order needs at least one line")

    order = TransferOrder(
        reference=await next_transfer_order_reference(db),
        kind=kind,
        status=TransferOrderStatusEnum.PENDING.value,
        source_branch_id=source_branch.id,
        source_warehouse_id=source_warehouse.id,
        business_date=await business_day_service.current_business_date(
            db, source_branch
        ),
        required_date=required_date,
        notes=notes,
        client_request_id=client_request_id,
        creator_id=user.id,
    )
    try:
        async with db.begin_nested():
            db.add(order)
            await db.flush()
    except IntegrityError:
        if client_request_id:
            existing = (
                await db.execute(
                    select(TransferOrder).where(
                        TransferOrder.client_request_id == client_request_id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return await load_transfer_order(db, existing.id)
        raise

    # Override top-ups first, so a later send cannot trip prevent-negative.
    adjustment_group: uuid.UUID | None = None
    for row in resolved:
        item = row["item"]
        level = await inventory_service.level_for(db, item.id, source_warehouse.id)
        on_hand = _q(level.quantity)
        shortfall = _q(row["total_ingredient"] - on_hand)
        if shortfall <= 0:
            continue
        if not row["override"]:
            raise BadRequestError(
                f"{item.name}: transferring {row['total_ingredient']} "
                f"{item.ingredient_unit} but only {on_hand} on hand. "
                "Set override to adjust stock and proceed."
            )
        if adjustment_group is None:
            adjustment_group = uuid.uuid4()
            order.adjustment_group_id = adjustment_group
        await inventory_service.adjust_level(
            db,
            branch=source_branch,
            user=user,
            item_id=item.id,
            quantity_delta=shortfall,
            warehouse_id=source_warehouse.id,
            source_type="transfer_shortfall_adjustment",
            source_id=str(order.id),
            correction_group_id=adjustment_group,
            notes=f"Shortfall top-up for {order.reference}",
        )

    # One child per destination branch, with that branch's lines.
    by_branch: dict[uuid.UUID, list[dict]] = {}
    for row in resolved:
        for branch_id, qty in row["allocations"]:
            by_branch.setdefault(branch_id, []).append({"row": row, "qty": qty})

    for branch_id, lines in by_branch.items():
        child = Transfer(
            transfer_order_id=order.id,
            reference=await next_transfer_reference(db),
            kind=kind,
            status=TransferStatusEnum.PENDING.value,
            branch_id=branch_id,
            source_branch_id=source_branch.id,
            source_warehouse_id=source_warehouse.id,
            business_date=order.business_date,
            creator_id=user.id,
        )
        db.add(child)
        await db.flush()
        for line in lines:
            row = line["row"]
            db.add(
                TransferLine(
                    transfer_id=child.id,
                    item_id=row["item"].id,
                    quantity=line["qty"],
                    approved_quantity=line["qty"],
                    unit=row["unit"],
                    conversion_factor=row["factor"],
                )
            )
    await db.flush()

    if production_items:
        await _build_production_order(
            db,
            source_branch=source_branch,
            source_warehouse_id=source_warehouse.id,
            user=user,
            production_items=production_items,
            business_date=order.business_date,
            transfer_order_id=order.id,
            notes=notes,
            client_request_id=(
                f"{client_request_id}:prod" if client_request_id else None
            ),
        )
    return await load_transfer_order(db, order.id)


async def create_return_order(
    db: AsyncSession,
    *,
    source_branch: Branch,
    destination_branch: Branch,
    user: User,
    lines: list,
    notes: str | None = None,
    client_request_id: str | None = None,
) -> TransferOrder:
    """A return is a single-child order (source → its return branch) that ships
    immediately: the till packs a box of goods going back and sends it, so the
    one child is created, marked sent, and — when the destination runs no POS —
    received straight away. It reuses the whole transfer machinery, differing only
    in kind and that each line carries a reason.
    """
    if not lines:
        raise BadRequestError("A return needs at least one line")
    if source_branch.id == destination_branch.id:
        raise BadRequestError("A branch cannot return to itself")
    await _require_open_branches(db, {source_branch.id, destination_branch.id})

    if client_request_id:
        existing = (
            await db.execute(
                select(TransferOrder).where(
                    TransferOrder.client_request_id == client_request_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return await load_transfer_order(db, existing.id)

    source_warehouse = await inventory_service.default_warehouse(db, source_branch.id)
    order = TransferOrder(
        reference=await next_transfer_order_reference(db),
        kind=TransferKindEnum.RETURN.value,
        status=TransferOrderStatusEnum.PENDING.value,
        source_branch_id=source_branch.id,
        source_warehouse_id=source_warehouse.id,
        business_date=await business_day_service.current_business_date(
            db, source_branch
        ),
        notes=notes,
        client_request_id=client_request_id,
        creator_id=user.id,
    )
    try:
        async with db.begin_nested():
            db.add(order)
            await db.flush()
    except IntegrityError:
        if client_request_id:
            existing = (
                await db.execute(
                    select(TransferOrder).where(
                        TransferOrder.client_request_id == client_request_id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return await load_transfer_order(db, existing.id)
        raise

    child = Transfer(
        transfer_order_id=order.id,
        reference=await next_transfer_reference(db),
        kind=TransferKindEnum.RETURN.value,
        status=TransferStatusEnum.PENDING.value,
        branch_id=destination_branch.id,
        source_branch_id=source_branch.id,
        source_warehouse_id=source_warehouse.id,
        business_date=order.business_date,
        creator_id=user.id,
    )
    db.add(child)
    await db.flush()
    for line in lines:
        item = await db.get(InventoryItem, line.item_id)
        if item is None:
            raise BadRequestError(f"Inventory item {line.item_id} not found")
        unit = getattr(line, "unit", "storage")
        db.add(
            TransferLine(
                transfer_id=child.id,
                item_id=line.item_id,
                quantity=_q(line.quantity),
                approved_quantity=_q(line.quantity),
                unit=unit,
                conversion_factor=(
                    Decimal("1")
                    if unit == "ingredient"
                    else Decimal(str(item.storage_to_ingredient_factor))
                ),
                variance_reason=getattr(line, "variance_reason", None),
            )
        )
    await db.flush()

    child = await load_transfer(db, child.id)
    await mark_transfer_sent(db, transfer=child, user=user)
    if not getattr(destination_branch, "uses_pos", True):
        child = await load_transfer(db, child.id)
        await receive_transfer(db, transfer=child, user=user)
    return await load_transfer_order(db, order.id)


# ─── Movement ─────────────────────────────────────────────────────────────────


async def cancel_transfer_order(
    db: AsyncSession, *, order_id: uuid.UUID, user: User
) -> TransferOrder:
    """Void every leg of an order that has not shipped yet — the console's
    cancel. Legs already sent or received are left exactly as they are (they
    are history, undone by a return, not a cancel). See ``_cancel_legs``."""
    order = await load_transfer_order(db, order_id)
    pending = [
        c.id for c in order.children if c.status == TransferStatusEnum.PENDING.value
    ]
    if not await _cancel_legs(db, order, pending, user):
        raise ConflictError(
            "Nothing left to cancel: every leg of this order has already been sent"
        )
    return await load_transfer_order(db, order_id)


async def cancel_transfer(
    db: AsyncSession, *, transfer_id: uuid.UUID, user: User
) -> Transfer:
    """Void one leg that has not shipped — the source till's cancel, which works
    a leg at a time because that is what its outgoing list shows."""
    transfer = await load_transfer(db, transfer_id)
    order = await load_transfer_order(db, transfer.transfer_order_id)
    if not await _cancel_legs(db, order, [transfer_id], user):
        raise ConflictError("This transfer has already been sent or cancelled")
    return await load_transfer(db, transfer_id)


async def _cancel_legs(
    db: AsyncSession, order: TransferOrder, leg_ids: list[uuid.UUID], user: User
) -> int:
    """Cancel the given legs that are still pending; return how many were.

    Moves no stock of its own: a pending leg never moved any. The one stock
    effect is the create-time shortfall top-up — once no leg is left pending
    nothing can ship against it, so the part that never left is reversed, the
    same way the last send does it, under the source's inventory lock as inside
    ``mark_transfer_sent``.
    """
    cancelled = 0
    for leg_id in leg_ids:
        # Lock and re-check: the source till may have sent this leg while the
        # request waited for the lock.
        leg = await _lock_transfer(db, leg_id)
        if (
            leg.status != TransferStatusEnum.PENDING.value
            or leg.sent_transaction_id is not None
        ):
            continue
        leg.status = TransferStatusEnum.CANCELLED.value
        cancelled += 1
    if not cancelled:
        return 0
    await db.flush()
    await _recompute_parent_status(db, order.id)
    await source_event_service.lock_branch_inventory(db, order.source_branch_id)
    await _reverse_unshipped_shortfall_topups(db, order.id, user)
    return cancelled


async def mark_transfer_sent(
    db: AsyncSession,
    *,
    transfer: Transfer,
    user: User,
    sent: dict[uuid.UUID, Decimal] | None = None,
) -> InventoryTransaction:
    """Ship one child from the source, decrementing its stock. Idempotent: a
    second call returns the transaction already posted.

    ``sent`` optionally overrides how much of each line actually leaves, keyed by
    ``TransferLine.id``. A line absent from the map ships its requested quantity,
    so a bodyless send is unchanged. A line whose sent quantity differs from its
    requested ``quantity`` is a *sending variance*, recorded on ``sent_quantity``
    (the requested ``quantity`` is left untouched as the baseline)."""
    transfer = await _lock_transfer(db, transfer.id)
    if transfer.sent_transaction_id is not None:
        return await inventory_service.load_transaction(
            db, transfer.sent_transaction_id
        )
    if transfer.status == TransferStatusEnum.CANCELLED.value:
        raise ConflictError("This transfer was cancelled")

    source = await db.get(Branch, transfer.source_branch_id)
    if source is None:
        raise NotFoundError("Source branch not found")
    # The source moving average is part of the immutable transfer snapshot, so it
    # must be read under the same branch lock that will issue the stock.
    await source_event_service.lock_branch_inventory(db, transfer.source_branch_id)
    source_warehouse = (
        await inventory_service.assert_warehouse_for_branch(
            db, transfer.source_warehouse_id, transfer.source_branch_id
        )
        if transfer.source_warehouse_id is not None
        else await inventory_service.default_warehouse(db, transfer.source_branch_id)
    )

    transaction = InventoryTransaction(
        reference=await inventory_service.next_reference(
            db, InventoryTransactionTypeEnum.TRANSFER_SEND.value
        ),
        type=InventoryTransactionTypeEnum.TRANSFER_SEND.value,
        status=TransactionStatusEnum.DRAFT.value,
        branch_id=transfer.source_branch_id,
        warehouse_id=source_warehouse.id,
        other_branch_id=transfer.branch_id,
        other_warehouse_id=transfer.warehouse_id,
        business_date=await business_day_service.current_business_date(db, source),
        creator_id=user.id,
        idempotency_key=f"transfer:{transfer.id}:send",
        source_type="transfer",
        source_id=str(transfer.id),
        notes=f"Transfer {transfer.reference}",
    )
    db.add(transaction)
    await db.flush()

    shipped: list[tuple[TransferLine, Decimal]] = []
    for line in transfer.items:
        if sent is not None and line.id in sent:
            quantity = _q(sent[line.id])
        else:
            quantity = _q(
                line.approved_quantity
                if line.approved_quantity is not None
                else line.quantity
            )
        # Record what left even when it is zero, so a line the picker dropped
        # reads as a shipped 0 (a variance against its request) rather than the
        # requested amount. Only a positive quantity moves stock.
        line.sent_quantity = quantity
        if quantity > 0:
            shipped.append((line, quantity))

    # The shipped lines' items and source levels in two reads rather than two
    # per line, all of them under the branch inventory lock taken above.
    items_by_id = (
        {
            item.id: item
            for item in (
                await db.execute(
                    select(InventoryItem).where(
                        InventoryItem.id.in_({line.item_id for line, _ in shipped})
                    )
                )
            ).scalars()
        }
        if shipped
        else {}
    )
    for line, _ in shipped:
        if line.item_id not in items_by_id:
            raise BadRequestError(f"Inventory item {line.item_id} not found")
    levels = await inventory_service.levels_for(
        db, [line.item_id for line, _ in shipped], source_warehouse.id
    )
    for line, quantity in shipped:
        item = items_by_id[line.item_id]
        level = levels[line.item_id]
        ingredient_cost = _c(level.average_cost)
        if ingredient_cost == 0:
            ingredient_cost = inventory_service.inventory_item_cost_for_unit(
                item, "ingredient"
            )
        db.add(
            InventoryTransactionItem(
                transaction_id=transaction.id,
                item_id=line.item_id,
                quantity=quantity,
                unit=line.unit,
                conversion_factor=line.conversion_factor,
                unit_cost=inventory_service.canonical_cost_for_unit(
                    item, ingredient_cost, line.unit
                ),
                notes=f"transfer_item:{line.id}",
            )
        )

    await db.flush()
    transaction = await inventory_service.load_transaction(db, transaction.id)
    posted = await inventory_service.post_transaction(
        db, transaction=transaction, user=user
    )
    transfer.sent_transaction_id = posted.id
    transfer.status = TransferStatusEnum.SENT.value
    await db.flush()
    await _recompute_parent_status(db, transfer.transfer_order_id)
    # Now that this leg has shipped, put back any create-time shortfall top-up
    # the order never sent (returns early while other legs are still pending).
    await _reverse_unshipped_shortfall_topups(db, transfer.transfer_order_id, user)

    # A destination that runs no POS (DSO, Karama) has no till to receive on:
    # book the shipment straight in so its on-hand is right and it is not left
    # forever "to receive" at a branch that cannot act on it.
    destination = await db.get(Branch, transfer.branch_id)
    if destination is not None and not getattr(destination, "uses_pos", True):
        fresh = await load_transfer(db, transfer.id)
        await receive_transfer(db, transfer=fresh, user=user)
    return posted


async def receive_transfer(
    db: AsyncSession,
    *,
    transfer: Transfer,
    user: User,
    received: dict[uuid.UUID, Decimal] | None = None,
    reasons: dict[uuid.UUID, str] | None = None,
) -> InventoryTransaction:
    """
    Book a shipped child into the destination — what actually arrived, which may
    be less **or more** than was sent.

    Same two-leg cost-carry as before: the sent leg's snapshot cost is read back
    off the ``transfer_item:{line.id}`` note; a short receipt leaves the shortfall
    on the sender's books (a transit loss they own), an over-receipt is a gain at
    the destination, both recorded on the line with the receiver's ``reason``.
    Posting a separate shrinkage/found movement here would double-count, because
    the send already moved the stock.
    """
    transfer = await _lock_transfer(db, transfer.id)
    if transfer.received_transaction_id is not None:
        return await inventory_service.load_transaction(
            db, transfer.received_transaction_id
        )
    if transfer.sent_transaction_id is None:
        raise ConflictError("This transfer has not been sent yet")

    destination = await db.get(Branch, transfer.branch_id)
    if destination is None:
        raise NotFoundError("Destination branch not found")
    sent_transaction = await inventory_service.load_transaction(
        db, transfer.sent_transaction_id
    )
    # Value the received layer at the cost the source FIFO layers *actually*
    # released — ``total_cost``, set by post_transaction on the send leg — divided
    # back to a per-unit figure, NOT the pre-post moving-average snapshot stamped
    # on ``unit_cost``. The two diverge whenever the source's oldest layers cost
    # differently from its blended average, which let a transfer silently change
    # network inventory value even at identical send/receive quantities: sent
    # value (FIFO) and received value (average) disagreed on the same goods
    # (costing audit G1). The receive line reuses the same unit and
    # conversion_factor, so a per-line-unit cost carries forward exactly. A
    # genuinely zero-cost source (total_cost 0) still carries 0 — there is no
    # price to invent at receive time; that is fixed at the source (recipe recost).
    sent_costs: dict[str, Decimal] = {}
    for sent_line in sent_transaction.items:
        if not (sent_line.notes and sent_line.notes.startswith("transfer_item:")):
            continue
        sent_qty = Decimal(str(sent_line.quantity))
        sent_costs[sent_line.notes] = (
            _c(Decimal(str(sent_line.total_cost or 0)) / sent_qty)
            if sent_qty > 0
            else _c(sent_line.unit_cost)
        )

    transaction = InventoryTransaction(
        reference=await inventory_service.next_reference(
            db, InventoryTransactionTypeEnum.TRANSFER_RECEIVE.value
        ),
        type=InventoryTransactionTypeEnum.TRANSFER_RECEIVE.value,
        status=TransactionStatusEnum.DRAFT.value,
        branch_id=transfer.branch_id,
        warehouse_id=transfer.warehouse_id,
        other_branch_id=transfer.source_branch_id,
        other_warehouse_id=transfer.source_warehouse_id,
        business_date=await business_day_service.current_business_date(db, destination),
        creator_id=user.id,
        idempotency_key=f"transfer:{transfer.id}:receive",
        source_type="transfer",
        source_id=str(transfer.id),
        notes=f"Transfer {transfer.reference}",
    )
    db.add(transaction)
    await db.flush()

    for line in transfer.items:
        sent = _q(line.sent_quantity)
        quantity = _q(received.get(line.id, sent)) if received else sent
        if reasons is not None and line.id in reasons:
            line.variance_reason = reasons[line.id] or None
        line.received_quantity = quantity if quantity > 0 else _q(0)
        if quantity <= 0:
            continue
        sent_cost = sent_costs.get(f"transfer_item:{line.id}")
        if sent_cost is None:
            if _q(line.sent_quantity) <= 0:
                raise BadRequestError(
                    "This line had nothing sent, so it cannot be received. "
                    "Record found stock as a count instead."
                )
            raise ConflictError(
                "The sent transfer is missing its immutable line cost snapshot"
            )
        db.add(
            InventoryTransactionItem(
                transaction_id=transaction.id,
                item_id=line.item_id,
                quantity=quantity,
                unit=line.unit,
                conversion_factor=line.conversion_factor,
                unit_cost=sent_cost,
                notes=f"transfer_item:{line.id}",
            )
        )

    await db.flush()
    transaction = await inventory_service.load_transaction(db, transaction.id)
    posted = await inventory_service.post_transaction(
        db, transaction=transaction, user=user
    )
    transfer.received_transaction_id = posted.id
    transfer.status = TransferStatusEnum.CLOSED.value
    await db.flush()
    await _recompute_parent_status(db, transfer.transfer_order_id)
    return posted


# ─── Production ───────────────────────────────────────────────────────────────


async def produce(
    db: AsyncSession,
    *,
    branch: Branch,
    user: User,
    item_id: uuid.UUID,
    quantity: Decimal,
    warehouse_id: uuid.UUID | None = None,
    notes: str | None = None,
    source_type: str = "production",
    source_id: str | None = None,
    business_date: str | None = None,
) -> tuple[InventoryTransaction, InventoryTransaction | None]:
    """
    Produce a batch of an item, consuming its bill of materials.

    Returns (production, consumption). Consumption is None when the item has no
    recipe — some businesses record production of bought-in goods purely to move
    them between units.

    The yield percentage is applied to the *output*: a recipe that loses 10% in
    baking produces 0.9 of what its inputs suggest, so cost per unit rises
    accordingly rather than the loss being invisible.

    ``source_type``/``source_id`` stamp the ledger movements' provenance. They
    default to ``"production"`` / the item id (the shift-report caller's shape);
    a production order passes ``"production_line"`` / the line id so the movement
    links back to the order line as well as through the line's
    ``production_transaction_id``.

    ``business_date`` overrides the day the movements are booked to. It defaults
    to the branch's *current* business date — right for a real-time till produce
    — but a shift report posted (approved) on a later day must book its
    production to the day the report is *for*, not the approver's clock, or a
    report approved next morning leaks its production onto that day's sheet.
    """
    output_quantity = _q(quantity)
    if output_quantity <= 0:
        raise BadRequestError("Production quantity must be positive")
    sid = source_id if source_id is not None else str(item_id)

    branch_settings = (
        await db.execute(
            select(BranchInventorySettings).where(
                BranchInventorySettings.branch_id == branch.id
            )
        )
    ).scalar_one_or_none()
    if (
        branch_settings is None
        or not branch_settings.inventory_enabled
        or not branch_settings.production_enabled
    ):
        raise ConflictError("Inventory production is not enabled for this branch")
    # One production batch is an atomic value flow: inputs, planned waste and
    # output all use costs observed under this branch's posting lock.
    await source_event_service.lock_branch_inventory(db, branch.id)

    item = await db.get(InventoryItem, item_id)
    if item is None:
        raise NotFoundError("Inventory item not found")

    if business_date is None:
        business_date = await business_day_service.current_business_date(db, branch)
    warehouse = (
        warehouse_id or (await inventory_service.default_warehouse(db, branch.id)).id
    )

    consumption: InventoryTransaction | None = None
    input_cost = Decimal("0")

    expanded = None
    used_versions: set[uuid.UUID] = set()
    try:
        expanded, used_versions = await recipe_service.expand_owner(
            db,
            kind="inventory_item",
            owner_id=item_id,
            multiplier=output_quantity,
        )
    except NotFoundError:
        # No versioned recipe: the batch consumes nothing and only the output
        # posts. (The legacy `inventory_item_ingredients` BOM this used to fall
        # back to was never populated and was dropped in 307_drop_dead_tables.)
        expanded = None

    recipe_lines: list[tuple[uuid.UUID, Decimal, Decimal, list, uuid.UUID | None]] = []
    if expanded is not None:
        for ingredient_id, line in expanded.items():
            version_id = (
                next(iter(line.recipe_version_ids))
                if len(line.recipe_version_ids) == 1
                else None
            )
            recipe_lines.append(
                (
                    ingredient_id,
                    line.quantity,
                    line.planned_waste,
                    line.paths,
                    version_id,
                )
            )

    def stock_cost(ingredient: InventoryItem | None, level) -> Decimal:
        """An ingredient's cost per ingredient unit off the shelf: the level's
        average when it has one, else the item's own cost."""
        if ingredient is None:
            return Decimal("0")
        if Decimal(str(level.average_cost or 0)) > 0:
            return inventory_service.canonical_cost_for_unit(
                ingredient, level.average_cost, "ingredient"
            )
        return inventory_service.inventory_item_cost_for_unit(ingredient, "ingredient")

    # A made intermediate (a stocked semi-finished line with its own recipe —
    # Lindor Topping, Kunafa Paste) is used from the shelf first, and only what
    # the shelf is missing is produced just in time, as its own batch with its
    # own correction group, before this batch consumes it: the ledger shows it
    # made (+) and used (−), its ingredients are drawn by that batch, and the
    # costing engine prices it from them. Same provenance as this batch, so the
    # ledger and the production report link it back to what it was made for.
    # Per ingredient: (quantity made, its batch cost, the shelf's cost before).
    made_for_batch: dict[uuid.UUID, tuple[Decimal, Decimal, Decimal]] = {}
    if expanded is not None:
        catalog = await recipe_service.load_active_catalog(db)
        for ingredient_id, used, _waste, _paths, _version in recipe_lines:
            ingredient = catalog.items.get(ingredient_id)
            if (
                ingredient is None
                or used <= 0
                or not recipe_service.is_made_intermediate(catalog, ingredient)
            ):
                continue
            level = await inventory_service.level_for(db, ingredient_id, warehouse)
            # Levels hold storage units; `used` is in ingredient units.
            on_hand = Decimal(str(level.quantity or 0)) * Decimal(
                str(ingredient.storage_to_ingredient_factor or 1)
            )
            missing = _q(used - max(on_hand, Decimal("0")))
            if missing <= 0:
                continue
            shelf_cost = stock_cost(ingredient, level)
            made, _ = await produce(
                db,
                branch=branch,
                user=user,
                item_id=ingredient_id,
                quantity=missing,
                warehouse_id=warehouse,
                notes=f"Made for {output_quantity} x {item.name}",
                source_type=source_type,
                source_id=sid,
                business_date=business_date,
            )
            # Per ingredient unit, the unit the consumption line below is in.
            made_for_batch[ingredient_id] = (
                missing,
                Decimal(str(made.items[0].unit_cost)),
                shelf_cost,
            )

    correction_group = uuid.uuid4()
    if recipe_lines:
        consumption = InventoryTransaction(
            reference=await inventory_service.next_reference(
                db, InventoryTransactionTypeEnum.CONSUMPTION_FROM_PRODUCTION.value
            ),
            type=InventoryTransactionTypeEnum.CONSUMPTION_FROM_PRODUCTION.value,
            status=TransactionStatusEnum.DRAFT.value,
            branch_id=branch.id,
            warehouse_id=warehouse,
            business_date=business_date,
            creator_id=user.id,
            correction_group_id=correction_group,
            source_type=source_type,
            source_id=sid,
            notes=f"Ingredients for {output_quantity} x {item.name}",
            items=[],
        )
        db.add(consumption)
        await db.flush()

        planned_waste_lines = []
        for ingredient_id, used, planned_waste, paths, version_id in recipe_lines:
            ingredient = await db.get(InventoryItem, ingredient_id)
            level = await inventory_service.level_for(db, ingredient_id, warehouse)
            # `used` is in the ingredient's ingredient unit, so cost is per that
            # unit (the canonical per-storage average divided by the factor), and
            # the line carries the item's factor so post_transaction converts the
            # consumption to the storage units taken off the shelf.
            ing_factor = (
                Decimal(str(ingredient.storage_to_ingredient_factor or 1))
                if ingredient
                else Decimal("1")
            )
            if ingredient_id in made_for_batch:
                # What came off the shelf at its cost, the rest at the batch's.
                made_qty, made_cost, shelf_cost = made_for_batch[ingredient_id]
                cost = _c(
                    (made_qty * made_cost + (used - made_qty) * shelf_cost) / used
                )
            else:
                cost = _c(stock_cost(ingredient, level))
            input_cost += used * cost
            consumed = _q(used - planned_waste)
            if consumed > 0:
                consumption.items.append(
                    InventoryTransactionItem(
                        item_id=ingredient_id,
                        quantity=consumed,
                        unit="ingredient",
                        conversion_factor=ing_factor,
                        unit_cost=cost,
                        recipe_version_id=version_id,
                        recipe_path=paths,
                    )
                )
            if planned_waste > 0:
                planned_waste_lines.append(
                    (ingredient_id, planned_waste, cost, paths, version_id, ing_factor)
                )

        await db.flush()
        consumption = await inventory_service.load_transaction(db, consumption.id)
        consumption = await inventory_service.post_transaction(
            db, transaction=consumption, user=user
        )

        if planned_waste_lines:
            waste = InventoryTransaction(
                reference=await inventory_service.next_reference(
                    db, InventoryTransactionTypeEnum.WASTE_FROM_PRODUCTION.value
                ),
                type=InventoryTransactionTypeEnum.WASTE_FROM_PRODUCTION.value,
                status=TransactionStatusEnum.DRAFT.value,
                branch_id=branch.id,
                warehouse_id=warehouse,
                business_date=business_date,
                creator_id=user.id,
                correction_group_id=correction_group,
                source_type="production_yield",
                source_id=sid,
                notes=f"Planned recipe yield loss for {output_quantity} x {item.name}",
                items=[],
            )
            db.add(waste)
            await db.flush()
            for (
                ingredient_id,
                wasted,
                cost,
                paths,
                version_id,
                ing_factor,
            ) in planned_waste_lines:
                waste.items.append(
                    InventoryTransactionItem(
                        item_id=ingredient_id,
                        quantity=wasted,
                        unit="ingredient",
                        conversion_factor=ing_factor,
                        unit_cost=cost,
                        recipe_version_id=version_id,
                        recipe_path=paths,
                    )
                )
            await db.flush()
            waste = await inventory_service.load_transaction(db, waste.id)
            await inventory_service.post_transaction(db, transaction=waste, user=user)

    # Yield loss raises the unit cost of what actually came out of the oven.
    net_output = (
        output_quantity
        if expanded is not None
        else production_output(output_quantity, item.yield_percentage)
    )
    unit_cost = (
        production_unit_cost(input_cost, net_output)
        if recipe_lines
        else inventory_service.inventory_item_cost_for_unit(item, "ingredient")
    )

    production = InventoryTransaction(
        reference=await inventory_service.next_reference(
            db, InventoryTransactionTypeEnum.PRODUCTION.value
        ),
        type=InventoryTransactionTypeEnum.PRODUCTION.value,
        status=TransactionStatusEnum.DRAFT.value,
        branch_id=branch.id,
        warehouse_id=warehouse,
        business_date=business_date,
        creator_id=user.id,
        correction_group_id=correction_group,
        source_type=source_type,
        source_id=sid,
        notes=notes,
        items=[],
    )
    db.add(production)
    await db.flush()
    active_output_version = await recipe_service.active_version(
        db, "inventory_item", item_id
    )
    production.items.append(
        InventoryTransactionItem(
            item_id=item_id,
            quantity=net_output,
            unit="ingredient",
            conversion_factor=Decimal(str(item.storage_to_ingredient_factor or 1)),
            unit_cost=unit_cost,
            recipe_version_id=active_output_version.id
            if active_output_version
            else None,
            # A list of hop-lists, matching the consumption poster's shape
            # (list[list[dict[str, str]]]) so the shared schema is one type, not a
            # widened `list[Any]`. The produced good is one hop per recipe version
            # that fed it.
            recipe_path=[
                [{"recipe_version_id": str(value), "owner_id": str(item_id)}]
                for value in sorted(used_versions, key=str)
            ],
        )
    )
    await db.flush()

    production = await inventory_service.load_transaction(db, production.id)
    production = await inventory_service.post_transaction(
        db, transaction=production, user=user
    )
    return production, consumption


# ─── Production orders ──────────────────────────────────────────────────────────
#
# The production half of a "transfer and production order". Creating one moves no
# stock; each line posts its PRODUCTION movement (through `produce()` above) only
# when the source till marks it produced. A line can also be cancelled with a note
# (no movement) or have its quantity adjusted before producing.


async def next_production_order_reference(db: AsyncSession) -> str:
    """A production order reference (PDO-…). Shares the global inventory sequence
    so the number is unique regardless of prefix."""
    return await inventory_service.next_inventory_reference(db, "PDO")


async def load_production_order(
    db: AsyncSession, order_id: uuid.UUID
) -> ProductionOrder:
    """A production order with its lines."""
    order = (
        (
            await db.execute(
                select(ProductionOrder)
                .where(ProductionOrder.id == order_id)
                .options(selectinload(ProductionOrder.lines))
            )
        )
        .scalars()
        .unique()
        .one_or_none()
    )
    if order is None:
        raise NotFoundError("Production order not found")
    return order


async def _lock_production_line(db: AsyncSession, line_id: uuid.UUID) -> ProductionLine:
    """Serialize a single line's transition so two tills cannot both produce it."""
    line = (
        await db.execute(
            select(ProductionLine)
            .where(ProductionLine.id == line_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if line is None:
        raise NotFoundError("Production line not found")
    return line


async def _recompute_production_status(db: AsyncSession, order_id: uuid.UUID) -> None:
    """Roll the lines' statuses up onto the production order, under a parent lock."""
    order = (
        await db.execute(
            select(ProductionOrder)
            .where(ProductionOrder.id == order_id)
            .options(selectinload(ProductionOrder.lines))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if order is None:
        return
    L = ProductionLineStatusEnum
    P = ProductionOrderStatusEnum
    live = [ln for ln in order.lines if ln.status != L.CANCELLED.value]
    if not live:
        order.status = P.CANCELLED.value
    elif all(ln.status == L.PRODUCED.value for ln in live):
        order.status = P.PRODUCED.value
    elif any(ln.status == L.PRODUCED.value for ln in live):
        order.status = P.PARTIALLY_PRODUCED.value
    else:
        order.status = P.PENDING.value
    await db.flush()


async def _build_production_order(
    db: AsyncSession,
    *,
    source_branch: Branch,
    source_warehouse_id: uuid.UUID | None,
    user: User,
    production_items: list,
    business_date: str,
    transfer_order_id: uuid.UUID | None,
    notes: str | None,
    client_request_id: str | None,
    origin: str = ProductionOrderOriginEnum.ADMIN.value,
) -> ProductionOrder:
    """Create a ProductionOrder + one pending line per makeable item. No movement.

    Every item must genuinely produce something (have an active recipe); a
    non-recipe item is refused, since the grid should never have offered
    it. Idempotent on ``client_request_id``.

    An order raised at a register (`origin='pos'`) is printed there as it is
    made, so it is stamped auto-printed: the till's open-of-day auto-print is for
    orders raised elsewhere and must not print this one a second time.
    """
    if client_request_id:
        existing = (
            await db.execute(
                select(ProductionOrder).where(
                    ProductionOrder.client_request_id == client_request_id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return await load_production_order(db, existing.id)

    order = ProductionOrder(
        reference=await next_production_order_reference(db),
        status=ProductionOrderStatusEnum.PENDING.value,
        source_branch_id=source_branch.id,
        source_warehouse_id=source_warehouse_id,
        transfer_order_id=transfer_order_id,
        business_date=business_date,
        notes=notes,
        client_request_id=client_request_id,
        creator_id=user.id,
        origin=origin,
        auto_printed_at=(
            utcnow() if origin == ProductionOrderOriginEnum.POS.value else None
        ),
    )
    try:
        async with db.begin_nested():
            db.add(order)
            await db.flush()
    except IntegrityError:
        if client_request_id:
            existing = (
                await db.execute(
                    select(ProductionOrder).where(
                        ProductionOrder.client_request_id == client_request_id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return await load_production_order(db, existing.id)
        raise

    made_a_line = False
    for entry in production_items:
        # ``entry.quantity`` is in **owner units** — the unit the ledger and every
        # inventory report speak, and the historical meaning of this field, so a
        # client that predates the recipe-basis UI still books correctly (no
        # ambiguous basis-on-the-wire that a version skew could misread). The basis
        # is a *display* projection: snapshot basis/yield from the item's current
        # active recipe (so a later change flows into the next order, not this one)
        # and derive the basis count from the owner quantity for the UI/printout.
        owner_qty = _q(entry.quantity)
        if owner_qty <= 0:
            continue
        item = await db.get(InventoryItem, entry.item_id)
        if item is None:
            raise BadRequestError(f"Inventory item {entry.item_id} not found")
        if not await recipe_service.item_produces_something(db, entry.item_id):
            raise BadRequestError(
                f"{item.name} has no recipe, so it cannot be produced"
            )
        basis, batch_yield = await recipe_service.item_production_basis(
            db, entry.item_id
        )
        basis_qty = (
            _q(owner_qty / batch_yield)
            if batch_yield is not None and batch_yield > 0
            else owner_qty
        )
        unit = getattr(entry, "unit", "storage")
        factor = (
            Decimal("1")
            if unit == "ingredient"
            else Decimal(str(item.storage_to_ingredient_factor))
        )
        db.add(
            ProductionLine(
                production_order_id=order.id,
                item_id=entry.item_id,
                planned_quantity=owner_qty,
                planned_basis_quantity=basis_qty,
                basis=basis,
                batch_yield=batch_yield,
                unit=unit,
                conversion_factor=factor,
                status=ProductionLineStatusEnum.PENDING.value,
            )
        )
        made_a_line = True

    if not made_a_line:
        raise BadRequestError("A production order needs at least one line")
    await db.flush()
    return await load_production_order(db, order.id)


async def create_production_order(
    db: AsyncSession,
    *,
    source_branch: Branch,
    user: User,
    production_items: list,
    notes: str | None = None,
    client_request_id: str | None = None,
    origin: str = ProductionOrderOriginEnum.ADMIN.value,
) -> ProductionOrder:
    """Raise a production-only order at the source branch (no transfers). No stock
    moves until a line is produced."""
    if not production_items:
        raise BadRequestError("A production order needs at least one line")
    source_warehouse = await inventory_service.default_warehouse(db, source_branch.id)
    business_date = await business_day_service.current_business_date(db, source_branch)
    return await _build_production_order(
        db,
        source_branch=source_branch,
        source_warehouse_id=source_warehouse.id,
        user=user,
        production_items=production_items,
        business_date=business_date,
        transfer_order_id=None,
        notes=notes,
        client_request_id=client_request_id,
        origin=origin,
    )


async def produce_line(
    db: AsyncSession,
    *,
    line_id: uuid.UUID,
    user: User,
    quantity: Decimal | None = None,
    notes: str | None = None,
) -> ProductionLine:
    """Mark one production line produced, posting its PRODUCTION movement now.

    ``quantity`` overrides the planned amount (the till may adjust before
    producing); omitted, the planned quantity is used. Refuses a line that is not
    still pending — the re-produce guard.
    """
    line = await _lock_production_line(db, line_id)
    if line.status != ProductionLineStatusEnum.PENDING.value:
        raise ConflictError("This line has already been produced or cancelled")
    order = await db.get(ProductionOrder, line.production_order_id)
    if order is None:
        raise NotFoundError("Production order not found")
    branch = await db.get(Branch, order.source_branch_id)
    if branch is None:
        raise NotFoundError("Source branch not found")
    # The override is in **owner units** (the ledger's unit and this field's
    # historical meaning) — the client converts a batch count to units before
    # sending, so a version skew can never turn "2 batches" into 2 units. The
    # basis count we record for display is derived back from the owner quantity.
    is_batch = line.basis == RecipeBasisEnum.BATCH.value and line.batch_yield
    if quantity is not None:
        owner_qty = _q(quantity)
        qty_basis = (
            _q(owner_qty / Decimal(str(line.batch_yield))) if is_batch else owner_qty
        )
    else:
        owner_qty = _q(line.planned_quantity)
        qty_basis = (
            _q(line.planned_basis_quantity)
            if line.planned_basis_quantity is not None
            else owner_qty
        )
    if owner_qty <= 0:
        raise BadRequestError("Production quantity must be positive")

    production, _consumption = await produce(
        db,
        branch=branch,
        user=user,
        item_id=line.item_id,
        quantity=owner_qty,
        warehouse_id=order.source_warehouse_id,
        notes=notes or f"Production order {order.reference} · line {line.id}",
        source_type="production_line",
        source_id=str(line.id),
    )
    line.produced_quantity = owner_qty
    line.produced_basis_quantity = qty_basis
    line.status = ProductionLineStatusEnum.PRODUCED.value
    line.production_transaction_id = production.id
    line.produced_at = utcnow()
    line.produced_by_id = user.id
    await db.flush()
    await _recompute_production_status(db, order.id)
    return line


async def cancel_production_line(
    db: AsyncSession,
    *,
    line_id: uuid.UUID,
    user: User,
    note: str,
) -> ProductionLine:
    """Cancel one pending line with a required note. Moves no stock."""
    if not note or not note.strip():
        raise BadRequestError("A cancellation note is required")
    line = await _lock_production_line(db, line_id)
    if line.status != ProductionLineStatusEnum.PENDING.value:
        raise ConflictError("This line has already been produced or cancelled")
    line.status = ProductionLineStatusEnum.CANCELLED.value
    line.cancel_note = note.strip()
    await db.flush()
    await _recompute_production_status(db, line.production_order_id)
    return line


async def produce_all(
    db: AsyncSession, *, order_id: uuid.UUID, user: User
) -> ProductionOrder:
    """Mark every still-pending line of an order produced, in one action."""
    order = await load_production_order(db, order_id)
    for line in order.lines:
        if line.status == ProductionLineStatusEnum.PENDING.value:
            await produce_line(db, line_id=line.id, user=user)
    return await load_production_order(db, order_id)
