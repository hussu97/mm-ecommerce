from __future__ import annotations

import datetime
import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.exceptions import BadRequestError, NotFoundError
from app.models.delivery_settings import DeliverySettings
from app.models.order import DeliveryMethodEnum, OrderStatusEnum
from app.schemas.address import AddressCreate
from app.schemas.order import OrderCreate
from app.schemas.promo_code import PromoCodeValidateResponse
from app.services.couriers import lalamove_service
from app.services.delivery import delivery_promise
from app.services.delivery.delivery_zone_service import Zone
from app.services.delivery.fulfilment_service import Fulfilment
from app.services.orders import order_service
from app.services.orders.loyalty_service import LoyaltyQuote
from app.services.orders.order_service import (
    VALID_TRANSITIONS,
    FulfilmentChoice,
    create_order,
    update_status,
)

DELIVERY_SETTINGS = DeliverySettings(
    pickup_fee=Decimal("0.00"),
)

#: The registered default entity — used to stub the tax-identity resolver in the
#: arithmetic tests below (`is_vat_registered` reads `.vat_registered`, the write
#: path stamps `.id`). Its real resolution is covered in `test_tax_identity_service`.
_DEFAULT_ENTITY = SimpleNamespace(id=uuid.uuid4(), vat_registered=True)


def _zone(fee: str, pricing_mode: str = "static", *, free: bool = True) -> Zone:
    return Zone(
        id=uuid.uuid4(),
        name="Test Zone",
        delivery_fee=Decimal(fee),
        fulfilment_provider="lalamove",
        min_lat=24.0,
        max_lat=26.0,
        min_lng=54.0,
        max_lng=57.0,
        rings=(),
        pricing_mode=pricing_mode,
        free_delivery_eligible=free,
        # Explicit: the national fallback these leaned on is gone, and a zone
        # naming no threshold now makes no offer at all.
        free_delivery_threshold=Decimal("150.00"),
    )


@pytest.fixture(autouse=True)
def delivery_pricing():
    """
    Price delivery without a database or a courier.

    The settings row, the zone lookup and the courier are patched — the pricing
    itself is not. Free delivery, the rounding and the refusal to price an
    unquotable pin all still run for real, which is the half of `create_order`
    these tests are actually about.

    Yields `(find_zone, estimate_for_point)` so a test can put a zone under the
    pin, or take the courier's answer away.
    """
    # A dynamically-priced zone by default, so the fee still comes from the
    # courier's number and these tests keep testing what they were written to
    # test. It used to be `None` — "outside every drawn zone" — which was
    # priced dynamically back when an unmatched pin fell through to the courier.
    # An unmatched pin is now simply unserviceable, so a zone has to be present
    # for there to be an order at all.
    find_zone = AsyncMock(
        return_value=Zone(
            id=uuid.uuid4(),
            name="Dubai Mid",
            delivery_fee=Decimal("0.00"),
            fulfilment_provider="lalamove",
            min_lat=24.0,
            max_lat=26.0,
            min_lng=54.0,
            max_lng=57.0,
            rings=(),
            pricing_mode="dynamic",
            free_delivery_eligible=True,
            free_delivery_threshold=Decimal("150.00"),
        )
    )
    # A quotable pin by default: in a dynamic zone the fee *is* the courier's
    # number, so a courier that answers nothing is an unserviceable address
    # rather than a neutral starting point.
    estimate_for_point = AsyncMock(
        return_value=(
            lalamove_service.Estimate(
                cost=Decimal("40.00"),
                currency="AED",
                distance_m=18000,
                quotation_id="q_default",
            ),
            None,
        )
    )
    with (
        patch(
            "app.services.delivery.delivery_service.get_settings",
            new=AsyncMock(return_value=DELIVERY_SETTINGS),
        ),
        patch(
            "app.services.delivery.delivery_service.delivery_zone_service.find_zone",
            new=find_zone,
        ),
        patch(
            "app.services.delivery.delivery_service.lalamove_service.estimate_for_point",
            new=estimate_for_point,
        ),
        patch(
            "app.services.delivery.delivery_service.lalamove_service.is_enabled",
            return_value=True,
        ),
        # The arrival promise reads a courier row, a group, a schedule and the
        # branch's hours. None of that is what this module is about, and it has
        # its own tests.
        patch(
            "app.services.orders.order_service.delivery_promise.promise_for_zone",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield find_zone, estimate_for_point


@pytest.fixture(autouse=True)
def mock_fulfilment():
    """
    Silence everything that talks to the zone map or a courier.

    These tests drive `create_order` and `update_status` against a mock session
    whose `execute` is a fixed script of results, so any extra query — resolving
    the zone, opening the delivery row, looking up a booking to cancel — runs
    the script off its end. What they are checking is arithmetic and status
    rules; dispatch has its own tests.
    """
    branch = SimpleNamespace(
        id=uuid.uuid4(),
        reference="K001",
        name="Melting Moments Cakes",
        is_active=True,
        deleted_at=None,
    )
    with (
        # Every order now names the kitchen making it, and the column is NOT
        # NULL, so this has to answer even for tests that are only about
        # arithmetic. Resolving it for real would mean three more queries on a
        # session whose results are a fixed script.
        # `create_order` now picks the kitchen through `select_fulfilment`, which
        # walks the zone's branch priority and checks stock at each — three more
        # queries on a session whose results are a fixed script. These tests are
        # about arithmetic, so it is stubbed to the one branch, on its own
        # courier, exactly as `resolve_branch` was before it. `resolve_branch`
        # stays patched too: it is still the pickup/legacy fallback inside
        # `select_fulfilment` and other call sites reach it directly.
        patch(
            "app.services.orders.order_service.select_fulfilment",
            new_callable=AsyncMock,
            return_value=FulfilmentChoice(
                branch=branch,
                provider="third_party",
                alternate_providers=(),
            ),
        ),
        patch(
            "app.services.orders.order_service.resolve_branch",
            new_callable=AsyncMock,
            return_value=branch,
        ),
        # Resolving the (branch, channel) tax identity is a real query on the
        # scripted session — and these tests are about arithmetic under the
        # ordinary VAT-registered identity, so stub it to the inherited default
        # (registered, nothing stamped). Its own behaviour is covered in
        # `test_tax_identity_service`.
        patch(
            "app.services.orders.order_service.tax_identity_service.resolve",
            new_callable=AsyncMock,
            return_value=_DEFAULT_ENTITY,
        ),
        # The loyalty programme reads its settings and counts orders by phone,
        # which the scripted session has no answer for. It is covered against a
        # real database in `test_loyalty_program`.
        patch(
            "app.services.orders.order_service.loyalty_service.quote",
            new_callable=AsyncMock,
            return_value=LoyaltyQuote(),
        ),
        patch(
            "app.services.orders.order_service.loyalty_service.for_order",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "app.services.orders.order_service.pos_order_service.attach_online_order",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.orders.order_service.lalamove_service.record_order_delivery",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.orders.order_service.lalamove_service.get_delivery",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "app.services.orders.order_service.lalamove_service.cancel_delivery",
            new_callable=AsyncMock,
        ),
        # Patched where they are called: the dispatch calls live in
        # `order_lifecycle._consequences`, which reaches `courier_service`
        # lazily, so there is no `order_service` attribute to route through.
        patch(
            "app.services.couriers.courier_service.dispatch",
            new_callable=AsyncMock,
        ),
        # The one fact the arrival needs from the world, stubbed rather than the
        # arrival itself: a shop that is open. `arrival_service.schedule` then
        # runs for real and lands the order, which is what
        # `test_a_cash_order_is_published_at_checkout` is checking. Reading it
        # for real would mean a branch row and a holiday query on a session
        # whose results are a fixed script.
        patch(
            "app.services.delivery.arrival_service._next_working_moment",
            new_callable=AsyncMock,
            return_value=datetime.datetime.now(datetime.timezone.utc),
        ),
        patch(
            "app.services.couriers.courier_service.cancel",
            new_callable=AsyncMock,
        ),
        # Every customer-facing response now carries "when does this arrive",
        # which means a query for the delivery record and, for a collection
        # order, one for the branch. Both would run off the end of the scripted
        # session. `fulfilment_service` has its own tests.
        patch(
            "app.services.orders.order_service.fulfilment_service.for_order",
            new_callable=AsyncMock,
            return_value=Fulfilment(
                method="delivery",
                stage="preparing",
                estimated_at=None,
                precision=None,
                tracking_url=None,
                tracking_by_sms=False,
                courier_managed=False,
                packed_at=None,
                picked_up_at=None,
                delivered_at=None,
                branch=None,
            ),
        ),
    ):
        yield


# ── Test helpers ─────────────────────────────────────────────────────────────


def _product(
    base_price: str = "100.00",
    is_active: bool = True,
    is_stock_product: bool = False,
    stock_quantity: int = 0,
) -> MagicMock:
    p = MagicMock()
    p.id = uuid.uuid4()
    p.base_price = Decimal(base_price)
    p.is_active = is_active
    p.is_stock_product = is_stock_product
    p.stock_quantity = stock_quantity
    p.name = "Test Cake"
    p.sku = "CAKE-001"
    p.translations = {}
    p.sales_channels = ["web"]
    p.category_id = None
    p.category = None
    return p


def _cart_item(
    product: MagicMock, quantity: int = 1, selected_options: list | None = None
) -> MagicMock:
    ci = MagicMock()
    ci.product = product
    ci.quantity = quantity
    ci.selected_options = selected_options or []
    return ci


def _cart(items: list | None = None, session_id: str = "sess_test") -> MagicMock:
    c = MagicMock()
    c.id = uuid.uuid4()
    c.session_id = session_id
    c.items = items if items is not None else []
    # A recent delivery quote at the default delivery pin, costed at the default
    # estimate (AED 40). In a dynamic zone order creation honours the fee the
    # basket was quoted rather than a fresh re-quote (F-COU-16), so the tests
    # that drive a dynamic zone need a quote to honour; a matching one keeps the
    # fresh-price assertions true (honoured == re-quoted). A test that wants a
    # different shown fee overrides `delivery_quote_cost`.
    c.delivery_quote_cost = Decimal("40.00")
    c.delivery_quote_at = datetime.datetime.now(datetime.timezone.utc)
    c.delivery_quote_latitude = Decimal("25.204800")
    c.delivery_quote_longitude = Decimal("55.270800")
    return c


def _order_mock(
    order_number: str = "MM-20260101-001",
    delivery_method: DeliveryMethodEnum = DeliveryMethodEnum.PICKUP,
    status: OrderStatusEnum = OrderStatusEnum.CREATED,
    subtotal: Decimal = Decimal("100.00"),
    discount: Decimal = Decimal("0.00"),
    delivery_fee: Decimal = Decimal("0.00"),
    total: Decimal = Decimal("100.00"),
    vat_amount: Decimal = Decimal("4.76"),
    total_excl_vat: Decimal = Decimal("95.24"),
) -> MagicMock:
    now = datetime.datetime.now(datetime.timezone.utc)
    o = MagicMock()
    o.id = uuid.uuid4()
    o.order_number = order_number
    o.user_id = None
    # The fulfilling kitchen — a real value (None), or a bare MagicMock fails the
    # `UUID | None` `branch_id` that OrderResponse now carries for the owner email.
    o.branch_id = None
    o.email = "test@example.com"
    o.delivery_method = delivery_method
    o.delivery_fee = delivery_fee
    o.subtotal = subtotal
    o.discount_amount = discount
    o.total = total
    o.status = status
    o.promo_code_used = None
    o.shipping_address_snapshot = None
    o.payment_method = "stripe"
    o.payment_provider = None
    o.payment_id = None
    # No failed attempt to read a reason off — a bare MagicMock here validates
    # as neither `str | None`, the same trap the response-only block below fixes.
    o.payment_transactions = []
    o.payment_failure_reason = None
    o.payment_failure_message = None
    o.vat_rate = Decimal("0.0500")
    o.vat_amount = vat_amount
    o.total_excl_vat = total_excl_vat
    # The frozen legal entity — None here, or a bare MagicMock would fail the
    # nested `OrderLegalEntity | None` on OrderResponse.
    o.legal_entity = None
    o.notes = None
    o.admin_notes = None
    # `cancellation_reason` is a derived OrderResponse field `to_response` fills
    # from `admin_notes` on a settled order; give the mock a real value so
    # `model_validate` does not read a MagicMock for it (F-ORD-10).
    o.cancellation_reason = None
    o.created_at = now
    o.updated_at = now
    o.items = []
    # Response-only fields, set explicitly rather than left to the mock.
    # Pydantic coerces a bare MagicMock to `True` for a bool, so leaving
    # `email_has_account` unset quietly asserted the opposite of the default;
    # `fulfilment` is a typed model and fails outright, which is the honest
    # version of the same problem.
    o.email_has_account = False
    o.fulfilment = None
    o.loyalty = None
    o.loyalty_discount_amount = Decimal("0")
    o.source = "online"
    o.customer_name = None
    o.customer_phone = None
    o.customer_phone_country = None
    o.customer_phone_type = None
    o.customer_phone_access_code = None
    # The gift recipient — None here, or a bare MagicMock would fail the nested
    # `ReceiverResponse | None` on OrderResponse (the same trap as `legal_entity`).
    o.receiver = None
    o.aggregator_channel = None
    o.aggregator_delivery_fee = None
    o.aggregator_display_code = None
    o.aggregator_driver_name = None
    o.aggregator_driver_phone = None
    o.aggregator_driver_status = None
    o.aggregator_cancel_reason = None
    o.external_reference = None
    o.courier = None
    o.locale = "en"
    return o


def _result(
    scalar_one_or_none=None,
    scalar_one=None,
    scalars_all: list | None = None,
    scalars_unique_one_or_none=None,
) -> MagicMock:
    r = MagicMock()
    r.scalar_one_or_none.return_value = scalar_one_or_none
    r.scalar_one.return_value = scalar_one
    scalars = MagicMock()
    scalars.all.return_value = scalars_all or []
    # A stubbed row answers whichever accessor the code reaches for. Wiring
    # `scalar_one_or_none` alone pinned these tests to one SQLAlchemy call, so
    # when `find_priceable_cart` stopped using it — that call asserts a
    # uniqueness `carts` does not have, and 500ed six real customers — a great
    # many of them failed for a reason unrelated to what they assert.
    scalars.first.return_value = scalar_one_or_none
    # `.scalars().unique().one_or_none()` — the shape `_resolve_tax` reads a tax
    # group through.
    scalars.unique.return_value.one_or_none.return_value = scalars_unique_one_or_none
    r.scalars.return_value = scalars
    return r


def _db_for_create(
    cart,
    final_order,
    *,
    cart_items: list | None = None,
    last_order_seq: int | None = None,
    extra_results: list | None = None,
) -> AsyncMock:
    """
    Mock DB wired for create_order (no promo — patch promo service separately).
    Execute call order:
      1. cart lookup
      2. tax group lookup (one per distinct group in the basket)
      3. [extra_results — e.g. one stock decrement per stock-tracked product]
      4. _generate_order_number (numeric max of today's sequence)
      5. select CartItems for deletion
      6. final Order reload

    The branch stock check no longer issues its own queries here: `create_order`
    resolves the kitchen and its availability through `select_fulfilment`, which
    the module's autouse `mock_fulfilment` fixture stubs to one branch — so the
    two availability lookups that used to sit between the tax group and the stock
    claim are gone from this sequence. `select_fulfilment`'s own walk is covered
    in `test_select_fulfilment`.

    The tax lookup is new: the storefront prices from each product's own tax
    group now rather than from a module constant. These fixtures return no
    group, which exercises the fallback — a line with no resolvable tax is
    charged the standard rate rather than sold VAT-free — and is why the VAT
    assertions below still read 5%.

    It moved ahead of the stock claim when the two pricing paths were unified:
    the VAT used to be worked out twice on the way to one order — once from a
    flat rate before the claim, once from the tax groups at the insert — and is
    now computed once, with everything else, before anything is claimed for an
    order that might still be refused.
    """
    db = AsyncMock()
    db.add = MagicMock()
    db.delete = AsyncMock()
    db.flush = AsyncMock()
    db.begin_nested = MagicMock()
    db.execute = AsyncMock(
        side_effect=_sequenced(
            [
                _result(scalar_one_or_none=cart),
                _result(scalars_unique_one_or_none=None),
                *(extra_results or []),
                _result(scalar_one_or_none=last_order_seq),
                _result(scalars_all=cart_items or []),
                _result(scalar_one=final_order),
            ]
        )
    )
    return db


def _sequenced(results):
    """
    Answer these queries in order, and keep answering with the last one.

    A bare `side_effect` list asserts the exact number of queries the service
    makes, which is not what any of these tests are about: adding one lookup
    anywhere in `create_order` failed twenty-three of them at once with a
    `StopAsyncIteration` that named nothing and pointed at mock internals.

    The last entry is always the final reload, so holding it rather than
    exhausting the list means a new query in the middle shifts nothing — the
    reload still gets its order. Order still matters for everything before it.
    """
    remaining = list(results)

    async def answer(*_args, **_kwargs):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return answer


def _db_for_update(order, updated_order=None) -> AsyncMock:
    """
    Mock DB wired for update_status.
    Execute call order: 1. Order lookup  2. final Order reload
    """
    db = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.execute = AsyncMock(
        side_effect=_sequenced(
            [
                _result(scalar_one_or_none=order),
                _result(scalar_one=updated_order or order),
            ]
        )
    )
    return db


def _delivery_address() -> AddressCreate:
    return AddressCreate(
        first_name="Test",
        last_name="User",
        phone="+971500000000",
        address_line_1="123 Test St",
        latitude=Decimal("25.2048"),
        longitude=Decimal("55.2708"),
    )


#: A pickup order now carries the collecting customer's name and number on its
#: own field (required by `OrderCreate` for pickup), the way a delivery carries
#: them on the address.
_PICKUP_CONTACT = {
    "first_name": "Test",
    "last_name": "Customer",
    "phone": "+971501234567",
}


def _pickup_data(promo_code: str | None = None) -> OrderCreate:
    return OrderCreate(
        email="test@example.com",
        delivery_method=DeliveryMethodEnum.PICKUP,
        payment_method="stripe",
        session_id="sess_test",
        promo_code=promo_code,
        pickup_contact=_PICKUP_CONTACT,
    )


def _delivery_data(promo_code: str | None = None) -> OrderCreate:
    return OrderCreate(
        email="test@example.com",
        delivery_method=DeliveryMethodEnum.DELIVERY,
        payment_method="stripe",
        session_id="sess_test",
        shipping_address=_delivery_address(),
        promo_code=promo_code,
    )


def _cash_data() -> OrderCreate:
    """Cash on collection — the one method that confirms at checkout."""
    return OrderCreate(
        email="test@example.com",
        delivery_method=DeliveryMethodEnum.PICKUP,
        payment_method="cod",
        session_id="sess_test",
        pickup_contact=_PICKUP_CONTACT,
    )


# ── What reaches a counter, and when ──────────────────────────────────────────


class TestOnlyPaidOrdersReachTheRegister:
    """
    The register hears about a website order when the money lands.

    `create_order` used to attach every order to a branch and push the kitchen
    one line after the insert, before anything had been charged. A card order
    is `created` at that point and stays there until Stripe's
    `payment_intent.succeeded` — so an abandoned card screen put an order on
    the counter's incoming list, sounded the unaccepted-order alarm, and left
    it there indefinitely for a payment that never happened.
    """

    async def test_a_card_order_is_not_published_at_checkout(self):
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock())

        with patch(
            "app.services.orders.order_service.publish_to_register",
            new_callable=AsyncMock,
        ) as publish:
            await create_order(db, _pickup_data(), user_id=None)

        publish.assert_not_awaited()
        assert db.add.call_args_list[0][0][0].status == OrderStatusEnum.CREATED

    async def test_a_cash_order_is_published_at_checkout(self):
        """
        Cash has no payment event to wait for. The customer pays at the counter
        when they collect, so the order is accepted on the spot — and a shop
        that is not told about it is a customer arriving to nothing.

        It reaches the counter already `arrived_at_pos`: a collection order has
        no run to wait for, so confirmation and arrival are the same instant and
        the publish carries the later of the two. The status is the assertion —
        an order on a register that still reads `confirmed` would mean the two
        had come apart.
        """
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock(status=OrderStatusEnum.CONFIRMED))

        with patch(
            "app.services.orders.order_service.publish_to_register",
            new_callable=AsyncMock,
        ) as publish:
            await create_order(db, _cash_data(), user_id=None)

        publish.assert_awaited_once()
        assert publish.await_args[0][1].status == OrderStatusEnum.ARRIVED_AT_POS


# ── Status transition logic ───────────────────────────────────────────────────


class TestStatusTransitionLogic:
    """Pure checks on VALID_TRANSITIONS — no I/O."""

    def test_created_can_go_to_confirmed(self):
        assert OrderStatusEnum.CONFIRMED in VALID_TRANSITIONS[OrderStatusEnum.CREATED]

    def test_created_can_go_to_cancelled(self):
        assert OrderStatusEnum.CANCELLED in VALID_TRANSITIONS[OrderStatusEnum.CREATED]

    def test_created_cannot_skip_to_packed(self):
        assert OrderStatusEnum.PACKED not in VALID_TRANSITIONS[OrderStatusEnum.CREATED]

    def test_confirmed_can_go_to_packed(self):
        assert OrderStatusEnum.PACKED in VALID_TRANSITIONS[OrderStatusEnum.CONFIRMED]

    def test_confirmed_can_go_to_cancelled(self):
        assert OrderStatusEnum.CANCELLED in VALID_TRANSITIONS[OrderStatusEnum.CONFIRMED]

    def test_confirmed_cannot_revert_to_created(self):
        assert (
            OrderStatusEnum.CREATED not in VALID_TRANSITIONS[OrderStatusEnum.CONFIRMED]
        )

    def test_packed_can_be_refunded_or_disputed(self):
        # Packed is no longer strictly terminal — a packed order can still be
        # refunded (e.g. customer refuses delivery) or disputed (chargeback)
        assert OrderStatusEnum.REFUNDED in VALID_TRANSITIONS[OrderStatusEnum.PACKED]
        assert OrderStatusEnum.DISPUTED in VALID_TRANSITIONS[OrderStatusEnum.PACKED]

    def test_packed_cannot_go_back(self):
        packed_allowed = VALID_TRANSITIONS[OrderStatusEnum.PACKED]
        for status in (
            OrderStatusEnum.CREATED,
            OrderStatusEnum.CONFIRMED,
            OrderStatusEnum.CANCELLED,
            OrderStatusEnum.PAYMENT_FAILED,
        ):
            assert status not in packed_allowed

    def test_cancelled_never_goes_back_to_fulfilment(self):
        """
        Not `== set()` any more, and the difference is deliberate: a cancelled
        order is the single most likely thing to be refunded, and until refunds
        existed the status had no way to say so. What must never come back is
        the kitchen — no `packed`, no `out_for_delivery`, no un-cancelling.
        """
        allowed = VALID_TRANSITIONS[OrderStatusEnum.CANCELLED]
        assert allowed == {OrderStatusEnum.REFUNDED, OrderStatusEnum.DISPUTED}
        for status in (
            OrderStatusEnum.CREATED,
            OrderStatusEnum.CONFIRMED,
            OrderStatusEnum.PACKED,
            OrderStatusEnum.OUT_FOR_DELIVERY,
            OrderStatusEnum.DELIVERED,
        ):
            assert status not in allowed

    def test_a_failed_handover_is_somewhere_an_order_can_leave(self):
        """
        `undelivered` was briefly an ending, on the reasoning that a failed
        handover is cancellation after the box was made. That closed it to
        everything, which also stopped the shop driving a box over itself,
        handing a stuck order to a different courier, or acting on the
        commonest case there is — a driver reporting no answer at the door and
        the customer ringing back ten minutes later.

        So the status reopens and the *refund* is what moved: nothing is paid
        back here, and `cancelled` is where somebody decides it should be.
        """
        allowed = VALID_TRANSITIONS[OrderStatusEnum.UNDELIVERED]
        assert allowed == {
            OrderStatusEnum.PACKED,
            OrderStatusEnum.CANCELLED,
            OrderStatusEnum.REFUNDED,
            OrderStatusEnum.DISPUTED,
        }
        assert OrderStatusEnum.PACKED in allowed, "a second attempt"
        assert OrderStatusEnum.CANCELLED in allowed, "or a decision to stop"
        assert OrderStatusEnum.OUT_FOR_DELIVERY not in allowed, (
            "the way back in is `packed`, where the box is and where dispatch "
            "hangs off — not straight onto a van nobody has booked"
        )

    def test_only_cancelling_pays_the_customer_back(self):
        """
        The rule the reopening depends on. If reaching `undelivered` still
        refunded, a second attempt would be delivering a cake we had already
        handed the money back for.
        """
        from app.services.orders.order_lifecycle import _REFUNDABLE_ENDINGS

        assert _REFUNDABLE_ENDINGS == {OrderStatusEnum.CANCELLED}

    def test_refunded_is_terminal(self):
        assert VALID_TRANSITIONS[OrderStatusEnum.REFUNDED] == set()

    def test_disputed_is_terminal(self):
        assert VALID_TRANSITIONS[OrderStatusEnum.DISPUTED] == set()

    def test_all_statuses_have_an_entry(self):
        for status in OrderStatusEnum:
            assert status in VALID_TRANSITIONS


# ── update_status ─────────────────────────────────────────────────────────────


class TestUpdateStatus:
    async def test_created_to_confirmed_succeeds(self):
        order = _order_mock(status=OrderStatusEnum.CREATED)
        updated = _order_mock(status=OrderStatusEnum.CONFIRMED)
        db = _db_for_update(order, updated)

        result = await update_status(db, order.order_number, OrderStatusEnum.CONFIRMED)

        assert result.status == OrderStatusEnum.CONFIRMED

    async def test_confirmed_to_packed_succeeds(self):
        order = _order_mock(status=OrderStatusEnum.CONFIRMED)
        updated = _order_mock(status=OrderStatusEnum.PACKED)
        db = _db_for_update(order, updated)

        result = await update_status(db, order.order_number, OrderStatusEnum.PACKED)

        assert result.status == OrderStatusEnum.PACKED

    async def test_created_to_cancelled_succeeds(self):
        order = _order_mock(status=OrderStatusEnum.CREATED)
        updated = _order_mock(status=OrderStatusEnum.CANCELLED)
        db = _db_for_update(order, updated)

        result = await update_status(db, order.order_number, OrderStatusEnum.CANCELLED)

        assert result.status == OrderStatusEnum.CANCELLED

    async def test_confirmed_to_cancelled_succeeds(self):
        order = _order_mock(status=OrderStatusEnum.CONFIRMED)
        updated = _order_mock(status=OrderStatusEnum.CANCELLED)
        db = _db_for_update(order, updated)

        result = await update_status(db, order.order_number, OrderStatusEnum.CANCELLED)

        assert result.status == OrderStatusEnum.CANCELLED

    async def test_packed_to_confirmed_raises(self):
        order = _order_mock(status=OrderStatusEnum.PACKED)
        db = _db_for_update(order)

        with pytest.raises(BadRequestError):
            await update_status(db, order.order_number, OrderStatusEnum.CONFIRMED)

    async def test_packed_website_order_can_be_cancelled(self):
        # Policy change: the counter/console may cancel a *website* order that is
        # already `packed` (ready) — a pickup box on a shelf, or a delivery order
        # whose booked courier the cancellation then stands down and whose card
        # it refunds. `update_status` widens the start state for `source==online`
        # via `ONLINE_CANCELLABLE_FROM`. The shared map still keeps `packed →
        # cancelled` shut for everyone who does not opt in through that hatch.
        order = _order_mock(status=OrderStatusEnum.PACKED)  # source defaults to online
        updated = _order_mock(status=OrderStatusEnum.CANCELLED)
        db = _db_for_update(order, updated)

        result = await update_status(db, order.order_number, OrderStatusEnum.CANCELLED)

        assert result.status == OrderStatusEnum.CANCELLED

    async def test_packed_cashier_check_still_cannot_be_cancelled(self):
        # A counter sale is not widened — it is voided through the void flow, not
        # cancelled — so `packed → cancelled` stays shut for it.
        order = _order_mock(status=OrderStatusEnum.PACKED)
        order.source = "cashier"
        db = _db_for_update(order)

        with pytest.raises(BadRequestError):
            await update_status(db, order.order_number, OrderStatusEnum.CANCELLED)

    async def test_cancelled_to_confirmed_raises(self):
        order = _order_mock(status=OrderStatusEnum.CANCELLED)
        db = _db_for_update(order)

        with pytest.raises(BadRequestError):
            await update_status(db, order.order_number, OrderStatusEnum.CONFIRMED)

    async def test_order_not_found_raises_not_found(self):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=None))

        with pytest.raises(NotFoundError):
            await update_status(db, "MM-DOESNOTEXIST", OrderStatusEnum.CONFIRMED)

    async def test_admin_notes_saved_on_order(self):
        order = _order_mock(status=OrderStatusEnum.CREATED)
        order.admin_notes = None
        db = _db_for_update(order)

        await update_status(
            db, order.order_number, OrderStatusEnum.CONFIRMED, admin_notes="Reviewed"
        )

        assert order.admin_notes == "Reviewed"

    async def test_none_admin_notes_leaves_existing_unchanged(self):
        order = _order_mock(status=OrderStatusEnum.CREATED)
        order.admin_notes = "existing note"
        db = _db_for_update(order)

        await update_status(
            db, order.order_number, OrderStatusEnum.CONFIRMED, admin_notes=None
        )

        # admin_notes=None means "don't touch it"
        assert order.admin_notes == "existing note"


# ── create_order error paths ──────────────────────────────────────────────────


class TestCreateOrderErrors:
    async def test_no_session_id_and_no_user_raises(self):
        db = AsyncMock()
        data = OrderCreate(
            email="test@example.com",
            delivery_method=DeliveryMethodEnum.PICKUP,
            payment_method="stripe",
            pickup_contact=_PICKUP_CONTACT,
        )
        with pytest.raises(BadRequestError, match="session_id"):
            await create_order(db, data, user_id=None)

    async def test_cart_not_found_raises(self):
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=None))

        with pytest.raises(BadRequestError, match="[Cc]art"):
            await create_order(db, _pickup_data(), user_id=None)

    async def test_empty_cart_raises(self):
        cart = _cart(items=[])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))

        with pytest.raises(BadRequestError, match="[Ee]mpty"):
            await create_order(db, _pickup_data(), user_id=None)

    async def test_delivery_without_address_raises(self):
        cart = _cart(items=[_cart_item(_product())])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))
        data = OrderCreate(
            email="test@example.com",
            delivery_method=DeliveryMethodEnum.DELIVERY,
            payment_method="stripe",
            session_id="sess_test",
            shipping_address=None,
        )
        with pytest.raises(BadRequestError, match="[Ss]hipping address"):
            await create_order(db, data, user_id=None)

    async def test_inactive_product_in_cart_raises(self):
        cart = _cart(items=[_cart_item(_product(is_active=False))])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))

        with pytest.raises(BadRequestError, match="[Nn]o longer available"):
            await create_order(db, _pickup_data(), user_id=None)

    async def test_product_in_hidden_category_in_cart_raises(self):
        product = _product()
        product.category_id = uuid.uuid4()
        product.category = MagicMock(is_active=False)
        cart = _cart(items=[_cart_item(product)])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))

        with pytest.raises(BadRequestError, match="[Nn]o longer available"):
            await create_order(db, _pickup_data(), user_id=None)


# ── create_order calculations ─────────────────────────────────────────────────


class TestCreateOrderCalculations:
    """
    Test the financial math inside create_order.
    Assertions are made against the Order instance passed to db.add().
    """

    async def test_pickup_delivery_fee_is_zero(self):
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("0.00")

    async def test_single_item_subtotal(self):
        cart = _cart(items=[_cart_item(_product("150.00"), quantity=2)])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.subtotal == Decimal("300.00")
        assert order_arg.total == Decimal("300.00")

    async def test_multiple_items_subtotal_sums(self):
        cart = _cart(
            items=[
                _cart_item(_product("40.00"), quantity=2),  # 80
                _cart_item(_product("60.00"), quantity=1),  # 60
            ]
        )
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.subtotal == Decimal("140.00")

    async def test_selected_options_add_to_unit_price(self):
        product = _product("80.00")
        options = [{"option_name": "extra tier", "option_price": 20}]
        cart = _cart(items=[_cart_item(product, quantity=1, selected_options=options)])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        # unit_price = 80 + 20 = 100
        assert order_arg.subtotal == Decimal("100.00")

    async def test_vat_back_calculation(self):
        """VAT is extracted from a tax-inclusive price at 5% (UAE VAT)."""
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        # 100 * 0.05 / 1.05 = 4.7619... → 4.76
        assert order_arg.vat_amount == Decimal("4.76")
        # 100 / 1.05 = 95.238... → 95.24
        assert order_arg.total_excl_vat == Decimal("95.24")

    async def test_fixed_fee_zone_charges_its_own_fee(self, delivery_pricing):
        find_zone, _ = delivery_pricing
        find_zone.return_value = _zone("35.00")
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("35.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("35.00")

    async def test_dynamic_zone_charges_the_courier_price_rounded_up(
        self, delivery_pricing
    ):
        """The order is written with the same rounded number the checkout showed.

        The basket carries the quote it was shown (courier cost 31.05 → AED 32),
        and the fresh re-quote at creation lands on the same figure, so the order
        is billed 32 (F-COU-16 honours the shown quote; here it matches).
        """
        find_zone, estimate_for_point = delivery_pricing
        find_zone.return_value = _zone("0.00", pricing_mode="dynamic")
        estimate_for_point.return_value = (
            lalamove_service.Estimate(
                cost=Decimal("31.05"),
                currency="AED",
                distance_m=22000,
                quotation_id="q_1",
            ),
            None,
        )
        cart = _cart(items=[_cart_item(_product("100.00"))])
        cart.delivery_quote_cost = Decimal("31.05")  # what the checkout showed
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("32.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("32.00")
        assert order_arg.total == Decimal("132.00")

    async def test_a_dynamic_zone_honours_the_shown_quote_not_a_fresh_requote(
        self, delivery_pricing
    ):
        """F-COU-16: the customer pays the fee they saw, not a re-quote that moved.

        The basket was quoted AED 32 (cost 31.05) moments ago; a fresh courier
        call at creation now says 51. The order must charge 32 — the number the
        customer agreed to — not the drifted re-quote.
        """
        find_zone, estimate_for_point = delivery_pricing
        find_zone.return_value = _zone("0.00", pricing_mode="dynamic")
        estimate_for_point.return_value = (
            lalamove_service.Estimate(
                cost=Decimal("50.40"),  # re-quote drifted up to AED 51
                currency="AED",
                distance_m=30000,
                quotation_id="q_drift",
            ),
            None,
        )
        cart = _cart(items=[_cart_item(_product("100.00"))])
        cart.delivery_quote_cost = Decimal("31.05")  # the shown quote → AED 32
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("32.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("32.00")
        assert order_arg.total == Decimal("132.00")

    async def test_a_dynamic_order_with_a_stale_quote_is_refused(
        self, delivery_pricing
    ):
        """F-COU-16: no recent quote to honour → refuse and re-preview, write nothing.

        The basket's quote aged out, so nothing proves the customer saw the fee
        the fresh re-quote now produces. The order is refused rather than billed a
        delivery fee nobody agreed to.
        """
        find_zone, _ = delivery_pricing
        find_zone.return_value = _zone("0.00", pricing_mode="dynamic")
        cart = _cart(items=[_cart_item(_product("100.00"))])
        cart.delivery_quote_at = datetime.datetime.now(
            datetime.timezone.utc
        ) - datetime.timedelta(hours=2)
        db = _db_for_create(cart, _order_mock())

        with pytest.raises(BadRequestError):
            await create_order(db, _delivery_data(), user_id=None)

        assert db.add.call_args_list == [], "nothing was written"

    async def test_an_unquotable_dynamic_pin_refuses_the_order(self, delivery_pricing):
        """
        The point of the whole refusal: no price, no order. Taking the money and
        discovering at dispatch that nobody will carry it is the outcome this
        exists to prevent.
        """
        find_zone, estimate_for_point = delivery_pricing
        find_zone.return_value = _zone("0.00", pricing_mode="dynamic")
        estimate_for_point.return_value = (None, "Outside the service area")
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock())

        with pytest.raises(BadRequestError):
            await create_order(db, _delivery_data(), user_id=None)

        assert db.add.call_args_list == [], "nothing was written"

    async def test_a_fixed_fee_zone_survives_a_courier_outage(self, delivery_pricing):
        """
        Its price never came from the courier, so a courier that will not answer
        changes nothing the customer can see.
        """
        find_zone, estimate_for_point = delivery_pricing
        find_zone.return_value = _zone("15.00")
        estimate_for_point.return_value = (None, "Courier quote failed")
        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("15.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("15.00")

    async def test_free_delivery_at_the_threshold(self, delivery_pricing):
        find_zone, _ = delivery_pricing
        find_zone.return_value = _zone("25.00")
        cart = _cart(items=[_cart_item(_product("150.00"))])
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("0.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("0.00")

    async def test_free_delivery_above_threshold(self, delivery_pricing):
        find_zone, _ = delivery_pricing
        find_zone.return_value = _zone("25.00")
        cart = _cart(items=[_cart_item(_product("250.00"))])
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("0.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("0.00")

    async def test_a_courier_priced_zone_charges_however_big_the_basket(
        self, delivery_pricing
    ):
        """
        The fee out there is a bill someone sends us, not a margin we chose, and
        it is the same 40 dirhams whether the order is 50 or 500.
        """
        find_zone, estimate_for_point = delivery_pricing
        find_zone.return_value = _zone("0.00", pricing_mode="dynamic", free=False)
        cart = _cart(items=[_cart_item(_product("500.00"))])
        db = _db_for_create(cart, _order_mock(delivery_fee=Decimal("40.00")))

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("40.00")
        assert order_arg.total == Decimal("540.00")

    async def test_order_number_starts_at_001_for_first_order(self):
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock(), last_order_seq=None)

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.order_number.endswith("-001")

    async def test_order_number_increments_from_last(self):
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock(), last_order_seq=5)

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.order_number.endswith("-006")

    async def test_order_number_increments_past_four_digits(self):
        """Regression: a string max would sort '-999' above '-1000'."""
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock(), last_order_seq=1000)

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.order_number.endswith("-1001")

    async def test_cart_items_deleted_after_order_created(self):
        ci = _cart_item(_product())
        cart = _cart(items=[ci])
        db = _db_for_create(cart, _order_mock(), cart_items=[ci])

        await create_order(db, _pickup_data(), user_id=None)

        db.delete.assert_called()

    async def test_email_stored_on_order(self):
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock())
        data = OrderCreate(
            email="customer@example.com",
            delivery_method=DeliveryMethodEnum.PICKUP,
            payment_method="stripe",
            session_id="sess_test",
            pickup_contact=_PICKUP_CONTACT,
        )
        await create_order(db, data, user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.email == "customer@example.com"

    async def test_payment_method_stored_on_order(self):
        """
        The column records what the *customer* chose, not who processed it.

        `_pickup_data` still sends `stripe`, which is what a browser holding the
        previous bundle posts and what every card order written before the
        method/gateway split carries. It has to keep working, and it has to be
        normalised on the way in — a gateway's name landing in this column is
        how the two questions got conflated in the first place.
        """
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.payment_method == "card"

    async def test_a_card_order_never_records_a_gateway_as_its_method(self):
        """
        Whatever card-ish word arrives, `card` is what is written.

        `ziina` is deliberately not in this list and is rejected by the schema:
        it has never been a value of this column and accepting it would invite a
        client to name a gateway where a method belongs. `stripe` is here only
        because it is already on tens of thousands of rows.
        """
        for sent in ("card", "stripe"):
            cart = _cart(items=[_cart_item(_product())])
            db = _db_for_create(cart, _order_mock())
            data = OrderCreate(
                email="test@example.com",
                delivery_method=DeliveryMethodEnum.PICKUP,
                payment_method=sent,
                session_id="sess_test",
                pickup_contact=_PICKUP_CONTACT,
            )

            await create_order(db, data, user_id=None)

            order_arg = db.add.call_args_list[0][0][0]
            assert order_arg.payment_method == "card", sent

    async def test_initial_status_is_created(self):
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.status == OrderStatusEnum.CREATED

    async def test_a_delivery_records_what_the_checkout_promised(self, monkeypatch):
        """
        The order carries the promise, so every email about it can repeat the
        number the customer was actually shown.

        Before this, each reader worked out its own: checkout read the batch
        window that was open at the time, and the confirmation email — sent
        before any batch exists — fell back to a generic prep-plus-drive sum.
        MM-20260805-008 was quoted 19:00 on the page and 17:25 in the inbox.
        """
        # The fixture stubs the resolver to `None` because these tests are not
        # about the four promise rules — but this one is about the promise being
        # *written down*, so it needs a real answer to come back.
        monkeypatch.setattr(
            order_service.delivery_promise,
            "promise_for_zone",
            AsyncMock(
                return_value=delivery_promise.DeliveryPromise(
                    at=datetime.datetime(
                        2026, 8, 8, 19, 0, tzinfo=datetime.timezone.utc
                    ),
                    precision="time",
                    reason="batch:Dubai/Batch 3 closes 2026-08-08 18:00 +90m",
                )
            ),
        )
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _delivery_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.promised_at is not None
        assert order_arg.promised_precision == "time"
        assert order_arg.promised_precision in {"time", "day"}

    async def test_a_collection_order_promises_nothing(self):
        """
        There is nothing for a stored copy to protect. A pickup estimate is
        `created_at + prep`, which is the same answer however often it is
        derived — unlike a delivery, whose window has closed by the time any
        email is sent.
        """
        cart = _cart(items=[_cart_item(_product())])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.promised_at is None
        assert order_arg.promised_precision is None


# ── Stock-tracked products ────────────────────────────────────────────────────


class TestCreateOrderStock:
    async def test_stock_product_is_decremented_at_creation(self):
        product = _product(is_stock_product=True, stock_quantity=5)
        cart = _cart(items=[_cart_item(product, quantity=2)])
        db = _db_for_create(
            cart,
            _order_mock(),
            # Guarded UPDATE affected a row → stock was claimed.
            extra_results=[_result(scalar_one_or_none=product.id)],
        )

        await create_order(db, _pickup_data(), user_id=None)

        # Found rather than indexed. It used to be the second query and is now
        # the third — the order is priced in full, tax lookup included, before
        # anything is claimed for it — and a test that pins the *position* of a
        # statement fails every time a query is added anywhere above it while
        # saying nothing about the thing it was written to check.
        statements = [str(call[0][0]) for call in db.execute.call_args_list]
        assert any("stock_quantity" in statement for statement in statements)

    async def test_out_of_stock_product_fails_the_order(self):
        product = _product(is_stock_product=True, stock_quantity=1)
        cart = _cart(items=[_cart_item(product, quantity=2)])
        db = _db_for_create(
            cart,
            _order_mock(),
            # Guarded UPDATE affected no rows → not enough stock.
            extra_results=[_result(scalar_one_or_none=None)],
        )

        with pytest.raises(BadRequestError, match="[Oo]ut of stock"):
            await create_order(db, _pickup_data(), user_id=None)

    async def test_non_stock_product_is_not_decremented(self):
        cart = _cart(items=[_cart_item(_product(), quantity=2)])
        db = _db_for_create(cart, _order_mock())

        await create_order(db, _pickup_data(), user_id=None)

        # Second execute is the order-number query, not a stock UPDATE.
        second = db.execute.call_args_list[1][0][0]
        assert "stock_quantity" not in str(second)


# ── Promo code applied to order ───────────────────────────────────────────────


class TestCreateOrderWithPromo:
    """
    Tests for orders that include a promo code.
    promo_code_service is patched so tests focus on order_service math.
    """

    def _promo_db(self, cart, final_order) -> AsyncMock:
        """
        DB mock wired for create_order WITH a promo (max_uses=None branch).
        Execute call order:
          1. cart lookup
          2. _generate_order_number
          3. promo uses UPDATE (always runs even when max_uses is None)
          4. select CartItems for deletion
          5. final Order reload
        """
        db = AsyncMock()
        db.add = MagicMock()
        db.delete = AsyncMock()
        db.flush = AsyncMock()
        db.begin_nested = MagicMock()
        db.execute = AsyncMock(
            side_effect=_sequenced(
                [
                    _result(scalar_one_or_none=cart),  # cart lookup
                    _result(scalar_one_or_none=None),  # order number
                    _result(),  # promo uses UPDATE
                    _result(scalars_all=[]),  # cart item deletion
                    _result(scalar_one=final_order),  # final reload
                ]
            )
        )
        return db

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_percentage_promo_reduces_total(self, mock_get_promo, mock_validate):
        """Regression: Decimal discount_amount must not cause TypeError."""
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("15.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = self._promo_db(
            cart, _order_mock(discount=Decimal("15.00"), total=Decimal("85.00"))
        )

        await create_order(db, _pickup_data(promo_code="MM15"), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.discount_amount == Decimal("15.00")
        assert order_arg.total == Decimal("85.00")

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_promo_discount_no_type_error(self, mock_get_promo, mock_validate):
        """
        Explicit regression: Decimal subtotal - Decimal discount_amount must not raise.
        Was: TypeError: unsupported operand type(s) for -: 'decimal.Decimal' and 'float'
        """
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("15.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = self._promo_db(cart, _order_mock())

        # Must not raise TypeError
        await create_order(db, _pickup_data(promo_code="MM15"), user_id=None)

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_promo_stored_on_order(self, mock_get_promo, mock_validate):
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("10.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            code="SAVE10",
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = self._promo_db(cart, _order_mock())

        await create_order(db, _pickup_data(promo_code="SAVE10"), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.promo_code_used == "SAVE10"

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_the_arabic_spelling_is_stored_as_the_english_one(
        self, mock_get_promo, mock_validate
    ):
        """
        One coupon, one value on the order.

        The two codes are names for the same row, so storing whichever was typed
        would leave `promo_code_used` holding either — and every count that
        reads it, including the per-customer ceiling, would have to know about
        both spellings to get the right answer.
        """
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("10.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            code="SAVE10",
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = self._promo_db(cart, _order_mock())

        await create_order(db, _pickup_data(promo_code="خصم10"), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.promo_code_used == "SAVE10"

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_invalid_promo_raises_bad_request(
        self, mock_get_promo, mock_validate
    ):
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=False, message="Promo code not found"
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))

        with pytest.raises(BadRequestError, match="[Pp]romo"):
            await create_order(db, _pickup_data(promo_code="BADCODE"), user_id=None)

    @pytest.mark.parametrize(
        "refusal",
        [
            "We don't recognise that code — check the spelling and try again",
            "This code has expired",
            "This code has been fully claimed",
            "This code is for new customers only",
            "Add AED 50 more to your basket to use this code",
        ],
    )
    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_the_refusal_reaches_the_customer_word_for_word(
        self, mock_get_promo, mock_validate, refusal
    ):
        """
        No prefix, no rewording, no second opinion.

        These used to be raised as `Promo code: {message}`, which produced
        "Promo code: Promo code is not active" and gave every refusal the same
        opening — so a customer read the prefix, assumed a typo, and retyped a
        code that had expired. `promo_code_service.validate` writes the sentence
        the customer should read; this is the only thing between it and them,
        and the one thing it must not do is add to it.
        """
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=False, message=refusal
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))

        with pytest.raises(BadRequestError) as exc:
            await create_order(db, _pickup_data(promo_code="SAVE15"), user_id=None)

        assert exc.value.detail == refusal

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_the_delivery_method_reaches_the_gate(
        self, mock_get_promo, mock_validate
    ):
        """
        The phone gate is a delivery rule, and only `validate` knows the rule —
        so `create_order` has to tell it which kind of order this is.

        Before this, it did not, and the phone it passed came solely from the
        shipping address. A pickup has none, so a collection carrying a gated
        coupon was refused at submit no matter what the customer did, while the
        delivery it was written to protect was judged on the same missing
        value. Both halves are asserted here because either one alone still
        reproduces that bug.
        """
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("10.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            code="NEW",
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = self._promo_db(cart, _order_mock())

        await create_order(db, _pickup_data(promo_code="NEW"), user_id=None)

        kwargs = mock_validate.call_args.kwargs
        assert kwargs["delivery_method"] == DeliveryMethodEnum.PICKUP
        # And this is the one caller that refuses rather than reports.
        assert kwargs["enforce_phone_verification"] is True

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_an_unverified_delivery_order_is_refused_in_its_own_words(
        self, mock_get_promo, mock_validate
    ):
        """
        Told apart from every other promo refusal, because it is the only one
        the customer can still act on: the address form has the button. A
        generic "Promo code: ..." sends them hunting for a bad code instead.
        """
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=False,
            message="Verify your phone number to use this code",
            requires_phone_verification=True,
            phone_verified=False,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = AsyncMock()
        db.execute = AsyncMock(return_value=_result(scalar_one_or_none=cart))

        with pytest.raises(BadRequestError, match="[Vv]erify your mobile number"):
            await create_order(db, _delivery_data(promo_code="NEW"), user_id=None)

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_discount_brings_delivery_to_free_at_threshold(
        self, mock_get_promo, mock_validate, delivery_pricing
    ):
        """
        Discount reduces the subtotal to exactly the threshold (150 AED), so a
        fixed-fee zone delivers free: subtotal=250, discount=100 → 150.

        It is the discounted figure that is compared, not the basket — a
        customer who has paid 150 has bought a 150 dirham order whatever the
        sticker said.
        """
        find_zone, _ = delivery_pricing
        find_zone.return_value = _zone("15.00")
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("100.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("250.00"))])
        db = self._promo_db(
            cart,
            _order_mock(
                delivery_method=DeliveryMethodEnum.DELIVERY,
                delivery_fee=Decimal("0.00"),
            ),
        )

        await create_order(db, _delivery_data(promo_code="DISC50"), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.delivery_fee == Decimal("0.00")

    @patch("app.services.orders.order_service.promo_code_service.validate")
    @patch("app.services.orders.order_service.promo_code_service.get_promo")
    async def test_vat_calculated_on_discounted_amount(
        self, mock_get_promo, mock_validate
    ):
        """VAT base is (subtotal - discount), not the full subtotal."""
        # subtotal=100, discount=10 → taxable=90
        # vat = 90 * 0.05 / 1.05 = 4.2857... → 4.29
        mock_validate.return_value = PromoCodeValidateResponse(
            valid=True, discount_amount=Decimal("10.00")
        )
        mock_get_promo.return_value = MagicMock(
            max_uses=None,
            id=uuid.uuid4(),
            first_orders_limit=None,
            max_uses_per_user=None,
        )

        cart = _cart(items=[_cart_item(_product("100.00"))])
        db = self._promo_db(cart, _order_mock())

        await create_order(db, _pickup_data(promo_code="SAVE10"), user_id=None)

        order_arg = db.add.call_args_list[0][0][0]
        assert order_arg.vat_amount == Decimal("4.29")
        assert order_arg.total_excl_vat == Decimal("85.71")
