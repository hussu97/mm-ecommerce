"""The POS order engine's HTTP surface, plus the kitchen display feed."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from sqlalchemy import exists, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, raiseload, selectinload

from app.core import search as search_text
from app.core import trading_hours
from app.core.deps import get_current_active_user, get_db
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.core.permissions import ensure, require
from app.models import (
    Branch,
    DeliveryMethodEnum,
    KitchenTicket,
    Order,
    OrderItem,
    OrderItemStatusEnum,
    OrderSourceEnum,
    OrderStatusEnum,
    PosOrderStatusEnum,
    PosTable,
    Section,
    StatusSourceEnum,
    Till,
    acting_as,
)
from app.models.base import utcnow
from app.models.marketplace_return import (
    MarketplaceReturn,
    MarketplaceReturnStatusEnum,
)
from app.models.user import User
from app.schemas.courier import CourierBadge
from app.schemas.marketplace_return import MarketplaceReturnInfo
from app.schemas.pos_order import (
    AddItemRequest,
    ApplyChargeRequest,
    ApplyCouponRequest,
    ApplyDiscountRequest,
    AssignDriverRequest,
    ChangeTableRequest,
    JoinOrderRequest,
    KitchenTicketResponse,
    OpenOrderRequest,
    OrderItemResponse,
    PaymentRequest,
    PosOrderResponse,
    ReturnItemRequest,
    ScheduleOrderRequest,
    SplitOrderRequest,
    SplitOrderResponse,
    VoidItemRequest,
    VoidOrderRequest,
)
from app.schemas.surcharge import SurchargeLine
from app.services import (
    branch_holiday_service,
    branch_hours_service,
    crud_service,
    email_service,
    option_snapshot,
)
from app.services.delivery import address_format, driver_proximity
from app.services.inventory.access_service import (
    assert_branch_access,
    branch_filter,
    is_estate_wide,
)
from app.services.orders import order_lifecycle, order_service
from app.services.pos import pos_order_service, pos_orders_etag, till_service

logger = logging.getLogger(__name__)

router = APIRouter()


def _list_load_options():
    """
    Everything `_serialise` reads off a relationship, eager-loaded.

    A named function rather than five lines inside the endpoint so a test can
    build the same query without a database. It is not decoration: a wrong
    attribute name here raises only when SQLAlchemy resolves the option against
    the mapper — at request time, on the endpoint that feeds both the order
    history and the register's incoming-order poll. `selectinload(Order.branch)`
    shipped once with no `branch` relationship on the model and took both out
    with a 500 until it was noticed, which is what
    `test_pos_order_list_query.py` now prevents.
    """
    return (
        selectinload(Order.items),
        selectinload(Order.payments),
        selectinload(Order.order_charges),
        selectinload(Order.order_discounts),
        selectinload(Order.order_taxes),
        # The one-row relationships ride the order query as LEFT OUTER JOINs
        # rather than a round trip each: at most one row per order (unique
        # `order_id`, or a many-to-one), so the join cannot multiply the rows
        # the LIMIT counts. This is the register's most-polled query.
        #
        # `_serialise` reads the courier and zone off this, and a lazy load
        # inside an async request raises MissingGreenlet rather than quietly
        # issuing a second query.
        joinedload(Order.delivery),
        # The return PIN of a marketplace order coming back (`return_info`).
        joinedload(Order.marketplace_return),
        # The receipt's trade licence (`legal_entity`) — `selectin` on the
        # model, which would be one more round trip here.
        joinedload(Order.legal_entity),
        # The branch's coordinates, for the driver's distance. Its own
        # `selectin` maps (aggregators, Foodics, GrubOps, channel tax) are four
        # more round trips nothing in the response reads — refused loudly
        # rather than skipped quietly, so a serialiser that starts reading one
        # fails its test instead of rendering an empty list.
        joinedload(Order.branch).options(
            raiseload(Branch.channel_tax_configs),
            raiseload(Branch.aggregator_maps),
            raiseload(Branch.foodics_map),
            raiseload(Branch.grubops_location),
        ),
    )


def _ordered_page(stmt, *, limit: int, offset: int):
    """
    The register list's stable order plus its paging window.

    A named function, like `_list_load_options`, so the offset guarantee is
    asserted against the endpoint's *own* construct rather than a copy (see
    `test_pos_order_list_query.py`). `Order.id` is the final sort key on purpose:
    `opened_at` and `created_at` can tie — a burst of website orders lands in the
    same instant — and without a unique tiebreaker the same row can straddle a
    page boundary, so the infinite-scroll register would skip or duplicate it as
    the cashier pages through a busy day.
    """
    return (
        stmt.order_by(
            Order.opened_at.desc().nullslast(),
            Order.created_at.desc(),
            Order.id.desc(),
        )
        .limit(limit)
        .offset(offset)
    )


def _serialise(order: Order) -> PosOrderResponse:
    payload = PosOrderResponse.model_validate(order)
    payload.customer_id = order.user_id
    payload.amount_paid = order.amount_paid
    payload.balance_due = order.balance_due
    payload.delivery_address = address_format.one_line(order.shipping_address_snapshot)
    payload.fee_lines = SurchargeLine.fees_of(order)
    # Flattened off the delivery row for the same reason as the address: the
    # register prints a receipt, not an object graph, and the counter needs the
    # courier and the zone on the paper. `provider` is the live answer rather
    # than `original_provider` — the receipt has to name whoever is actually
    # coming, not who the map said would come at checkout.
    #
    # Guarded on the relationship actually being loaded. Every query that feeds
    # this eager-loads it, but `_serialise` is called from two dozen places and
    # a future one that forgets would otherwise raise MissingGreenlet at
    # attribute access — turning a missing courier name into a 500 on the
    # receipt path. Nulls are the right degradation here; a receipt without the
    # zone still prints.
    if "delivery" not in inspect(order).unloaded and order.delivery is not None:
        payload.delivery_provider = order.delivery.provider
        payload.delivery_zone_name = order.delivery.zone_name
        payload.courier_reference = order.delivery.courier_reference
        payload.driver_name = order.delivery.driver_name
        payload.driver_phone = order.delivery.driver_phone
        payload.driver_assignment_count = order.delivery.driver_assignment_count
        payload.driver_location_at = order.delivery.driver_location_at
        # Computed here rather than on the terminal, and for the same reason the
        # money is: two screens deriving a kilometre from raw coordinates would
        # eventually disagree about the same driver. `to_pickup` declines far
        # more often than it answers — no position, a stale one, or a parcel
        # already collected — and null is the honest reading of every one of
        # those. The branch is guarded the same way the courier is, because a
        # caller that forgot to load it must cost a missing distance and not a
        # 500 on the receipt path.
        if "branch" not in inspect(order).unloaded:
            proximity = driver_proximity.to_pickup(order.delivery, order.branch)
            payload.driver_distance_km = proximity.distance_km if proximity else None
    # An aggregator order has no MM delivery row — the marketplace's own rider
    # carries it — so its driver-facing number is the short pickup code we
    # derived at ingest, not a courier reference. Put it where the ticket
    # already looks (`courier_reference` prints ahead of the long external id),
    # so the driver reads "1445", not the 16-digit marketplace order id.
    if order.source == "aggregator" and order.aggregator_display_code:
        payload.courier_reference = order.aggregator_display_code
    # The aggregator's rider, onto the same driver fields the packed screen
    # already renders for an MM courier — so the board card shows a name and a
    # number whatever carries the order. Null until the marketplace assigns one,
    # and there is no live GPS in the GrubOps payload, so no distance follows.
    if order.source == "aggregator":
        payload.driver_name = order.aggregator_driver_name
        payload.driver_phone = order.aggregator_driver_phone
    # Who is carrying it, for the board and cards. The marketplace for an
    # aggregator order; the dispatched courier for a website one.
    payload.courier = CourierBadge.for_order(
        source=order.source,
        aggregator_channel=order.aggregator_channel,
        delivery_provider=payload.delivery_provider,
    )
    # A hint for the terminal, not the enforcement — `accept_order` asks the
    # question again with the hours and closed days resolved from the weekly
    # schedule. This is a sync serialiser with no db, so it cannot resolve the
    # window; it passes None (an optimistic hint), and a wrong hint costs a 409
    # and an alarm rather than a driver at a shut shop.
    payload.may_auto_accept = pos_order_service.may_auto_accept(order, None)
    # Guarded like the courier: only when the query loaded it (both the list and
    # `get_order` do), so a caller that forgot costs a missing PIN, not a 500.
    if "marketplace_return" not in inspect(order).unloaded:
        payload.return_info = MarketplaceReturnInfo.of(order.marketplace_return)
    # Written out rather than left to the enum's `str` base, so the register
    # reads `"packed"` and never `"OrderStatusEnum.PACKED"`.
    payload.status = order.status.value if order.status is not None else None
    # Voided lines stay in the database for audit but never render on the check.
    payload.items = [
        OrderItemResponse.model_validate(i) for i in order.items if i.status != "void"
    ]
    # One modifier shape, whichever checkout wrote it. The website and the
    # counter write different keys into the same column, and the register knows
    # only the counter's — so a website order with a flavour on it failed to
    # decode, which takes the entire response with it rather than one line.
    for item, row in zip(payload.items, [i for i in order.items if i.status != "void"]):
        item.selected_options_snapshot = option_snapshot.for_register(
            row.selected_options_snapshot
        )
    return payload


async def _load(db: AsyncSession, order_id: uuid.UUID) -> Order:
    return await pos_order_service.get_order(db, order_id)


async def _resolve_till(
    db: AsyncSession,
    till_id: uuid.UUID | None,
    order: Order | None = None,
    *,
    user: User,
) -> Till | None:
    target = till_id or (order.till_id if order else None)
    if target is None:
        return None
    till = await db.get(Till, target)
    if till is None:
        raise NotFoundError("Till not found")
    # A cashier may only ring money into their own drawer; admins may touch any.
    # Without this a terminal could pass another cashier's `till_id` and post a
    # sale (or a payment) into their drawer (F-POS-14). Ownership is a property of
    # the row, so it is checked here rather than by `require()` — the same rule
    # and wording as `tills._assert_can_touch`.
    if till.user_id != user.id and not user.is_admin:
        raise ForbiddenError("This till belongs to another user")
    return till


# ─── Lifecycle ────────────────────────────────────────────────────────────────


@router.get("", response_model=list[PosOrderResponse])
async def list_orders(
    branch_id: uuid.UUID | None = None,
    business_date: str | None = None,
    pos_status: str | None = None,
    order_type: str | None = None,
    open_only: bool = False,
    # Only marketplace orders on their way back (a return PIN pending or known).
    # The register's return-docket fallback poll; a handful of rows at most.
    returns_pending: bool = False,
    # Pay-later checks: open counter checks with food already in the kitchen —
    # the register's "Sent to kitchen" tab. Not scoped by business date, so a
    # check fired before the day's cut-off does not vanish from the tab.
    in_kitchen: bool = False,
    q: str | None = None,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("orders.read")),
    # Injected by FastAPI; defaulted so a test can call the handler directly.
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
):
    # Before the ETag short-cut: a branch the caller does not work at is
    # refused, and with no branch a branch-bound caller sees only their own.
    scope = await branch_filter(db, user, Order.branch_id, branch_id)
    # A register that opted in (`X-POS-ETag: 1`) and still holds the answer is
    # told so before a single order is loaded — see `pos_orders_etag`. The
    # generation is read *before* the orders: a write that lands in between
    # bumps it after this read, so the token handed out below can only ever be
    # older than the rows it describes, never newer.
    etag_key = None
    # The ETag names the generation of the rows a query string selects; a
    # branch-bound caller asking for every branch gets a narrower answer than
    # the same query string from an estate-wide one, so no token for it.
    cacheable = branch_id is not None or is_estate_wide(user)
    if (
        cacheable
        and request is not None
        and pos_orders_etag.wants_etag(request.headers)
    ):
        etag_key = await pos_orders_etag.list_key(
            branch_id, request.query_params.multi_items()
        )
        held = etag_key and pos_orders_etag.matching_etag(
            request.headers.get("If-None-Match"), etag_key
        )
        if held:
            return _not_modified(held)

    # An unpaid storefront order is not on this list. See
    # `pos_order_service.paid_for_clause` — the counter is told about a website
    # order when the money lands, not when the checkout page was opened.
    stmt = select(Order).where(
        Order.is_pos.is_(True), pos_order_service.paid_for_clause()
    )
    if scope is not None:
        stmt = stmt.where(scope)
    if business_date:
        stmt = stmt.where(Order.business_date == business_date)
    if pos_status:
        stmt = stmt.where(Order.pos_status == pos_status)
    if order_type:
        stmt = stmt.where(Order.order_type == order_type)
    if open_only:
        stmt = stmt.where(Order.pos_status.in_(sorted(pos_order_service.OPEN_STATUSES)))
    if in_kitchen:
        stmt = stmt.where(
            Order.source == OrderSourceEnum.CASHIER.value,
            Order.pos_status == PosOrderStatusEnum.ACTIVE.value,
            exists().where(
                OrderItem.order_id == Order.id,
                OrderItem.sent_to_kitchen_at.is_not(None),
                OrderItem.status.is_distinct_from(OrderItemStatusEnum.VOID.value),
            ),
        )
    if returns_pending:
        # An IN over the (tiny) returns table, so the plan starts there rather
        # than at the branch's whole order history.
        stmt = stmt.where(
            Order.id.in_(
                select(MarketplaceReturn.order_id).where(
                    MarketplaceReturn.status.in_(
                        (
                            MarketplaceReturnStatusEnum.PIN_PENDING.value,
                            MarketplaceReturnStatusEnum.AWAITING_RETURN.value,
                        )
                    )
                )
            )
        )
    if q and q.strip():
        # Server-side search over the whole (day's) list, not the loaded page:
        # every identifier someone arrives holding — order/check number, the
        # customer's name or phone, a marketplace's own reference/channel — and
        # the products on the order.
        needle = q.strip()
        conditions = [
            search_text.contains(Order.order_number, needle),
            search_text.contains(Order.customer_name, needle),
            search_text.contains(Order.customer_phone, needle),
            search_text.contains(Order.external_reference, needle),
            search_text.contains(Order.aggregator_channel, needle),
            exists().where(
                OrderItem.order_id == Order.id,
                search_text.contains(OrderItem.product_name, needle),
            ),
        ]
        # `check_number` is an integer counter; match it only on a numeric query.
        if needle.isdigit():
            conditions.append(Order.check_number == int(needle))
        stmt = stmt.where(or_(*conditions))
    stmt = _ordered_page(
        stmt.options(*_list_load_options()), limit=limit, offset=offset
    )
    orders = list((await db.execute(stmt)).scalars().unique().all())
    payload = [_serialise(o) for o in orders]
    if etag_key and response is not None:
        _tag(response, etag_key, pos_orders_etag.valid_until(orders))
    return payload


def _not_modified(etag: str) -> Response:
    return Response(
        status_code=status.HTTP_304_NOT_MODIFIED,
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


def _tag(response: Response, key: str, until: int) -> None:
    response.headers["ETag"] = pos_orders_etag.make_etag(key, until)
    # Revalidate every time: the register decides when to ask, not a cache.
    response.headers["Cache-Control"] = "no-cache"


@router.post("", response_model=PosOrderResponse, status_code=status.HTTP_201_CREATED)
async def open_order(
    data: OpenOrderRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    branch = await crud_service.get_or_404(db, Branch, data.branch_id)
    # Every id in the body is checked against the branch, as `/tills/open` does:
    # the caller must work here, and the till, terminal and table must be this
    # branch's. Otherwise anyone with register access could ring a check up at a
    # shop they do not work at, into another branch's drawer or floor plan.
    await assert_branch_access(db, user, branch.id)
    till = await _resolve_till(db, data.till_id, user=user)
    if till is not None and till.branch_id != branch.id:
        raise ForbiddenError("This till is at another branch")
    await till_service.require_register_at_branch(db, data.device_id, branch)
    if data.table_id is not None:
        table_branch = await db.scalar(
            select(Section.branch_id)
            .join(PosTable, PosTable.section_id == Section.id)
            .where(PosTable.id == data.table_id)
        )
        if table_branch != branch.id:
            raise ForbiddenError("This table is not at this branch")
    order = await pos_order_service.open_order(
        db,
        branch=branch,
        user=user,
        order_type=data.order_type,
        till=till,
        device_id=data.device_id,
        table_id=data.table_id,
        guests=data.guests,
        customer_id=data.customer_id,
        customer_name=data.customer_name,
        customer_phone=data.customer_phone,
        notes=data.notes,
        source=data.source,
        due_at=data.due_at,
    )
    return _serialise(order)


@router.get("/{order_id}", response_model=PosOrderResponse)
async def get_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("orders.read")),
    request: Request = None,  # type: ignore[assignment]
    response: Response = None,  # type: ignore[assignment]
):
    # The driver-slip poll's conditional read, as on the list. The order's
    # branch names the generation; one indexed column read, against the ten
    # queries a full load costs. An id that matches nothing falls through to
    # the ordinary 404.
    etag_key = None
    if request is not None and pos_orders_etag.wants_etag(request.headers):
        row = (
            await db.execute(select(Order.branch_id).where(Order.id == order_id))
        ).first()
        if row is not None:
            etag_key = await pos_orders_etag.detail_key(order_id, row.branch_id)
            held = etag_key and pos_orders_etag.matching_etag(
                request.headers.get("If-None-Match"), etag_key
            )
            if held:
                return _not_modified(held)
    order = await _load(db, order_id)
    payload = _serialise(order)
    if etag_key and response is not None:
        _tag(response, etag_key, pos_orders_etag.valid_until([order]))
    return payload


@router.post("/{order_id}/items", response_model=PosOrderResponse)
async def add_item(
    order_id: uuid.UUID,
    data: AddItemRequest,
    db: AsyncSession = Depends(get_db),
    # This route is why the gate is a declared dependency and not a first
    # statement somebody remembers to write: it only ever checked the
    # open-price case, so any authenticated active user could add priced lines
    # to any check they could name the id of.
    user: User = Depends(require("pos.register.access")),
):
    order = await _load(db, order_id)
    if data.unit_price is not None:
        # Imperative because it is conditional: whether a *second* permission
        # applies depends on the body, which no static dependency can read.
        ensure(user, "pos.products.open_price")
    await pos_order_service.add_item(
        db,
        order=order,
        user=user,
        product_id=data.product_id,
        quantity=data.quantity,
        unit_price_override=data.unit_price,
        selected_options=[o.model_dump(mode="json") for o in data.selected_options],
        kitchen_notes=data.kitchen_notes,
        weight=data.weight,
    )
    return _serialise(await _load(db, order_id))


@router.post("/{order_id}/items/{item_id}/void", response_model=PosOrderResponse)
async def void_item(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    data: VoidItemRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.orders.void")),
):
    order = await _load(db, order_id)
    order = await pos_order_service.void_item(
        db, order=order, item_id=item_id, user=user, reason_id=data.reason_id
    )
    return _serialise(order)


@router.post("/{order_id}/items/{item_id}/return", response_model=PosOrderResponse)
async def return_item(
    order_id: uuid.UUID,
    item_id: uuid.UUID,
    data: ReturnItemRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.orders.return")),
):
    order = await _load(db, order_id)
    order = await pos_order_service.return_item(
        db,
        order=order,
        item_id=item_id,
        quantity=data.quantity,
        user=user,
        reason_id=data.reason_id,
    )
    return _serialise(order)


@router.post("/{order_id}/discounts", response_model=PosOrderResponse)
async def apply_discount(
    order_id: uuid.UUID,
    data: ApplyDiscountRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.discounts.open")),
):
    order = await _load(db, order_id)
    order = await pos_order_service.apply_discount(
        db,
        order=order,
        user=user,
        name=data.name,
        is_percentage=data.is_percentage,
        value=data.value,
        source=data.source,
        order_item_id=data.order_item_id,
        reference_id=data.reference_id,
    )
    return _serialise(order)


@router.delete("/{order_id}/discounts/{discount_id}", response_model=PosOrderResponse)
async def remove_discount(
    order_id: uuid.UUID,
    discount_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.discounts.open")),
):
    order = await _load(db, order_id)
    order = await pos_order_service.remove_discount(
        db, order=order, discount_id=discount_id
    )
    return _serialise(order)


@router.put("/{order_id}/coupon", response_model=PosOrderResponse)
async def apply_coupon(
    order_id: uuid.UUID,
    data: ApplyCouponRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.promotions.apply")),
):
    """Select a coupon-mode promotion on the check (replacing any other) and
    re-price. 422 unless it runs as a coupon at the order's branch (an
    `employee` coupon also needs a valid `employee_code`); 409 unless the order
    is an open counter check."""
    order = await _load(db, order_id)
    order = await pos_order_service.set_coupon(
        db,
        order=order,
        promotion_id=data.promotion_id,
        employee_code=data.employee_code,
    )
    return _serialise(order)


@router.delete("/{order_id}/coupon", response_model=PosOrderResponse)
async def remove_coupon(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.promotions.apply")),
):
    """Deselect the check's coupon and re-price. Idempotent."""
    order = await _load(db, order_id)
    order = await pos_order_service.clear_coupon(db, order=order)
    return _serialise(order)


@router.post("/{order_id}/charges", response_model=PosOrderResponse)
async def apply_charge(
    order_id: uuid.UUID,
    data: ApplyChargeRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
):
    # Imperative because it is conditional: a predefined charge takes no
    # permission at all, and only the body says which kind this is.
    if data.charge_id is None:
        ensure(user, "pos.charges.open")
    order = await _load(db, order_id)
    order = await pos_order_service.apply_charge(
        db,
        order=order,
        charge_id=data.charge_id,
        name=data.name,
        charge_type=data.type,
        value=data.value,
    )
    return _serialise(order)


@router.post("/{order_id}/send-to-kitchen", response_model=list[KitchenTicketResponse])
async def send_to_kitchen(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.kitchen.manage")),
):
    """Fire every outstanding line on the check to the kitchen."""
    order = await _load(db, order_id)
    tickets = await pos_order_service.send_to_kitchen(db, order=order)
    return [await _serialise_ticket(db, t) for t in tickets]


@router.post("/{order_id}/payments", response_model=PosOrderResponse)
async def record_payment(
    order_id: uuid.UUID,
    data: PaymentRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.payment.perform")),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
):
    """
    Record one tender against an order.

    Send an `Idempotency-Key` and a retry of a payment that already landed
    returns the original rather than taking the money twice — which matters
    here because the register's pay sequence is three calls over a 15-second
    timeout and the cashier cannot tell a lost response from a lost payment.
    """
    if data.is_refund:
        # Imperative because it is conditional: refunds take a second
        # permission on top of `pos.payment.perform`, and only the body says
        # whether money is going out rather than in.
        ensure(user, "pos.payment.refund")
    order = await _load(db, order_id)
    till = await _resolve_till(db, data.till_id, order, user=user)
    await pos_order_service.record_payment(
        db,
        order=order,
        user=user,
        payment_method_id=data.payment_method_id,
        amount=data.amount,
        tendered=data.tendered,
        tips=data.tips,
        till=till,
        is_refund=data.is_refund,
        reference=data.reference,
        idempotency_key=idempotency_key,
    )
    return _serialise(await _load(db, order_id))


@router.post("/{order_id}/close", response_model=PosOrderResponse)
async def close_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.payment.perform")),
):
    order = await _load(db, order_id)
    return _serialise(await pos_order_service.close_order(db, order=order, user=user))


@router.post("/{order_id}/void", response_model=PosOrderResponse)
async def void_order(
    order_id: uuid.UUID,
    data: VoidOrderRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.orders.void")),
):
    order = await _load(db, order_id)
    return _serialise(
        await pos_order_service.void_order(
            db, order=order, user=user, reason_id=data.reason_id
        )
    )


@router.post("/{order_id}/split", response_model=SplitOrderResponse)
async def split_order(
    order_id: uuid.UUID,
    data: SplitOrderRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.orders.split_join")),
):
    """Move lines onto a second check so a table can pay separately."""
    order = await _load(db, order_id)
    original, split = await pos_order_service.split_order(
        db, order=order, user=user, item_ids=data.item_ids
    )
    return SplitOrderResponse(original=_serialise(original), split=_serialise(split))


@router.post("/{order_id}/join", response_model=PosOrderResponse)
async def join_orders(
    order_id: uuid.UUID,
    data: JoinOrderRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.orders.split_join")),
):
    """Absorb another open check into this one."""
    target = await _load(db, order_id)
    source = await _load(db, data.source_order_id)
    return _serialise(
        await pos_order_service.join_orders(db, target=target, source=source, user=user)
    )


@router.post("/{order_id}/table", response_model=PosOrderResponse)
async def change_table(
    order_id: uuid.UUID,
    data: ChangeTableRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.orders.edit_others")),
):
    """Move an open check to a different table."""
    order = await _load(db, order_id)
    return _serialise(
        await pos_order_service.change_table(db, order=order, table_id=data.table_id)
    )


@router.post("/{order_id}/driver", response_model=PosOrderResponse)
async def assign_driver(
    order_id: uuid.UUID,
    data: AssignDriverRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.driver.act_as")),
):
    """
    Put a delivery order on a driver, or take it back off one.

    Only delivery orders can be dispatched; assigning a driver to a takeaway
    would put it on a dispatch board it should never appear on.
    """
    order = await _load(db, order_id)
    if order.order_type != "delivery":
        raise BadRequestError("Only a delivery order can be given to a driver")
    if data.driver_id is not None:
        driver = await db.get(User, data.driver_id)
        if driver is None or not driver.is_driver:
            raise BadRequestError("That user is not a driver")
    order.driver_id = data.driver_id
    await db.flush()
    return _serialise(await _load(db, order_id))


@router.post("/{order_id}/schedule", response_model=PosOrderResponse)
async def schedule_order(
    order_id: uuid.UUID,
    data: ScheduleOrderRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.register.access")),
):
    """Set when an ahead order is wanted — a cake for 4pm tomorrow."""
    order = await _load(db, order_id)
    order.due_at = data.due_at
    await db.flush()
    return _serialise(await _load(db, order_id))


@router.get("/dispatch/board", response_model=list[PosOrderResponse])
async def dispatch_board(
    branch_id: uuid.UUID | None = None,
    unassigned_only: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("orders.read")),
):
    """
    Open delivery orders, oldest first — the driver dispatch queue.

    Declared before nothing else claims `/dispatch`, and ordered by when the
    order was opened because the longest-waiting customer goes out first.
    """
    stmt = select(Order).where(
        Order.is_pos.is_(True),
        Order.order_type == "delivery",
        Order.pos_status.in_(sorted(pos_order_service.OPEN_STATUSES)),
        pos_order_service.paid_for_clause(),
    )
    scope = await branch_filter(db, user, Order.branch_id, branch_id)
    if scope is not None:
        stmt = stmt.where(scope)
    if unassigned_only:
        stmt = stmt.where(Order.driver_id.is_(None))
    stmt = stmt.options(
        selectinload(Order.items),
        selectinload(Order.payments),
        selectinload(Order.order_charges),
        selectinload(Order.order_discounts),
        selectinload(Order.order_taxes),
        selectinload(Order.delivery),
    ).order_by(Order.opened_at.asc().nullslast())
    orders = list((await db.execute(stmt)).scalars().unique().all())
    return [_serialise(o) for o in orders]


@router.post("/{order_id}/park", response_model=PosOrderResponse)
async def park_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.register.access")),
):
    """Set a check aside so the till is free for the next customer."""
    order = await _load(db, order_id)
    return _serialise(await pos_order_service.park_order(db, order=order))


@router.post("/{order_id}/resume", response_model=PosOrderResponse)
async def resume_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.register.access")),
):
    """Bring a parked check back to the register."""
    order = await _load(db, order_id)
    return _serialise(await pos_order_service.resume_order(db, order=order))


# ─── Kitchen display ──────────────────────────────────────────────────────────

kitchen_router = APIRouter()


async def _serialise_ticket(
    db: AsyncSession, ticket: KitchenTicket
) -> KitchenTicketResponse:
    payload = KitchenTicketResponse.model_validate(ticket)
    order = await db.get(Order, ticket.order_id)
    if order is not None:
        payload.order_number = order.order_number
        payload.check_number = order.check_number
        payload.display_number = order.display_number
        payload.order_type = order.order_type
        if order.table_id:
            table = await db.get(PosTable, order.table_id)
            payload.table_name = table.name if table else None
    return payload


@kitchen_router.get("/open-checks", response_model=list[PosOrderResponse])
async def open_checks(
    branch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("orders.read")),
):
    """Every check still open at a branch — the POS floor/tab view."""
    await assert_branch_access(db, user, branch_id)
    stmt = (
        select(Order)
        .where(
            Order.is_pos.is_(True),
            Order.branch_id == branch_id,
            Order.pos_status == PosOrderStatusEnum.ACTIVE.value,
            pos_order_service.paid_for_clause(),
        )
        .options(
            selectinload(Order.items),
            selectinload(Order.payments),
            selectinload(Order.order_charges),
            selectinload(Order.order_discounts),
            selectinload(Order.order_taxes),
            # Eager: `_serialise` reads the courier and zone off this, and a
            # lazy load inside an async request raises MissingGreenlet rather
            # than quietly issuing a second query.
            selectinload(Order.delivery),
        )
        .order_by(Order.opened_at)
    )
    orders = list((await db.execute(stmt)).scalars().unique().all())
    return [_serialise(o) for o in orders]


__all__ = ["kitchen_router", "router"]


@router.post("/{order_id}/accept", response_model=PosOrderResponse)
async def accept_order(
    order_id: uuid.UUID,
    auto: bool = Query(
        False,
        description=(
            "The terminal accepted this by itself rather than a person pressing "
            "Accept. Refused for an order placed outside the branch's trading "
            "hours, which needs a human however the terminal is configured."
        ),
    ),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    """
    Take a waiting online order onto the register, and call the driver.

    This is the moment a cashier has *seen* the order: it moves `pending →
    active`, which is what silences the alert on every device at the branch and
    what makes it an open check like any other.

    **The courier is no longer booked here.** It was, briefly, and before that
    it happened on packing; both were attempts to answer "when is the shop
    committed to this order" with a register event. `arrived_at_pos` answers it
    directly, and the booking now rides on that: an order is not on this list at
    all until it has arrived, so by the time a cashier can press Accept the van
    is already called and the reference on the ticket already exists.

    What acceptance still is, and all it is: the moment somebody has *seen* the
    order. That silences the alarm on every device at the branch and turns the
    order into an open check. It is not a status, deliberately — it is a fact
    about a person, on a different axis from where the cake is.

    Idempotent, because two cashiers will press it at once on a busy counter and
    the second one should not get an error for being slower.
    """
    order = await pos_order_service.get_order(db, order_id)

    if order.pos_status == PosOrderStatusEnum.ACTIVE.value:
        # Somebody got here first — another terminal at this branch, or the same
        # cashier pressing twice. Still a success: refusing would be a lie about
        # an order that is on the register. The flag is what stops the caller
        # printing a second receipt for it.
        payload = _serialise(order)
        payload.already_accepted = True
        return payload
    if order.pos_status != PosOrderStatusEnum.PENDING.value:
        raise ConflictError(f"Order is {order.pos_status} and cannot be accepted.")
    # Accepting is what turns a website order into an open check the kitchen
    # works from, so it must not be reachable for one nobody has paid for. The
    # list no longer offers these, but a device holding a stale row — or one
    # replaying a queued action after the payment failed — still can ask.
    if not pos_order_service.is_paid_for(order):
        raise ConflictError("This order has not been paid for yet.")
    # The terminal's setting is a permission, not an instruction. An order
    # placed while the shop was shut is accepted by a person or not at all —
    # accepting now prints a ticket and calls a driver, and doing both for a
    # 03:00 order sends a van to a dark shutter. Asked here with the branch
    # certainly loaded, rather than trusting the hint in the payload.
    closed = await branch_holiday_service.closed_dates_for(db, order.branch_id)
    sched = await branch_hours_service.schedule(db, order.branch_id)
    placed_at = order.created_at or order.opened_at or utcnow()
    window = branch_hours_service.effective_window(
        sched, trading_hours.local(placed_at).date()
    )
    if auto and not pos_order_service.may_auto_accept(order, window, closed):
        raise ConflictError(
            "This order was placed outside the branch's opening hours and has "
            "to be accepted by a person."
        )

    order.pos_status = PosOrderStatusEnum.ACTIVE.value
    order.accepted_at = utcnow()
    # Who took it, where a cashier had not already been recorded — a storefront
    # order has no creator until somebody claims it.
    order.creator_id = order.creator_id or user.id
    await db.flush()

    return _serialise(await pos_order_service.get_order(db, order_id))


@router.post("/{order_id}/handed-over", response_model=PosOrderResponse)
async def mark_handed_over(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    """
    The box is in a driver's hands. Said by whoever handed it over.

    **For the zones nobody reports back on.** A Lalamove or noon Send order
    reaches `out_for_delivery` on its own, when the courier's webhook says the
    rider collected — nothing at the counter has to say it, and this endpoint is
    not how it gets there. A third-party zone has no integration at all: a van
    somebody already uses turns up, a person hands over a bag, and until now the
    only thing that could record that was an admin on a laptop marking the whole
    order delivered — which skipped the state entirely and told the customer it
    had arrived when it had only left.

    Gated on `packed` by the transition table, which is the honest precondition:
    a box that is not finished cannot be handed to anybody.

    Idempotent, like `accept` and `packed`, because two people will press it.
    """
    order = await _load(db, order_id)

    if order.status == OrderStatusEnum.OUT_FOR_DELIVERY:
        return _serialise(order)
    if OrderStatusEnum.OUT_FOR_DELIVERY not in order_service.VALID_TRANSITIONS.get(
        order.status, set()
    ):
        raise ConflictError(
            f"An order that is {order.status.value} cannot be handed over."
        )

    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note="handed to the driver at the counter",
    ):
        await order_service.update_status(
            db, order.order_number, OrderStatusEnum.OUT_FOR_DELIVERY
        )

    # The email that says it is on its way, with whatever tracking exists. Same
    # reasoning as `mark_packed`: inline and awaited, because a background task
    # can be dropped on a restart and this is the message the customer is
    # waiting for.
    reloaded = await _load(db, order_id)
    await email_service.notify_order(db, reloaded)
    return _serialise(reloaded)


@router.post("/{order_id}/return-received", response_model=PosOrderResponse)
async def mark_return_received(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    """
    The marketplace's rider brought a cancelled order back, and it is in the shop.

    Only for an order the marketplace cancelled after collecting it (it has a
    `return_info`). Stamps who took it in and, when its recipe consumption had been
    posted, restocks the returned goods in full — the same inventory return a
    counter void makes. The order stays `cancelled`: the sale is still unwound;
    this records where the box went.

    Idempotent, because two people will press it.
    """
    from app.services.aggregators import marketplace_returns

    order = await _load(db, order_id)
    await marketplace_returns.mark_received(db, order, user=user)
    return _serialise(await _load(db, order_id))


@router.post("/{order_id}/collected", response_model=PosOrderResponse)
async def mark_collected(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    # `pos.payment.perform`, not `pos.register.access`: this now runs a full
    # `close_order` — it settles the register check, the same authority the
    # dedicated `/close` endpoint requires. Gating it on register access alone
    # let a register-only user finalize a paid pickup sale without the settle
    # permission. Whoever may close a check may record its collection.
    user: User = Depends(require("pos.payment.perform")),
):
    """
    The customer has taken the order at the counter. Said by whoever handed it over.

    **The pickup counterpart of `handed-over`.** A store-pickup order has no
    driver and no courier telemetry — nothing reports back that the customer
    collected it. Until now the only way to record it was an admin on a laptop
    marking the whole order delivered; the shop that actually handed the box
    over had no button. This is that button.

    It does **two** things: it closes the register check (so the admin "Counter"
    column reads CLOSED, not ACTIVE) *and* it records the collection as
    `delivered`. The two used to be separate — collecting only advanced the
    delivery status, leaving the check open at `pos_status=active` with a null
    `closed_at` for ever — which is the bug this heals: closing runs first and
    independently of the delivered check, so a pickup order already `delivered`
    but never closed on the till self-heals the next time this is pressed.

    `delivered` is the stored status; the storefront and the receipt render it as
    "Collected" because the order is `pickup`. A delivery order is rejected — its
    hand-over is `handed-over` (→ `out_for_delivery`), driven by the courier.

    Deliberately thin, like `mark_packed`/`mark_handed_over`: `pos_order_service`
    owns closing the check (fees, stock, table release), `order_service` owns the
    delivery transition rules and side effects, `email_service` owns which email
    the status earns. Idempotent, because two people will press it.
    """
    order = await _load(db, order_id)

    method = getattr(order.delivery_method, "value", order.delivery_method)
    if method != DeliveryMethodEnum.PICKUP.value:
        raise BadRequestError("Only a store-pickup order is collected at the counter")

    # Settle the register check first, and independently of the delivered
    # fast-path below. `close_order` is the only code that closes an online
    # check — it stamps `closer_id`/`closed_at`, closes the items, releases the
    # table, stamps the fees and depletes stock; it settles an online prepaid
    # order's zero balance without touching its delivery lifecycle (that stays
    # the courier/admin's, and `close_order` only auto-collects a `cashier`
    # sale). Guarded on the check still being open on the register, so it is a
    # no-op the second time — which is also what self-heals a pickup order that
    # reached `delivered` on a laptop but whose till check was never closed.
    if order.pos_status in order_lifecycle.OPEN_ON_THE_REGISTER:
        await pos_order_service.close_order(db, order=order, user=user)
        order = await _load(db, order_id)

    # Idempotent fast path: already collected. Placed *after* the counter-close
    # above so the stuck case (delivered but still open on the register) is
    # settled before this short-circuits, and so a second press sends no
    # duplicate "Collected" email.
    if order.status == OrderStatusEnum.DELIVERED:
        return _serialise(order)
    if OrderStatusEnum.DELIVERED not in order_service.VALID_TRANSITIONS.get(
        order.status, set()
    ):
        raise ConflictError(
            f"An order that is {order.status.value} cannot be collected."
        )

    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note="collected at the counter",
    ):
        await order_service.update_status(
            db, order.order_number, OrderStatusEnum.DELIVERED
        )

    # The "Collected" email, inline and awaited for the same reason as
    # `mark_handed_over`: a background task can be dropped on a restart and this
    # is the message the customer is waiting on.
    reloaded = await _load(db, order_id)
    await email_service.notify_order(db, reloaded)
    return _serialise(reloaded)


@router.post("/{order_id}/packed", response_model=PosOrderResponse)
async def mark_packed(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.register.access")),
):
    """
    The box is finished. Said by whoever finished it.

    This is the event the whole delivery chain hangs off: `packed` is what
    assigns the order to a batch, books a courier and sends the customer the
    email that says their cake is on its way. Until now the only way to say it
    was `PUT /orders/{order_number}/status`, which is gated on `get_admin_user`
    — and a cashier signed in with a branch PIN is not an admin. So a website
    order accepted on the register sat at `confirmed` until somebody opened the
    admin console on a laptop, and if nobody did, no courier was ever booked.

    Deliberately thin. `order_service.update_status` owns the transition rules,
    the batch assignment and the stock and register side effects, and
    `email_service.notify_status_change` owns which email a status earns. A
    second implementation of any of that here is how the register and the
    console would come to disagree about what "packed" does.

    Idempotent for the same reason `accept` is: two people will press it.
    """
    order = await _load(db, order_id)

    if order.status == OrderStatusEnum.PACKED:
        return _serialise(order)
    if OrderStatusEnum.PACKED not in order_service.VALID_TRANSITIONS.get(
        order.status, set()
    ):
        raise ConflictError(
            f"An order that is {order.status.value} cannot be marked packed."
        )

    # By order number, because that is what `update_status` takes — it reloads
    # the row with the load options the mailer needs, which is the difference
    # between an email that sends and a `MissingGreenlet` nobody sees.
    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
    ):
        await order_service.update_status(
            db, order.order_number, OrderStatusEnum.PACKED
        )

    # Inline rather than in a background task, and awaited: this is the email
    # the customer is waiting for, and a background task can be dropped on a
    # restart. It never raises.
    reloaded = await _load(db, order_id)
    await email_service.notify_order(db, reloaded)
    return _serialise(reloaded)


@router.post("/{order_id}/cancel", response_model=PosOrderResponse)
async def cancel_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.orders.void")),
):
    """
    Cancel an aggregator or website order from the counter — the red button
    beside Packed.

    **Aggregator and website, deliberately; not a cashier check.** Cancelling
    here runs the full `cancelled` machinery, and what that does depends on the
    order:
    - *aggregator*: releases the stock, voids the check on the register and —
      the point of doing it from the counter rather than a laptop — declines the
      Foodics order so the marketplace stops the rider.
    - *website* (`source == online`), pickup **and** delivery: refunds the
      customer's card and cancels any booked MM courier. This is intentional —
      the product decision is that the counter may cancel a website order — and
      the register device shows a red confirmation dialog as the safeguard,
      because it is real money moving. Courier-cancel is a natural no-op for a
      pickup order, which never booked one.

    A *cashier* counter check is **not** cancelled here — it is voided through
    the void flow (`pos.orders.void` → `void_order`), which is what keeps the
    till reconciled; so it stays rejected.

    Reachable from `arrived_at_pos` (the map allows it) and from `packed` (it
    does not — `order_service.update_status` widens it via
    `AGGREGATOR_CANCELLABLE_FROM` for an aggregator order and
    `ONLINE_CANCELLABLE_FROM` for a website one; the Foodics decline then applies
    only while an aggregator order is still pending). `update_status` raises if
    the order cannot be cancelled, which is what a person pressing a button
    should get.

    Idempotent on an already-cancelled order, like `accept` and `packed`.
    """
    order = await _load(db, order_id)

    if order.source not in (
        OrderSourceEnum.AGGREGATOR.value,
        OrderSourceEnum.ONLINE.value,
    ):
        raise ConflictError("This order cannot be cancelled from the register.")
    if order.status == OrderStatusEnum.CANCELLED:
        return _serialise(order)

    with acting_as(
        StatusSourceEnum.POS.value,
        actor_id=user.id,
        actor_label=user.email,
        note="cancelled at the counter",
    ):
        await order_service.update_status(
            db, order.order_number, OrderStatusEnum.CANCELLED
        )

    # The cancellation email, which is also the refund notice — the refund was
    # just made inside `update_status`, so the reload carries its amount. This
    # was missing, and a website order cancelled at the counter refunded the
    # card and told the customer nothing (MM-20261003-002). Inline and awaited
    # like `mark_packed`; it never raises, and `notify_order` stays silent for
    # an aggregator order, whose customer belongs to the marketplace.
    reloaded = await _load(db, order_id)
    await email_service.notify_order(db, reloaded)
    return _serialise(reloaded)
