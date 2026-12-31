from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from app.models.order import DeliveryMethodEnum, OrderStatusEnum

# Re-exported so `from app.schemas.order import PaymentMethodEnum` keeps working.
# It is defined next to the model rather than here because it is now a domain
# value with a column behind it — `card` versus `cod` — and not a shape the API
# happens to accept. See `app/models/payment_gateway.py` for why `stripe` is
# still in it.
from app.models.payment_gateway import PaymentMethodEnum  # noqa: F401
from app.schemas.courier import CourierBadge
from app.schemas.loyalty import LoyaltyStatus
from app.schemas.marketplace_return import MarketplaceReturnInfo
from app.schemas.pnl import OrderPnlBrief
from app.schemas.pos.legal_entity import OrderLegalEntity
from app.schemas.surcharge import SurchargeLine

from .address import AddressCreate
from .fulfilment import FulfilmentResponse


class OrderItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    product_id: UUID | None
    product_name: str
    product_sku: str
    product_translations: dict[str, dict[str, str]] = {}
    quantity: int
    base_price: float
    options_price: float
    unit_price: float
    total_price: float
    selected_options_snapshot: list[Any] = []
    #: What the customer asked to have written on this line, if anything.
    personalisation_note: str | None = None


class PickupContactCreate(BaseModel):
    """Who is collecting a store-pickup order, and how to reach them.

    A pickup order has no address, so it used to carry no name and no number —
    the shop was left with only an email. These are collected at checkout the
    same way a delivery address collects them and land on `customer_name` /
    `customer_phone`, so the counter can call the customer and the
    new-customer coupon has a phone identity to key on. Validation of the
    number itself is delegated to `describe_phone` in `_persist_order`, exactly
    as the shipping address's phone is — the length bounds here only match
    `AddressCreate.phone`.
    """

    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=7, max_length=20)


class ReceiverCreate(BaseModel):
    """Someone other than the orderer receiving a delivery — a gift.

    Optional, and delivery only. The name and number here are what the courier
    is given for the drop-off (see `address_format.delivery_contact`); the
    orderer's own number stays on `Order.customer_phone` and remains what the
    per-customer coupon rules key on, so ordering for someone else never spends
    the recipient's coupon allowance. Not phone-verified. Same length bounds as
    the shipping address's phone; normalised through `describe_phone` on write.
    """

    name: str = Field(min_length=1, max_length=150)
    phone: str = Field(min_length=7, max_length=20)


class OrderCreate(BaseModel):
    #: Where the confirmation goes, and half of who this customer is.
    #:
    #: This was optional, on the reasoning that a phone number is enough to run
    #: a delivery and that demanding an address at checkout cost more orders
    #: than it saved. That trade has been re-taken and reversed, for two
    #: reasons the old rule could not answer:
    #:
    #: * every order gets written confirmation. An order the customer has no
    #:   record of is one they ring the shop about, and the mailer refuses to
    #:   write to the `…@guest.local` placeholder that stood in for a missing
    #:   address — so "optional" meant "silently no confirmation".
    #: * the new-customer coupon is refused on identity, and a missing email
    #:   left the phone number as the only thing holding the rule up. Two
    #:   identities are meaningfully harder to churn through than one.
    #:
    #: Required rather than defaulted, so a client that omits it is told so
    #: instead of quietly buying a placeholder — see `_email_is_not_optional`.
    email: EmailStr
    delivery_method: DeliveryMethodEnum
    shipping_address: AddressCreate | None = (
        None  # required if delivery_method == delivery
    )
    #: Which branch the customer is coming to. Only read for a pickup order, and
    #: optional even then: an order placed by a client that predates the picker
    #: still has to be accepted, and falls back to the branch the shop would have
    #: resolved for it anyway.
    pickup_branch_id: UUID | None = None
    #: Who is collecting a pickup order — required when `delivery_method` is
    #: `pickup`, ignored otherwise (a delivery carries its contact on the
    #: shipping address). See `_contact_matches_method`.
    pickup_contact: PickupContactCreate | None = None
    #: An optional gift recipient for a delivery order. Delivery only — dropped
    #: on a pickup order rather than refused, so an old client can't wedge on it.
    #: Drives the courier drop-off contact; never touches the coupon identity.
    receiver: ReceiverCreate | None = None
    #: The language the checkout was in. Everything the shop writes about this
    #: order is written in it. Anything unrecognised is normalised to English by
    #: `order_service` rather than refused — a bad locale must not lose a sale.
    locale: str | None = Field(None, max_length=5)
    promo_code: str | None = None
    #: What the customer chose, not who will process it. `stripe` is still
    #: accepted because a browser holding the previous bundle sends it and means
    #: `card`; `order_service` normalises it before the row is written.
    payment_method: PaymentMethodEnum = Field(
        description="card | cod (legacy aliases: stripe, tabby, tamara)"
    )
    notes: str | None = None
    # Guest checkout: identify which cart to convert
    session_id: str | None = None
    #: The storefront's idempotency key for this checkout attempt — a UUID minted
    #: client-side, the same value across every retry of the same attempt. When a
    #: `POST /orders` times out the browser cannot tell a lost request from a lost
    #: response, so it replays this id; a repeat with an id already on an order
    #: returns that order instead of writing a second one (F-WEB-5). Optional: a
    #: client that sends none simply gets the old non-idempotent behaviour.
    client_request_id: UUID | None = None
    #: The loyalty reward the checkout was showing when the button was pressed.
    #: The server decides what the order gets; this only lets it refuse, rather
    #: than quietly charge more, when a reward shown a moment ago has since been
    #: used by another order from the same number.
    loyalty_discount_shown: Decimal | None = Field(default=None, ge=0)

    @field_validator("email", mode="after")
    @classmethod
    def _normalise_email(cls, value: str) -> str:
        """
        Fold the address to lower case on the way in.

        `orders.email` is what every ownership check keys on — the confirmation
        page, the track page, the new-customer coupon — and each of those
        lower-cases the value it compares. Stored verbatim, `John@x.com` never
        matched `john@x.com`, so a customer who capitalised their address at
        checkout was locked out of their own order. Normalising here means the
        column only ever holds the canonical form, and `_persist_order` folds
        the fallback the same way for the paths that do not reach this schema.
        """
        return value.strip().lower()

    @model_validator(mode="before")
    @classmethod
    def _email_is_not_optional(cls, data: Any) -> Any:
        """
        Say *why* the order was refused, in words a customer can act on.

        Email has only just become required, and a browser holding the previous
        bundle still posts a complete checkout with no `email` key in it — or
        with the null or empty string the old optional field accepted. Left to
        Pydantic those are three different complaints ("Field required", "Input
        should be a valid string", "value is not a valid email address"), and
        the storefront's client joins the `msg` of each 422 entry straight into
        the toast the customer reads. None of them names the field, and none of
        them is an instruction anybody can follow.

        There is no `RequestValidationError` handler to fix this centrally, and
        adding one would re-word every 422 the API has ever returned. So this
        one field states its own case: `PydanticCustomError` replaces the
        message verbatim, with none of the "Value error, " prefix a plain
        `ValueError` would carry, and the response stays the ordinary 422 shape
        every client already understands.
        """
        if isinstance(data, dict):
            given = data.get("email")
            if given is None or (isinstance(given, str) and not given.strip()):
                raise PydanticCustomError(
                    "missing",
                    "Please enter your email address — your order confirmation "
                    "is sent to it.",
                )
        return data

    @model_validator(mode="after")
    def _contact_matches_method(self) -> "OrderCreate":
        """Tie the checkout-level contacts to the fulfilment method.

        A pickup order has no address to carry a name and number, so it must
        bring a `pickup_contact` of its own — refused with a message the
        customer can act on, the same shape as the missing-email complaint. A
        `receiver` is a delivery-only idea (it names who a courier hands the
        order to); it is dropped on a pickup order rather than rejected, so a
        browser holding an older bundle that always sends the field cannot wedge
        on it.
        """
        if self.delivery_method == DeliveryMethodEnum.PICKUP:
            if self.pickup_contact is None:
                raise PydanticCustomError(
                    "missing",
                    "Please enter your name and phone number so we can reach "
                    "you about your pickup order.",
                )
            self.receiver = None
        return self


class OrderStatusUpdate(BaseModel):
    status: OrderStatusEnum
    admin_notes: str | None = None


class ThirdPartyCourierCostUpdate(BaseModel):
    """What a third-party courier charged for a delivered order, entered by hand.

    `cost: null` clears it. VAT inclusive unless `vat_inclusive` is false, in
    which case 5% is added before it is stored.
    """

    cost: Decimal | None = Field(default=None, ge=0, le=10000, decimal_places=2)
    vat_inclusive: bool = True


class OrderRefundRequest(BaseModel):
    """An admin-initiated refund of one slice of a delivered website order."""

    #: The amount to hand back now, in the order's currency. Capped server-side at
    #: what is still refundable (the goods not yet returned); an amount over that
    #: is refused rather than clamped, so the admin is never told a larger refund
    #: went through than actually did.
    amount: Decimal = Field(..., gt=0)
    admin_notes: str | None = None


class OrderStatusStamp(BaseModel):
    """When this order reached one status.

    Two fields and no more. The row behind it also carries who moved the order
    and from where, and none of that belongs in a payload the customer's own
    order page reads — same reasoning as `OrderDeliveryResponse` being kept out
    of `OrderResponse`. The admin's `GET /orders/{n}/status-events` is where the
    rest of the row is served.
    """

    model_config = ConfigDict(from_attributes=True)

    status: str
    at: datetime


class ReceiverResponse(BaseModel):
    """The gift recipient on an order placed for someone else.

    Present only when a `receiver` was given at checkout (delivery orders). The
    name and number here are what the courier was handed for the drop-off; the
    orderer's own contact stays on the order's `customer_*` fields.
    """

    model_config = ConfigDict(from_attributes=True)

    name: str
    phone: str
    phone_country: str | None = None
    phone_type: str | None = None


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_number: str
    user_id: UUID | None
    email: str
    delivery_method: DeliveryMethodEnum
    delivery_fee: float
    #: The small-basket surcharge. Zero on most orders; its own field rather
    #: than folded into `delivery_fee` so the storefront can label it honestly
    #: and explain why it is there.
    low_order_fee: float = 0.0
    #: Every non-zero fee on top of the goods and delivery, labelled
    #: (`order_surcharges`) — the generic form of `low_order_fee`, so a screen
    #: lists a fee added later without a release.
    surcharges: list[SurchargeLine] = []
    subtotal: float
    discount_amount: float
    #: The part of `discount_amount` that is the loyalty reward; zero without one.
    loyalty_discount_amount: float = 0.0
    total: float
    status: OrderStatusEnum
    promo_code_used: str | None
    shipping_address_snapshot: dict[str, Any] | None
    payment_method: str | None
    payment_provider: str | None
    payment_id: str | None
    #: Why the last payment attempt failed, for a customer to read. Only ever set
    #: while the order is `payment_failed`; null the moment a later attempt pays.
    #:
    #: Two fields because two gateways answer differently. `payment_failure_reason`
    #: is a normalised code (`PaymentFailureReason`) the storefront localises into
    #: one honest sentence — Stripe fills it. `payment_failure_message` is a
    #: gateway's own human message, shown verbatim when there is no code to
    #: localise — Ziina fills it. The client prefers the code and falls back to
    #: the message. Both null on an order that was abandoned rather than declined.
    payment_failure_reason: str | None = None
    payment_failure_message: str | None = None
    #: How much has been sent back to the card, in the order's currency. Zero on
    #: everything that has not been refunded, which is almost every order.
    #:
    #: On the response because the cancelled and undelivered emails read it: the
    #: customer is told the actual figure that left our account rather than a
    #: promise that "any payment taken is being returned", which was true and
    #: unhelpfully vague.
    #:
    #: Coerced from None below: the column is NOT NULL with a default, so a row
    #: read from the database always has a number, but an Order built in memory
    #: and not yet flushed reads None — and the confirmation email is rendered
    #: from exactly such an object, inside the same request that created it.
    refunded_amount: float = 0
    #: When the *first* of those refunds was recorded. Null when nothing was.
    refunded_at: datetime | None = None
    vat_rate: float
    vat_amount: float
    total_excl_vat: float
    #: The legal entity (trade licence) this order was issued under. Null on a
    #: historical order.
    legal_entity: OrderLegalEntity | None = None
    notes: str | None
    # The internal `admin_notes` is NOT here — it would be served to the customer
    # on every order read (F-ORD-10). Its one legitimate customer-facing use, the
    # note shown when an order is cancelled/refunded, is carried by
    # `cancellation_reason` below, which `to_response` fills from `admin_notes`
    # only for a settled (cancelled-family) order. The raw note lives on the
    # admin-only `OrderAdminDetails`.
    cancellation_reason: str | None = None
    created_at: datetime
    updated_at: datetime
    items: list[OrderItemResponse] = []
    #: Whether this order's email already belongs to a real account.
    #:
    #: Only ever true for a signed-up user — a guest's generated `@guest.local`
    #: identity is not an account anyone can sign in to. It rides on the order
    #: rather than living behind an "is this email registered?" endpoint,
    #: because such an endpoint answers that question for *any* address; this
    #: one only answers it for someone who already holds the order number and
    #: the email that placed it.
    email_has_account: bool = False
    #: How the order reaches this customer — when to expect it, where to collect
    #: it, and a live map when there is one. Null on a response built without a
    #: session to load it from (the POS path, and anything constructed in a
    #: test); every customer-facing route fills it in.
    #:
    #: Deliberately narrow. The admin's `OrderDeliveryResponse` carries the
    #: courier, the driver and what the run cost; none of that is here, and the
    #: separation is what keeps "the customer is not told who carries their
    #: cake" a property of the type rather than a rule someone has to remember.
    fulfilment: FulfilmentResponse | None = None
    #: The kitchen this order is fulfilled from — the same field, and the same
    #: meaning, as `OrderListResponse.branch_id`; null for an order placed before
    #: zones named a branch. A bare id, not the branch's name or address: it
    #: carries the *who bakes it* the owner order notification needs (which the
    #: courier-free `fulfilment` block deliberately withholds from delivery
    #: orders) without putting a kitchen's address on the customer's track page.
    branch_id: UUID | None = None
    #: Which channel rang this up — `online` for the storefront, `cashier` for
    #: the counter. Carried so the mailer can tell them apart: a counter sale is
    #: handed over across the counter with a printed receipt, and has no use for
    #: "your order is confirmed".
    #:
    #: Null only on a response built by hand in a test — the column itself is
    #: NOT NULL. Nothing customer-facing renders it; it is here because the
    #: alternative was for each of the mailer's callers to remember the rule.
    source: str | None = None
    #: The customer's name and number, shown together wherever either shows. A
    #: website order carries these on `shipping_address_snapshot` and may leave
    #: them null here; an aggregator or counter order carries them here.
    customer_name: str | None = None
    #: E.164 ("+971501234567"), normalised on every write path. The dial code is
    #: inside it; `customer_phone_country` (ISO "AE") and `customer_phone_type`
    #: ("mobile"/"landline"/"toll_free") sit beside it for readability.
    customer_phone: str | None = None
    customer_phone_country: str | None = None
    customer_phone_type: str | None = None
    #: A code to enter after dialling the number to reach the customer — Deliveroo
    #: only, kept apart from the number and joined by the client for display.
    customer_phone_access_code: str | None = None
    #: The gift recipient, when the order was placed for someone else. Their
    #: name and number are what the courier was given for the drop-off; null on
    #: an ordinary order. The orderer's own contact stays on `customer_*`, and
    #: the coupon rules never key on the receiver.
    receiver: ReceiverResponse | None = None
    #: For an aggregator order (`source == "aggregator"`), the channel it came
    #: in on. Drives the admin channel tab/badge and is null on everything else.
    aggregator_channel: str | None = None
    #: The delivery charge the marketplace showed the customer on an aggregator
    #: order — theirs, not ours, and kept out of `delivery_fee`. Shown on the
    #: receipt only; null on everything else.
    aggregator_delivery_fee: float | None = None
    #: The short driver-facing pickup code for an aggregator order (Talabat
    #: "1445", the GrubOps sequence where none exists). Null on everything else.
    aggregator_display_code: str | None = None
    #: The aggregator's own rider on an aggregator order, as GrubOps reports it —
    #: a name, a mobile, and its delivery-job status verbatim. MM books no courier
    #: for these, so this is all the driver detail there is (no live GPS, hence no
    #: distance); the packed panel shows it beside the channel logo. Null until a
    #: rider is assigned, and on every non-aggregator order.
    aggregator_driver_name: str | None = None
    aggregator_driver_phone: str | None = None
    aggregator_driver_status: str | None = None
    #: Why the marketplace cancelled an aggregator order, as GrubOps's own reason
    #: code (`TOO_BUSY`, `ITEM_OUT_OF_STOCK`, …). Set only when the ingest mirrored
    #: a GrubOps cancellation in; null on a live order, a website/counter
    #: cancellation, and every order that was not cancelled by the marketplace.
    aggregator_cancel_reason: str | None = None
    #: The marketplace's own long order id for an aggregator order, for support
    #: and tracing. Null on everything else.
    external_reference: str | None = None
    #: Who is carrying it, as a badge (code, name, logo). Filled for an
    #: aggregator order from its channel; null for a website order here (the
    #: admin's `OrderDeliveryResponse.courier` carries the dispatched courier).
    courier: CourierBadge | None = None
    #: The language this order was placed in, and the one every email about it
    #: is written in.
    locale: str = "en"
    #: Where the customer stands in the loyalty programme with this order
    #: counted. Null when the order does not count (cancelled, undelivered,
    #: unpaid), when no programme is running, or on a response built without a
    #: session.
    loyalty: LoyaltyStatus | None = None
    #: When this order reached each status, oldest first, at most one entry per
    #: status.
    #:
    #: The timeline used to source four of its five stamps from
    #: `order_deliveries`, which only an integrated courier ever fills — so a
    #: pickup order, a third-party zone or an order somebody walked through by
    #: hand showed `created` and four blanks. These come from the order's own
    #: history and exist whoever carried it.
    #:
    #: The *latest* row per status rather than the first: an order that went
    #: undelivered and was re-dispatched should show the dispatch that is
    #: actually happening, not the one that failed.
    status_history: list[OrderStatusStamp] = []

    @field_validator("refunded_amount", "loyalty_discount_amount", mode="before")
    @classmethod
    def _no_refund_is_zero(cls, value: Any) -> Any:
        """
        None means nothing was refunded, not "invalid".

        The column is NOT NULL with a default, so a row read back from the
        database always carries a number. An `Order` built in memory and not yet
        flushed does not — and the confirmation email is rendered from exactly
        such an object, inside the same request that created it.
        """
        return 0 if value is None else value

    @model_validator(mode="after")
    def _fill_courier(self) -> "OrderResponse":
        """Derive the carrier badge from the channel when nothing set it.

        Only an aggregator order resolves here — a website order's courier lives
        on the admin delivery record, not on the customer-facing order.
        """
        if self.courier is None:
            self.courier = CourierBadge.for_order(
                source=self.source, aggregator_channel=self.aggregator_channel
            )
        return self


class OrderListResponse(BaseModel):
    """
    One row on the admin's orders screen, whichever channel it came from.

    Web and POS orders share one table, so they share one row shape. The
    channel-specific fields are null for the other channel rather than split
    across two models — a single list that has to union two shapes is how the
    admin ended up with two screens in the first place.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    order_number: str
    #: The ticket number a local-first register printed (`T1-0042`); null for
    #: every order the server numbered. Show `display_number ?? order_number`.
    display_number: str | None = None
    #: How a synced local-first counter sale compared with the server's
    #: re-price (`verified` | `mismatch` | `unverified`); null otherwise.
    pricing_status: str | None = None
    email: str
    status: OrderStatusEnum
    total: float
    delivery_method: DeliveryMethodEnum
    payment_provider: str | None
    created_at: datetime
    item_count: int = 0

    # ── which channel, and what that channel needs shown ──────────────────────
    #: `online` for the storefront, `cashier` for the counter. Null on orders
    #: placed before the two channels shared a table.
    source: str | None = None
    #: The counter lifecycle, which is a different shape from `status`.
    pos_status: str | None = None
    order_type: str | None = None
    #: The kitchen. Null for an order placed before zones named a branch.
    branch_id: UUID | None = None
    #: The short number the counter calls out — "order 12".
    check_number: int | None = None
    customer_name: str | None = None
    #: Shown beneath the name in the orders list (E.164). Its country/type and any
    #: Deliveroo access code sit alongside; the client joins the code for display.
    customer_phone: str | None = None
    customer_phone_country: str | None = None
    customer_phone_type: str | None = None
    customer_phone_access_code: str | None = None
    delivery_fee: float | None = None
    low_order_fee: float | None = None
    #: The loyalty reward taken off this order; null or zero on every other.
    loyalty_discount_amount: float | None = None
    #: For an aggregator order, the channel it came in on ("Talabat", "Keeta
    #: 2.0"…), so the list can show the marketplace logo in place of a bare
    #: "Website" badge. Null on web/counter.
    aggregator_channel: str | None = None
    #: Who is carrying it, as a badge (code, name, logo) — filled for an
    #: aggregator order from its channel, so the list renders the courier logo.
    courier: CourierBadge | None = None

    @model_validator(mode="after")
    def _fill_courier(self) -> "OrderListResponse":
        if self.courier is None:
            self.courier = CourierBadge.for_order(
                source=self.source, aggregator_channel=self.aggregator_channel
            )
        return self


class AdminOrderListResponse(OrderListResponse):
    """
    A row on the console's orders screen: the shared row plus its P&L.

    Its own class so the margin can never reach the customer's own order list,
    which returns the parent — what a courier cost us or a marketplace kept is
    not the customer's business.
    """

    #: PC3 and its share of GMV, net of VAT (`services/orders/order_pnl`,
    #: selected in SQL beside the row). Null when the order is not in the P&L:
    #: still in flight, or cancelled/refunded without a charge.
    pnl: OrderPnlBrief | None = None


class OrderEconomicsResponse(BaseModel):
    """
    What the shop kept on one order, for the admin who has to decide whether the
    order was worth taking.

    Admin-only and deliberately its own response rather than fields on
    `OrderResponse`: what a courier cost us and what a processor keeps are not
    the customer's business, and the separation is what keeps that a property of
    the type rather than a rule somebody has to remember — the same reasoning
    that keeps `OrderDeliveryResponse` out of the customer's payload.
    """

    #: What the customer paid, fees included.
    charged: float
    #: What they paid for goods — `charged` less delivery and every `order_surcharges` fee.
    items_value: float
    #: What the courier cost, where one was booked and has told us. Null on a
    #: third-party zone: nobody invoices us per order there, which is a real
    #: "we do not know" rather than a zero.
    courier_cost: float | None
    #: What the marketplace took on an aggregator order — its cost of sale, in
    #: place of the courier cost it never has. Null on a website or counter
    #: order, and on an aggregator channel whose rate is not configured yet.
    aggregator_fee: float | None
    processing_fee: float
    #: Whether `processing_fee` is the gateway's published rate or its invoice.
    #: Stripe's real figure lives on the balance transaction and does not exist
    #: until the charge settles.
    processing_fee_is_estimated: bool
    refunded: float
    #: What could still be handed back on a card order — the goods not yet
    #: refunded (`payment_service.refundable_amount`). It is what the admin refund
    #: dialog caps its amount against, so the client never has to mirror the
    #: server's refund arithmetic. Zero once everything refundable has gone back,
    #: and on cash/aggregator orders that this path cannot refund.
    refundable_remaining: float
    #: The marketplace's cancellation / customer-compensation charge on an
    #: aggregator order. Null on website/counter orders and where none was charged.
    cancellation_fee: float | None
    net: float
    #: Net as a share of everything the customer handed over, and of the goods
    #: alone. Null when the base is zero — a full-discount order has no
    #: percentage, and 0 would read as "we kept none of it".
    margin_on_charged: float | None
    margin_on_items: float | None

    #: The goods at menu price, before discount, and net as a share of it.
    #: The denominator is held still on purpose: measuring against what was
    #: actually charged would hide a discounted order's losses inside a smaller
    #: base. Null when there were no goods.
    items_before_discount: float
    cost_cover: float | None
    #: Whether the order cleared `direct_cost_threshold`. **Three-valued**:
    #: null means the answer is unknowable — an aggregator whose commission
    #: rate nobody has configured yet — and must not be rendered as a failure.
    covers_direct_cost: bool | None
    #: The bar `covers_direct_cost` was judged against, sent so the console
    #: labels its own column rather than hard-coding a number that would then
    #: exist in two places.
    direct_cost_threshold: float


class OrderRefundResponse(BaseModel):
    """The outcome of one admin refund: the order, and where the money stands.

    Defined below `OrderResponse` because it embeds it — the module reads
    top-to-bottom and the name has to exist by the time this class is built.
    """

    order: OrderResponse
    #: What this refund handed back, as the gateway acknowledged it. `float` like
    #: `OrderEconomicsResponse`'s money — the figures are computed and quantised
    #: server-side (canon rule 10) and only transported here.
    refunded_now: float
    #: The order's cumulative refunded total after this refund.
    refunded_amount: float
    #: What is still refundable afterwards — zero on a now-fully-refunded order.
    refundable_remaining: float
    #: Whether this refund unwound everything refundable, in which case the order
    #: has been moved from delivered to cancelled.
    fully_refunded: bool


# ── Admin order-details enrichment (admin-only, off the shared OrderResponse) ──
class OrderBranchSummary(BaseModel):
    """The branch an order was fulfilled from, for the admin order-details page."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    reference: str
    type: str | None = None
    address: str | None = None
    city: str | None = None
    phone: str | None = None


class OrderTimelineEntry(BaseModel):
    """One step on the unified admin order timeline.

    `origin` distinguishes MM's own lifecycle (`mm` — from `order_status_events`,
    with who/where/note) from the marketplace's verbatim trace (`marketplace` —
    from `aggregator_order_status_event`, the words the aggregator used). Both are
    merged and sorted by `at` so the admin sees one story. Marketplace steps carry
    a `sequence` tiebreaker for equal timestamps and no actor.
    """

    origin: str
    status: str
    at: datetime | None = None
    source: str | None = None
    actor_label: str | None = None
    note: str | None = None
    sequence: int | None = None


class OrderTenderView(BaseModel):
    """One tender recorded against an order (a row of `order_payments`), resolved
    to its method's type and name for display.

    An order paid part cash, part card has two of these — the split the scalar
    `Order.payment_method` ("mixed") collapses. Admin-only, so the per-tender
    ledger stays off the customer-facing `OrderResponse`."""

    method_type: str
    method_name: str
    amount: Decimal
    tendered: Decimal
    change_given: Decimal
    is_refund: bool = False
    recorded_at: datetime | None = None


class OrderAdminDetails(BaseModel):
    """The admin-only enrichment for the order-details page: the branch, the
    marketplace payment type, the internal note, the per-tender payment
    breakdown, and the unified status timeline. Kept off the customer-facing
    `OrderResponse` so widening it never leaks admin context."""

    branch: OrderBranchSummary | None = None
    aggregator_payment_type: str | None = None
    #: The customer is on the marketplace's loyalty subscription (Talabat Pro).
    #: Null where the channel doesn't say.
    aggregator_customer_is_member: bool | None = None
    admin_notes: str | None = None
    #: Every tender on the order, resolved to method type + name. Empty for an
    #: online/aggregator order settled through the gateway (those have no
    #: `order_payments` rows); one or more for a counter sale, and two when the
    #: cashier split it across cash and card.
    tenders: list[OrderTenderView] = []
    timeline: list[OrderTimelineEntry]
    #: Local-first counter sale bookkeeping (null/empty for every other order):
    #: the ticket number the register printed, how the server's re-price
    #: compared (`verified` | `mismatch` | `unverified`), and the ingest flags.
    display_number: str | None = None
    pricing_status: str | None = None
    ingest_flags: list[str] = []
    ingested_late: bool = False
    #: A marketplace order cancelled after its rider collected it: the return
    #: PIN and whether the box has been received back. Null otherwise.
    marketplace_return: MarketplaceReturnInfo | None = None
