from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import (
    Base,
    TimestampMixin,
    UUIDMixin,
    business_date_format,
    status_vocabulary,
)
from .pos_order import (
    OrderItemStatusEnum,
    OrderSourceEnum,
    OrderTypeEnum,
    PosOrderStatusEnum,
)

if TYPE_CHECKING:
    from .branch import Branch
    from .legal_entity import LegalEntity
    from .marketplace_return import MarketplaceReturn
    from .order_delivery import OrderDelivery
    from .order_driver import OrderDriver
    from .order_receiver import OrderReceiver
    from .order_status_event import OrderStatusEvent
    from .payment_transaction import PaymentTransaction
    from .pos_order import (
        OrderCharge,
        OrderDiscount,
        OrderPayment,
        OrderTax,
    )
    from .user import User


class OrderStatusEnum(str, enum.Enum):
    CREATED = "created"
    CONFIRMED = "confirmed"
    #: The shop has been told to make it: it is on the register, the ticket has
    #: printed, and — on a zone we dispatch ourselves — the courier is booked.
    #:
    #: Confirmation and this are the same instant for a third-party zone, a
    #: pickup and an un-batched courier, and hours apart for a batched one,
    #: which is the whole reason it is a status rather than a synonym for
    #: `confirmed`. Before it existed the register heard about every order the
    #: moment the money landed, and "has the shop been told" was a question you
    #: answered by reading `pos_status` — a column about acceptance, on a
    #: different axis, that says nothing about orders no register ever saw.
    ARRIVED_AT_POS = "arrived_at_pos"
    PACKED = "packed"
    #: The parcel has left the kitchen. On an integrated zone this is set by the
    #: courier's own PICKED_UP webhook rather than by hand, so it means the
    #: driver is holding the box, not that someone remembered to click.
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED = "delivered"
    #: A rider reached the door and could not hand the parcel over. A status of
    #: its own rather than a note on the delivery row, because until it was one
    #: the order still read `out_for_delivery` — the screen said the cake was
    #: coming while the courier record said nobody had taken it, and only the
    #: second of those was true. Not terminal: the order is paid for and still
    #: ours to deliver, so it can be re-dispatched out of here.
    UNDELIVERED = "undelivered"
    CANCELLED = "cancelled"
    PAYMENT_FAILED = "payment_failed"
    REFUNDED = "refunded"
    DISPUTED = "disputed"


class DeliveryMethodEnum(str, enum.Enum):
    DELIVERY = "delivery"
    PICKUP = "pickup"


class Order(Base, UUIDMixin, TimestampMixin):
    __tablename__ = "orders"
    __table_args__ = (
        # Two terminals can read the same `max(check_number)` and both take it.
        # Partial because the column is NULL for every website order that never
        # reached a register.
        Index(
            "uq_orders_branch_business_date_check_number",
            "branch_id",
            "business_date",
            "check_number",
            unique=True,
            postgresql_where=text(
                "check_number IS NOT NULL "
                "AND branch_id IS NOT NULL "
                "AND business_date IS NOT NULL"
            ),
        ),
        # Migration 099: a typo'd pos_status vanishes from every WHERE clause
        # that feeds a register; the CHECK makes it an error instead.
        status_vocabulary("orders", "pos_status", PosOrderStatusEnum, nullable=True),
        # Migration 149: `order_type` collapsed to `pickup`/`delivery` when the
        # register dropped its order-type choice. The CHECK (nullable — pure web
        # orders carry NULL until a register attaches them) makes a retired
        # `dine_in`/`drive_thru` an error instead of a silent stray value.
        status_vocabulary("orders", "order_type", OrderTypeEnum, nullable=True),
        # Migration 100: check numbers, tills and Z-reports join on this string.
        business_date_format("orders"),
        # Migration 199: an aggregator order's marketplace ref is unique per DAY per
        # channel, not for all time — Noon reuses its short code ("6227") daily. The
        # business_date keeps a new day's 6227 from colliding with an old one while
        # still forbidding two of the same code on the same day.
        Index(
            "uq_orders_agg_channel_ref_business_date",
            "source",
            "aggregator_channel",
            "external_reference",
            "business_date",
            unique=True,
            postgresql_where=text("(source)::text = 'aggregator'::text"),
        ),
        # Migration 214: the storefront mints one `client_request_id` per checkout
        # attempt and replays it when a `POST /orders` times out, so a create that
        # actually succeeded is adopted rather than placed twice (F-WEB-5). The
        # partial unique index is what makes the second write of the same id a
        # caught conflict instead of a duplicate order; partial because every
        # counter and aggregator order carries NULL here and many NULLs must
        # coexist.
        Index(
            "uq_orders_client_request_id",
            "client_request_id",
            unique=True,
            postgresql_where=text("client_request_id IS NOT NULL"),
        ),
        # Migration 284: a local-first counter sale's printed ticket number
        # (`T1-0042`) is unique per branch per trading day. Partial, because
        # every order rung up server-side (old builds, the website, the
        # marketplaces) carries NULL.
        Index(
            "uq_orders_branch_business_date_display_number",
            "branch_id",
            "business_date",
            "display_number",
            unique=True,
            postgresql_where=text("display_number IS NOT NULL"),
        ),
        # Migration 284: how a synced counter sale's totals compared with the
        # server's re-price. NULL for every order not ingested from a device.
        CheckConstraint(
            "pricing_status IS NULL OR pricing_status IN "
            "('verified', 'mismatch', 'unverified')",
            name="ck_orders_pricing_status_allowed",
        ),
        # Migration 294: the channel column every report, gate and filter keys
        # on. Unconstrained until then (migration 132 said so); a typo'd source
        # silently fell out of every channel's figures.
        status_vocabulary("orders", "source", OrderSourceEnum),
        # Migration 340: a loyalty reward and a promo code never share an order.
        CheckConstraint(
            "loyalty_discount_amount = 0 OR promo_code_used IS NULL",
            name="ck_orders_loyalty_not_with_promo",
        ),
        Index(
            "ix_orders_loyalty_reward",
            "created_at",
            postgresql_where=text("loyalty_discount_amount > 0"),
        ),
        # Migration 294: every date-bucketed report reads this (see the column).
        Index("ix_orders_reporting_at", "reporting_at"),
        # Migration 335: an employee code's monthly usage count.
        Index(
            "ix_orders_employee_code_user",
            "employee_code_user_id",
            "business_date",
            postgresql_where=text("employee_code_user_id IS NOT NULL"),
        ),
    )

    #: `reporting_at` is computed by Postgres and changes whenever `source`,
    #: `delivered_at` or `promised_at` does. Without RETURNING on UPDATE the ORM
    #: expires it after every flush, and the next read is a lazy load — which
    #: raises MissingGreenlet under asyncpg. Eager defaults fetch it back in
    #: the same statement instead.
    __mapper_args__ = {"eager_defaults": True}

    #: 40 since migration 284 (was 30): a local-first counter sale is
    #: `POS-{ref≤10}-{YYYY-MM-DD}-{display_number}`, e.g.
    #: `POS-K001-2026-09-23-T1-0042`.
    order_number: Mapped[str] = mapped_column(
        String(40), unique=True, nullable=False, index=True
    )
    #: The storefront's idempotency key for the checkout attempt that created this
    #: order — a UUID minted client-side, stable across retries of the same
    #: attempt. NULL on everything that did not come through `POST /orders` with
    #: one: counter sales, aggregator orders, and any storefront client from
    #: before this shipped. See the partial unique index above and
    #: `order_service.create_order`.
    client_request_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    #: The language the customer was reading when they placed it — `en` or `ar`.
    #:
    #: A property of the order, not of the customer: a guest has no account to
    #: hang a preference on, and the useful question is not "what does this
    #: person prefer" but "what were they reading when they placed this". Every
    #: email about the order is written in it.
    locale: Mapped[str] = mapped_column(
        String(5), nullable=False, server_default="en", default="en"
    )
    delivery_method: Mapped[DeliveryMethodEnum] = mapped_column(
        Enum(
            DeliveryMethodEnum,
            name="deliverymethodenum",
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
    )
    delivery_fee: Mapped[Any] = mapped_column(Numeric(10, 2), nullable=False, default=0)
    #: The small-basket surcharge, charged on delivery orders whose goods come to
    #: no more than `delivery_settings.low_order_threshold`.
    #:
    #: Its own column rather than folded into `delivery_fee`, because the two are
    #: reconciled against different things: the delivery fee is set against what
    #: a courier charges us for that run, and mixing a service charge into it
    #: would make every freight-margin report wrong by fifteen dirhams on exactly
    #: the orders where the margin is tightest.
    low_order_fee: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=0, server_default="0"
    )
    subtotal: Mapped[Any] = mapped_column(Numeric(10, 2), nullable=False)
    discount_amount: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=0
    )
    total: Mapped[Any] = mapped_column(Numeric(10, 2), nullable=False)

    # ── What the order costs us before the cake is even counted ──────────────
    #
    # Both are **stored**, and that is the whole point of them. They were
    # computed on the fly by `order_economics` every time somebody opened an
    # order, which is fine for one screen and useless for a profit-and-loss:
    # there was no column to sum, no way to ask "what did Talabat take from us
    # last month", and no record at all of what the rate *was* on the day, so a
    # renegotiated contract silently rewrote the margin on every historic order.
    #
    # Written once by `order_fees.stamp` at the moment the total is final and
    # left alone afterwards. `order_economics` prefers them to its own
    # arithmetic and only falls back to computing when they are null.
    #
    # **Null means "we do not know" and zero means "nothing was charged"**, and
    # the two are not interchangeable: null is an aggregator order whose statement
    # has not been scraped yet, and it makes the order's net null rather than
    # flattering it. Zero is a cash order at the counter, where no processor was
    # involved.

    #: The marketplace's cut, VAT included, on an aggregator order — scraped from
    #: the channel's own settlement statement, the source of truth. Null on
    #: everything the website takes directly (there is no marketplace) and on an
    #: aggregator order whose statement has not been scraped yet (some channels,
    #: e.g. Careem, settle monthly).
    aggregator_fee: Mapped[Any | None] = mapped_column(Numeric(10, 2), nullable=True)

    #: What taking the money cost, VAT included — the card processor's fee on a
    #: website order, the marketplace's payment fee on an aggregator one.
    #:
    #: Deliberately one column for both. They are the same idea billed by
    #: different people, they net off the same order the same way, and the admin
    #: has always shown them on one line called "Payment processing". Two
    #: columns would mean every reader remembering to add them up, and one of
    #: them eventually not.
    payment_fee: Mapped[Any | None] = mapped_column(Numeric(10, 2), nullable=True)

    #: What the marketplace charged for a cancellation on an aggregator order —
    #: Noon's "cancellation fee", Talabat's "customer compensation". A fee the
    #: shop bears that is neither commission nor payment processing, kept on its
    #: own column so it nets the order correctly and the admin can show it apart
    #: from the marketplace's cut. Null on website orders and on any aggregator
    #: order the marketplace did not charge one (null ≠ zero, as above).
    cancellation_fee: Mapped[Any | None] = mapped_column(Numeric(10, 2), nullable=True)

    #: What the marketplace settled on a CANCELLED aggregator order, signed:
    #: positive when it paid the shop anyway (Talabat's 30% compensation on an
    #: order cancelled in transit, a Keeta customer-service cancellation), negative
    #: when it charged the shop (a refund after delivery that kept the
    #: commission). Set by `aggregator promote` from the marketplace's billed or
    #: settled net, null until that is known and on every order that stands. The
    #: P&L reads it: positive is "marketplace compensation" income, negative is
    #: the cancellation charge.
    marketplace_cancellation_net: Mapped[Any | None] = mapped_column(
        Numeric(10, 2), nullable=True
    )
    #: True while `marketplace_cancellation_net` is the marketplace's PROVISIONAL
    #: figure (Keeta's order-level earnings on a customer-service cancellation)
    #: rather than what its bill settled. The P&L counts such an order as still
    #: waiting on a fee; promote clears it once the bill lands.
    marketplace_cancellation_provisional: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    #: A merchant-funded promotion the marketplace billed back to the shop —
    #: Keeta's "Promotion funded by merchant" (`feeDtl.merchantFee.activityFee`).
    #: A real cost that is neither commission nor payment processing, kept on its
    #: own column so it nets the order correctly and shows apart from the
    #: marketplace's cut. Scraped onto `aggregator_order.marketing_fee` and copied
    #: here by `order_fees.stamp`. Null on own-channel orders and on any aggregator
    #: order without one (null ≠ zero, as above).
    marketing_fee: Mapped[Any | None] = mapped_column(Numeric(10, 2), nullable=True)

    #: How much of `total` has been sent back to the card.
    #:
    #: Not a boolean, because a partial refund is the normal case: the shop
    #: refunds what the customer bought and keeps the fees, since the van was
    #: booked and often already drove. It is also the guard against refunding
    #: twice — the one failure in this area that costs real money — so it is
    #: written in the same transaction as the gateway call that caused it.
    refunded_amount: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=0, server_default="0"
    )
    #: When the first refund was *issued*, which is not when it landed. Card
    #: refunds sit `pending` at the processor for days.
    refunded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[OrderStatusEnum] = mapped_column(
        Enum(
            OrderStatusEnum,
            name="orderstatusenum",
            create_type=False,
            values_callable=lambda obj: [e.value for e in obj],
        ),
        nullable=False,
        default=OrderStatusEnum.CREATED,
        index=True,
    )
    promo_code_used: Mapped[str | None] = mapped_column(String(50), nullable=True)
    #: When this order handed its promo redemption back to the campaign.
    #:
    #: `_persist_order` increments `promo_codes.current_uses` when a website order
    #: is written; `order_lifecycle._consequences` decrements it again when the
    #: order is cancelled, so an abandoned or cancelled order stops holding one of
    #: a capped campaign's redemptions. This is the first-arrival guard for that
    #: release: it is stamped the first time the order reaches `cancelled`, and a
    #: later re-cancellation (cancel → recover → cancel) finds it set and does not
    #: release the same use twice. Null on everything that has not released one —
    #: every live order, and every order that never carried a code.
    promo_released_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: How much of `discount_amount` is the loyalty reward. It is inside that
    #: column, not beside it, so everything that already reads the discount —
    #: VAT, refunds, P&L — is right without knowing the reward exists. All of
    #: it or none of it: a reward never shares an order with a promo code
    #: (`ck_orders_loyalty_not_with_promo`).
    loyalty_discount_amount: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=0, server_default="0"
    )
    #: What that reward cost in orders on the day it was given, so changing the
    #: terms later does not re-count it. Null where no reward was used.
    loyalty_orders_required: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shipping_address_snapshot: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    #: What the customer chose: `card` or `cod` (`PaymentMethodEnum`).
    #:
    #: Not who processed it. Every card order written before gateways were split
    #: out holds `stripe` here, which is why the enum still accepts it — but the
    #: two questions are different ones and this column only answers the first.
    payment_method: Mapped[str | None] = mapped_column(String(50), nullable=True)
    #: Who processed it: `stripe`, `ziina`, or `cod` for money taken at the
    #: counter. Chosen by `payment_gateway_router` at session creation, from the
    #: `payment_gateways` table — never by the checkout page.
    payment_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: The gateway handle for the *current* attempt: a session while the customer
    #: is paying, the confirmed payment once they have. `payment_transactions`
    #: is the full history; this is the shortcut every existing reader already
    #: uses, kept in step with the latest row.
    payment_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: A **fraction**: `0.0500` is 5%. Multiply by it directly.
    #:
    #: The codebase holds two conventions for the same idea, in columns that
    #: look alike and are four characters apart in the reader's eye:
    #:
    #:     *_rate     — a fraction.   orders.vat_rate = 0.05, taxes.rate
    #:     *_percent  — a percentage. payment_gateways.fee_percent = 2.9
    #:
    #: Both are defensible in isolation — a tax rate is a multiplier, a
    #: processor's fee is quoted in the contract as "2.9%" — and both are now
    #: written into thousands of rows, so unifying them is a migration plus a
    #: recalculation of historic economics rather than an edit. The convention
    #: is therefore the *suffix*, and it is load-bearing: reading one of these
    #: as the other is a 20x error in either direction, silently. Anything
    #: named `_percent` gets a `/ 100`; anything named `_rate` does not.
    vat_rate: Mapped[Any] = mapped_column(
        Numeric(5, 4), nullable=False, default=Decimal("0.0500")
    )
    vat_amount: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00")
    )
    total_excl_vat: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("0.00")
    )
    #: The legal entity (trade licence) this order was issued under, frozen at
    #: creation from the (branch, channel) tax config — because a branch can trade
    #: under more than one licence per channel (Barsha's counter is a different,
    #: non-VAT-registered entity from its website/aggregator sales). The receipt's
    #: brand/TRN/title/logo, and the VAT-by-entity report, all read through this.
    #: The frozen VAT numbers stay on `vat_rate`/`vat_amount`/`order_taxes`.
    legal_entity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("legal_entities.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    #: Whether this order is currently holding stock it drew down from the shelf, so
    #: a cancellation returns exactly what was taken and no more. Set true by the
    #: draw paths (website checkout, and the aggregator promote / GrubOps ingest
    #: `_decrement_stock`); `order_lifecycle._move_stock` returns early on a restore
    #: when this is false, so an aggregator order promoted OUTSIDE the stock window
    #: (a weeks-old backfill filed for linkage only, which never drew) cannot restock
    #: inventory it never took. Only website and aggregator orders ever draw; a
    #: counter sale depletes recipe ingredients at close, not this.
    stock_drawn: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    admin_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Whoever else's number this order is also known by — an aggregator's or a
    #: marketplace's own reference. Free text and not a foreign key to anything:
    #: it is a string somebody else owns, and its only job is to be printed on
    #: the ticket and read back to them over a phone. Null on everything the
    #: website takes directly, which today is everything.
    external_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)

    #: For an aggregator order, the customer-facing channel name (`Talabat`,
    #: `Noon`, `Careem`, `Deliveroo`, `Keeta 2.0`). Null on everything else. The
    #: admin channel tab, the reports and the receipt read it to say which
    #: aggregator this was rather than a bare "aggregator".
    aggregator_channel: Mapped[str | None] = mapped_column(String(40), nullable=True)

    #: For an aggregator order, the delivery charge the marketplace showed *the
    #: customer* — theirs, not ours. Deliberately kept out of `delivery_fee`
    #: (which feeds sales and freight-margin reports) because MM neither sets nor
    #: collects it and it is not part of the order `total` (the aggregator's
    #: `totalPrice` excludes it). Recorded only so the receipt/print can show
    #: what the customer paid to have it brought. Null on everything else.
    aggregator_delivery_fee: Mapped[Any | None] = mapped_column(
        Numeric(10, 2), nullable=True
    )

    #: How the customer paid the marketplace: `prepaid` (card — the marketplace
    #: took it) or `postpaid` (cash on delivery). Read from GrubOps'
    #: `orderHeader.paymentStatus` at ingest. Null on everything that is not an
    #: aggregator order, and on aggregator orders taken before this was captured.
    #:
    #: Distinct from `payment_method`. `payment_method` now carries the customer's
    #: actual tender — `card` for a prepaid marketplace order (the default) and
    #: `cod` for a `postpaid` one — for the console and reports to read true; MM
    #: still never touched the card, so that label is reporting, not a refund route.
    #: Records whether a card was involved (`prepaid`) or the customer paid cash
    #: (`postpaid`). Once fed the modelled cash-exempt payment-fee rule; now that
    #: payment fees are scraped from the marketplace statement it is unused by the
    #: fee logic and kept as descriptive order metadata.
    aggregator_payment_type: Mapped[str | None] = mapped_column(
        String(12), nullable=True
    )

    #: Whether this aggregator order's customer is a loyalty/subscription member
    #: — Careem Plus, Talabat Pro/VIP. Once an input to the modelled member-fee
    #: rule; now that fees are scraped from the marketplace's own statement it is
    #: unused by the fee logic and kept as descriptive order metadata. GrubOps
    #: sends no signal for it. Talabat's export does ("Is Subscription Order"),
    #: which promotion copies from `aggregator_order.customer_is_member`, so it is
    #: set on Talabat orders and null on the other channels.
    aggregator_customer_is_member: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True
    )

    #: The short, driver-facing pickup code for an aggregator order — Talabat's
    #: "1445", Noon's four digits, or the GrubOps sequence where the marketplace
    #: has no short code of its own. Distinct from `external_reference` (the long
    #: marketplace order id): this is what the register prints and the driver
    #: reads. Null on everything else. Derived once at ingest.
    aggregator_display_code: Mapped[str | None] = mapped_column(
        String(32), nullable=True
    )

    #: The aggregator's own rider, as GrubOps reports it on `orderDelivery`. MM
    #: books no courier for an aggregator order (`channels.policy_for` says so)
    #: and has no `OrderDriver` row for it, so these carry the little the
    #: marketplace surfaces — a name and a mobile — for the packed screen to show
    #: alongside the channel logo. Both null until GrubOps assigns a rider, and
    #: they stay null where the payload says "UNKNOWN"; refreshed each ingest tick.
    #: There is no live driver GPS in the GrubOps payload, so no distance-from-
    #: branch is derivable for an aggregator order — unlike an MM courier.
    aggregator_driver_name: Mapped[str | None] = mapped_column(
        String(120), nullable=True
    )
    aggregator_driver_phone: Mapped[str | None] = mapped_column(
        String(30), nullable=True
    )
    #: GrubOps's own delivery-job status verbatim (`DRIVER_ASSIGNED`,
    #: `DELIVERY_JOB_STARTED`, `DELIVERY_JOB_COMPLETED`, …). A provider word, kept
    #: unconstrained by design (canon rule 6) — shown as-is, not mapped onto our
    #: lifecycle. Null on non-aggregator orders.
    aggregator_driver_status: Mapped[str | None] = mapped_column(
        String(40), nullable=True
    )
    #: Why GrubOps cancelled an aggregator order, as its own reason code
    #: (`TOO_BUSY`, `ITEM_OUT_OF_STOCK`, …), captured verbatim when the ingest
    #: mirrors a `OrderCanceled`/`OrderRejected`/`OrderFailed` in from GrubOps. A
    #: provider word, kept unconstrained by design (canon rule 6) — humanised for
    #: display, not mapped onto anything. Null on a website/counter cancellation
    #: (whose reason, when there is one, is the register's `void_reason_id`) and on
    #: every order that was not cancelled by the marketplace.
    aggregator_cancel_reason: Mapped[str | None] = mapped_column(
        String(60), nullable=True
    )

    #: When the checkout told this customer their order would arrive.
    #:
    #: A record of what was said, not a calculation to repeat. Everything else
    #: about fulfilment gets sharper as the order moves and is derived fresh each
    #: time it is read; this one is fixed the moment somebody is shown it, which
    #: is why it is a column rather than a function.
    #:
    #: Null for an order placed before this existed, and for one placed with no
    #: pin to read a zone off. `fulfilment_service` falls back to deriving an
    #: estimate for those, which is what it used to do for all of them.
    promised_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: `time` or `day` — see `delivery_service.DeliveryEstimate.precision`.
    promised_precision: Mapped[str | None] = mapped_column(String(8), nullable=True)

    #: When the order last reached `delivered`. Stamped by
    #: `order_lifecycle.transition()` for every channel, on every arrival (an
    #: admin can recover an undelivered or cancelled order back to delivered).
    #:
    #: The status trail (`order_status_events`) is otherwise the one record of
    #: when a status was reached — `order_deliveries.delivered_at` was removed
    #: for exactly that reason. This column exists because `reporting_at` below
    #: needs it, and a generated column cannot read another table.
    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The moment every date-bucketed report (dashboard, P&L, orders list,
    #: analytics) files this order under. For every channel but one it is
    #: `created_at`. A **custom** order is taken days before it is made, and the
    #: shop books it on the day it is handed over: its delivered date, else the
    #: delivery date it was promised, else when it was taken.
    #:
    #: Generated by Postgres (migration 294) so the rule lives in one place and
    #: is indexable; never written by the ORM.
    reporting_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        Computed(
            "CASE WHEN source = 'custom' "
            "THEN COALESCE(delivered_at, promised_at, created_at) "
            "ELSE created_at END",
            persisted=True,
        ),
    )

    #: When this order is due to reach the register — the moment it becomes
    #: `arrived_at_pos`. Stamped at confirmation, once, from the answer the zone
    #: gives:
    #:
    #:   * **batched courier** — the close of the run it has joined. The whole
    #:     point of the status: the shop is told when the van is booked, not
    #:     when the money landed.
    #:   * **anything else** — now, or the branch's next opening if the shop is
    #:     shut. An order placed at 03:00 used to land on a dark counter and
    #:     ring at nobody until morning.
    #:
    #: Read by the arrival sweep and nothing else. It is not cleared on arrival:
    #: a stamp that survives is what lets somebody ask, of an order that went
    #: out late, when the system said the kitchen should have started.
    arrives_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    # ─── POS fields ───────────────────────────────────────────────────────────
    # Null for storefront orders. `status` above keeps the e-commerce lifecycle;
    # `pos_status` models the counter lifecycle, which is a different shape.
    is_pos: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false", index=True
    )
    #: The kitchen that made it. Required, and stamped with the row rather than
    #: onto it afterwards: an order nobody is making prints nowhere and reaches
    #: no register, so it is not a state worth being able to represent.
    #: `order_service.resolve_branch` decides it — the zone's own kitchen, then
    #: the configured pickup branch, then any active branch at all.
    branch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("branches.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    table_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tables.id", ondelete="SET NULL"), nullable=True
    )
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="SET NULL"), nullable=True
    )
    till_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("tills.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    order_type: Mapped[str | None] = mapped_column(
        String(20), nullable=True, index=True
    )
    #: Which channel rang this up — `online` or `cashier`. Not nullable: null
    #: used to mean "a storefront order from before this column existed", which
    #: made every reader carry a footnote. Backfilled by `061`.
    source: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    pos_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True, index=True
    )
    delivery_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    business_date: Mapped[str | None] = mapped_column(
        String(10), nullable=True, index=True
    )
    # Per-branch, per-day counter shown to the customer ("Order 42").
    check_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    guests: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    kitchen_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Sales-consumption revision (F-INV-10). The inventory source event's
    #: idempotency key carries this; a post-close billable-line edit bumps it
    #: (`source_event_service.bump_inventory_revision`) so the movement can be
    #: reversed and re-posted instead of short-circuiting on the stale event.
    inventory_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )

    creator_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    closer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    driver_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Walk-in customers are not registered users, so the POS captures them inline.
    customer_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    #: The customer's number, stored one way whoever sends it: E.164
    #: ("+971501234567"), normalised through `app.core.phone.describe_phone` on
    #: every write path (checkout, register, aggregator ingest). 30 holds E.164
    #: with room to spare — the *access code* is a separate column below, not part
    #: of the number, so the phone keeps its plain shape.
    customer_phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    #: The ISO region the number belongs to ("AE"), for readability — the dial
    #: code is already inside the E.164. Null when the number could not be parsed.
    customer_phone_country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    #: "mobile" | "landline" | "toll_free" | "other", as libphonenumber classifies
    #: it — so the counter can tell a home line ("04…") from a mobile ("05…") at a
    #: glance. Null when the number could not be parsed.
    customer_phone_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: A code to enter after dialling `customer_phone` to be put through to the
    #: customer. Deliveroo works this way — its number is a shared line and the
    #: code is per-order — so the two are stored apart (the phone keeps its plain
    #: constraints) and joined only for display. Null wherever a number reaches
    #: the customer directly, which is every channel but Deliveroo today.
    customer_phone_access_code: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )

    charges_amount: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    rounding_amount: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    tips_amount: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )

    opened_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    voided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    void_reason_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reasons.id", ondelete="SET NULL"), nullable=True
    )
    # Set on the child when a check is split or joined, so both halves stay traceable.
    original_order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="SET NULL"), nullable=True
    )
    #: The coupon-mode promotion the cashier tapped at the till. Kept while it
    #: is selected even when the check stops qualifying (it then simply isn't
    #: applied, and re-applies once the check qualifies again) — see
    #: `promotion_rules.choose`. Null on every order without one.
    applied_coupon_promotion_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("promotions.id", ondelete="SET NULL"),
        nullable=True,
    )
    #: The staff member whose employee code the cashier entered for a coupon
    #: that requires one (`Promotion.requires_employee_code`). What the
    #: monthly limit counts and the discount is attributed to. Cleared with
    #: the coupon.
    employee_code_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    # ─── Local-first counter sales (migration 284) ────────────────────────────
    # A counter sale can be rung up, priced, paid and printed on the iPad and
    # synced afterwards (`counter_ingest_service`). These record what the
    # device printed and how the server's re-price compared. All NULL/default
    # on every order the server rang up itself.

    #: The number printed on the device's receipt and docket (`T1-0042`) — the
    #: till's ticket prefix plus its per-day sequence. Shown in place of
    #: `order_number` wherever set (`display_number ?? order_number`).
    display_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: `verified` (server re-price equals the receipt), `mismatch` (it did not;
    #: the invoiced figures were adopted and `pricing_audit` says how they
    #: differed) or `unverified` (the bundle the sale cites was unknown, so it
    #: was priced from current data). CHECK above.
    pricing_status: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: The server's own figures beside the device's, kept when they differed.
    pricing_audit: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    #: sha256 of the config bundle the device priced the sale against.
    config_bundle_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The instant the promotion schedules were read at (clamped to
    #: `[opened_at, closed_at]`).
    priced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When the sale reached the server.
    ingested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Fingerprint of the synced sale payload (see `CounterSaleRequest`): a
    #: retry with the same fingerprint is a replay, a different one a conflict.
    ingest_payload_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The sale synced after its till (or trading day) had already closed, so
    #: the till's frozen totals were restated.
    ingested_late: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    #: Non-fatal facts about the sync — `business_date_disagrees`,
    #: `inactive_product`, `modifier_rule`, `attestation_invalid`, … — kept on
    #: the order because the money had already moved and refusing was not an
    #: option. The Counter sync console lists them.
    ingest_flags: Mapped[list[str]] = mapped_column(
        ARRAY(String), nullable=False, server_default="{}", default=list
    )

    # Relationships
    user: Mapped[User | None] = relationship(
        "User", back_populates="orders", foreign_keys=[user_id]
    )
    #: The kitchen this order belongs to. Read for its trading hours, which is
    #: what decides whether a terminal may accept the order by itself.
    #:
    #: No `back_populates`: `Branch.orders` would be a collection nothing reads
    #: and everything would have to maintain. Lazy by default and deliberately
    #: so — an async lazy load raises `MissingGreenlet` rather than quietly
    #: issuing a query, which is the behaviour that makes a forgotten
    #: `selectinload` loud instead of slow. The one reader guards on
    #: `inspect(order).unloaded`.
    branch: Mapped[Branch] = relationship("Branch", viewonly=True)
    items: Mapped[list[OrderItem]] = relationship(
        "OrderItem", back_populates="order", cascade="all, delete-orphan"
    )
    #: The register's tender ledger. Lazy by default like everything else on
    #: this model: the four POS collections here were `lazy="selectin"` for a
    #: while, which meant four extra queries on every order fetched anywhere —
    #: including 2000-row console pages that read none of them — and an escape
    #: hatch of `noload()`s in `order_service` to switch it back off. Callers
    #: that serialise them (`pos_order_service.get_order`, the POS routes' load
    #: options) say `selectinload` explicitly, and a forgotten one is a loud
    #: `MissingGreenlet`, not a quiet N+1 — see `branch` above.
    payments: Mapped[list[OrderPayment]] = relationship(
        "OrderPayment", cascade="all, delete-orphan"
    )
    #: Every attempt to take money for this order online, one row per gateway
    #: session. Distinct from `payments` above, which is the register's tender
    #: ledger — cash in a till and a card on a gateway are not the same object
    #: and were never going to fit in one table.
    payment_transactions: Mapped[list[PaymentTransaction]] = relationship(
        "PaymentTransaction",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="PaymentTransaction.created_at",
    )
    order_charges: Mapped[list[OrderCharge]] = relationship(
        "OrderCharge", cascade="all, delete-orphan"
    )
    order_discounts: Mapped[list[OrderDiscount]] = relationship(
        "OrderDiscount", cascade="all, delete-orphan"
    )
    order_taxes: Mapped[list[OrderTax]] = relationship(
        "OrderTax", cascade="all, delete-orphan"
    )
    #: The trade licence this order was issued under. `selectin` so the receipt
    #: and admin read its brand/TRN/title/logo without an N+1.
    legal_entity: Mapped[LegalEntity | None] = relationship(
        "LegalEntity", lazy="selectin"
    )
    #: How this order reaches the customer, and what the courier charged us.
    #: Admin-facing only — never serialised into a storefront response.
    delivery: Mapped[OrderDelivery | None] = relationship(
        "OrderDelivery",
        back_populates="order",
        cascade="all, delete-orphan",
        uselist=False,
    )
    #: The gift recipient, when this order was placed for someone else. One row
    #: at most, cascade-deleted with the order. Their name and number are what
    #: the courier drop-off is built from (`address_format.delivery_contact`);
    #: the orderer's own contact — and the coupon identity — stays on
    #: `customer_*`. Null on an ordinary order.
    receiver: Mapped[OrderReceiver | None] = relationship(
        "OrderReceiver",
        back_populates="order",
        cascade="all, delete-orphan",
        uselist=False,
    )
    #: A marketplace order cancelled after its rider collected it, coming back to
    #: the shop: the return PIN the rider must be given, and whether the box has
    #: been taken back in (`aggregators.marketplace_returns`). One row at most;
    #: null on every order that is not such a return. Lazy — the register list
    #: and the admin details eager-load it where they read it.
    marketplace_return: Mapped[MarketplaceReturn | None] = relationship(
        "MarketplaceReturn",
        back_populates="order",
        cascade="all, delete-orphan",
        uselist=False,
    )
    #: Every driver who has held this order, oldest stint first. Exactly one of
    #: them has `is_active`, enforced by a unique constraint rather than by
    #: whoever remembered to check — see `order_driver`.
    #:
    #: Lazy by default. The register's order list and the admin card read the
    #: *current* driver off `delivery`, which carries a live copy of it; the
    #: ledger itself is wanted only where the history is, and a `selectinload`
    #: on every list would be a second query for a column nobody read.
    drivers: Mapped[list[OrderDriver]] = relationship(
        "OrderDriver",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderDriver.sequence",
    )
    #: Every status this order has reached, oldest first. Written by the
    #: listener in `order_status_event`, not by any caller here — see that
    #: module for why coverage has to be structural.
    #:
    #: Lazy by default: most reads of an `Order` do not want its history, and
    #: the two that do (the timeline and the admin's event list) ask for it.
    status_events: Mapped[list[OrderStatusEvent]] = relationship(
        "OrderStatusEvent",
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="OrderStatusEvent.at",
    )

    #: Walks `payments`, so the caller must have loaded it (`selectinload`) —
    #: on an unloaded async instance this raises `MissingGreenlet`, which is
    #: the loud failure the lazy default exists to give. A caller that cannot
    #: guarantee the load sums in SQL instead, like
    #: `noon_send_service.outstanding_balance`.
    @property
    def amount_paid(self) -> Decimal:
        return sum((p.signed_amount for p in self.payments), start=Decimal("0"))

    @property
    def balance_due(self) -> Decimal:
        return Decimal(str(self.total)) - self.amount_paid

    def __repr__(self) -> str:
        return f"<Order {self.order_number}>"


class OrderItem(Base, UUIDMixin, TimestampMixin):
    # `TimestampMixin` arrived with migration 101. Lines are edited in place —
    # voided, partly returned, re-priced by a recalculation — and nothing
    # recorded when. `created_at` is backfilled from `added_at` where the
    # register stamped one and from the parent order's `created_at` where it
    # did not; `added_at` stays, because "when the cashier added it to the
    # check" and "when the row was written" are different claims and the
    # receipts rely on the first.
    __tablename__ = "order_items"
    __table_args__ = (
        # Migration 099. NULL on storefront lines, same as the order's
        # pos_status.
        status_vocabulary("order_items", "status", OrderItemStatusEnum, nullable=True),
    )

    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("products.id", ondelete="SET NULL"),
        nullable=True,
    )
    # Snapshots at order time
    product_name: Mapped[str] = mapped_column(String(200), nullable=False)
    product_sku: Mapped[str] = mapped_column(String(100), nullable=False)
    product_translations: Mapped[Any | None] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Weight sold, for products priced per kilo. Quantity stays whole —
    #: a 0.4 kg line is still one line on the check.
    weight: Mapped[Any | None] = mapped_column(Numeric(10, 3), nullable=True)
    base_price: Mapped[Any] = mapped_column(Numeric(10, 2), nullable=False)
    options_price: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, server_default="0"
    )
    unit_price: Mapped[Any] = mapped_column(Numeric(10, 2), nullable=False)
    total_price: Mapped[Any] = mapped_column(Numeric(10, 2), nullable=False)
    selected_options_snapshot: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    #: What the customer asked to have written on this line, captured at order
    #: time like every other snapshot here.
    #:
    #: Deliberately not `kitchen_notes`. That field is typed by a cashier at the
    #: counter; this one is typed by the customer on the website. Sharing a
    #: column would put "no nuts" and "Happy birthday, Sara" in the same string
    #: with nothing to tell them apart — and both of them get printed.
    personalisation_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ─── POS fields ───────────────────────────────────────────────────────────
    status: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    returned_quantity: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    discount_amount: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    tax_amount: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    tax_exclusive_unit_price: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    tax_exclusive_total_price: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    # Set when the cashier keys the price (products with pricing_method="open").
    is_open_price: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    kitchen_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    kitchen_flow_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("kitchen_flows.id", ondelete="SET NULL"),
        nullable=True,
    )
    sent_to_kitchen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    added_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    creator_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    voided_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    voided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    void_reason_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reasons.id", ondelete="SET NULL"), nullable=True
    )

    # Relationships
    order: Mapped[Order] = relationship("Order", back_populates="items")

    @property
    def effective_quantity(self) -> int:
        """Quantity still counting toward the bill after any partial return."""
        return max(self.quantity - (self.returned_quantity or 0), 0)

    def __repr__(self) -> str:
        return f"<OrderItem {self.product_name} x{self.quantity}>"
