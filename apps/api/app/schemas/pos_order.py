"""Schemas for the POS order engine."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.courier import CourierBadge
from app.schemas.marketplace_return import MarketplaceReturnInfo
from app.schemas.pos.charges import percentage_is_fraction
from app.schemas.pos.legal_entity import OrderLegalEntity
from app.schemas.surcharge import SurchargeLine

OrderTypeLiteral = Literal["pickup", "delivery"]


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SelectedOption(BaseModel):
    modifier_option_id: UUID | None = None
    name: str
    sku: str | None = None
    price: Decimal = Decimal("0")
    quantity: int = 1


class OpenOrderRequest(BaseModel):
    branch_id: UUID
    #: The register no longer offers an order-type choice — a counter order is
    #: always `pickup`. Left on the request (defaulted) so a future programmatic
    #: caller could still open a `delivery` check.
    order_type: OrderTypeLiteral = "pickup"
    till_id: UUID | None = None
    device_id: UUID | None = None
    table_id: UUID | None = None
    guests: int = Field(1, ge=1, le=100)
    customer_id: UUID | None = None
    customer_name: str | None = Field(None, max_length=150)
    customer_phone: str | None = Field(None, max_length=30)
    notes: str | None = None
    #: The register opens counter checks only. It used to accept `online` here,
    #: which let a terminal mint a `source="online"` check — an order the close
    #: guard then treated as prepaid and settled for free, and that the
    #: counter-check guards let it re-price. A website or marketplace order
    #: becomes a POS check through an `attach_*` path, never this route.
    source: Literal["cashier"] = "cashier"
    #: Ahead orders — a cake wanted at 4pm tomorrow.
    due_at: datetime | None = None
    #: Which delivery zone the address falls in.


class AddItemRequest(BaseModel):
    product_id: UUID
    quantity: int = Field(1, ge=1, le=999)
    #: Only honoured for products whose pricing_method is "open".
    unit_price: Decimal | None = Field(None, ge=0)
    selected_options: list[SelectedOption] = Field(default_factory=list)
    kitchen_notes: str | None = None
    #: Required for a product priced per kilo; rejected for anything else.
    weight: Decimal | None = Field(None, gt=0, decimal_places=3)


class SplitOrderRequest(BaseModel):
    #: The lines to move onto the new check.
    item_ids: list[UUID] = Field(min_length=1)


class SplitOrderResponse(BaseModel):
    original: "PosOrderResponse"
    split: "PosOrderResponse"


class JoinOrderRequest(BaseModel):
    #: The check being absorbed; the one in the path survives.
    source_order_id: UUID


class ChangeTableRequest(BaseModel):
    #: Null lifts the check off the floor plan without closing it.
    table_id: UUID | None = None


class AssignDriverRequest(BaseModel):
    #: Null takes the order back off the driver, e.g. a shift change.
    driver_id: UUID | None = None


class ScheduleOrderRequest(BaseModel):
    #: When the customer wants it; null clears the schedule.
    due_at: datetime | None = None


class VoidItemRequest(BaseModel):
    reason_id: UUID | None = None


class ReturnItemRequest(BaseModel):
    quantity: int = Field(ge=1, le=999)
    reason_id: UUID | None = None


class ApplyDiscountRequest(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    is_percentage: bool = False
    value: Decimal = Field(gt=0)
    #: Only `open` is accepted; `coupon` and `promotion` are written by the
    #: promotion engine and refused here (kept in the type so a client sending
    #: one gets the explanatory 400, not a bare 422).
    source: Literal["open", "coupon", "promotion"] = "open"
    order_item_id: UUID | None = None
    reference_id: UUID | None = None


class ApplyCouponRequest(BaseModel):
    """`PUT /pos/orders/{id}/coupon` — the coupon-mode promotion to select.

    `employee_code` is required for an `employee` coupon and ignored for any
    other; it is trimmed and lowercased server-side."""

    promotion_id: UUID
    employee_code: str | None = Field(None, max_length=80)


class ApplyChargeRequest(BaseModel):
    charge_id: UUID | None = None
    name: str | None = Field(None, max_length=100)
    type: Literal["percentage", "fixed", "open"] = "fixed"
    value: Decimal = Field(Decimal("0"), ge=0)

    # A percentage is a fraction (0.10 = 10%); `value: 10` would be 1000% applied
    # as base*10 (F-POS-21). Same rule the managed `ChargeCreate`/`ChargeUpdate` use.
    _percentage_within_range = field_validator("value")(percentage_is_fraction)


class PaymentRequest(BaseModel):
    payment_method_id: UUID
    amount: Decimal = Field(gt=0)
    tendered: Decimal | None = Field(None, ge=0)
    tips: Decimal = Field(Decimal("0"), ge=0)
    till_id: UUID | None = None
    is_refund: bool = False
    reference: str | None = Field(None, max_length=120)


class VoidOrderRequest(BaseModel):
    reason_id: UUID | None = None


class OrderItemResponse(ORMModel):
    id: UUID
    product_id: UUID | None
    product_name: str
    product_sku: str
    quantity: int
    returned_quantity: int
    weight: Decimal | None = None
    base_price: Decimal
    options_price: Decimal
    unit_price: Decimal
    total_price: Decimal
    discount_amount: Decimal
    tax_amount: Decimal
    tax_exclusive_total_price: Decimal
    selected_options_snapshot: list = []
    status: str | None
    is_open_price: bool
    kitchen_notes: str | None
    #: What the customer asked to have written on this line. Distinct from
    #: `kitchen_notes`, which the cashier types — the register shows them apart
    #: because one is an instruction to the kitchen and the other is words
    #: somebody has to copy onto a card by hand, spelling included.
    personalisation_note: str | None = None
    kitchen_flow_id: UUID | None
    sent_to_kitchen_at: datetime | None
    added_at: datetime | None


class OrderPaymentResponse(ORMModel):
    id: UUID
    payment_method_id: UUID
    amount: Decimal
    tendered: Decimal
    tips: Decimal
    change_given: Decimal
    is_refund: bool
    reference: str | None
    recorded_at: datetime


class OrderChargeResponse(ORMModel):
    id: UUID
    charge_id: UUID | None
    name: str
    type: str
    value: Decimal
    amount: Decimal


class OrderDiscountResponse(ORMModel):
    id: UUID
    order_item_id: UUID | None
    source: str
    name: str
    #: What the discount came from: the `Promotion` for a `promotion` row (auto
    #: or coupon — so the till can tell which one produced a line discount);
    #: whatever the till sent for an open discount (usually null).
    reference_id: UUID | None = None
    is_percentage: bool
    value: Decimal
    amount: Decimal


class OrderTaxResponse(ORMModel):
    id: UUID
    tax_id: UUID | None
    name: str
    rate: Decimal
    taxable_amount: Decimal
    amount: Decimal


class PosOrderResponse(ORMModel):
    id: UUID
    order_number: str
    check_number: int | None
    #: The ticket number a local-first register printed (`T1-0042`), or null
    #: for every order the server numbered. Show `display_number ?? order_number`.
    display_number: str | None = None
    #: How a synced local-first counter sale compared with the server's
    #: re-price: `verified` | `mismatch` | `unverified`; null otherwise.
    pricing_status: str | None = None
    #: Set on the child of a split, and on a check that was joined into
    #: another, so a terminal can show where a check came from or went.
    original_order_id: UUID | None = None
    #: The coupon the cashier selected (`PUT /coupon`), or null. Selected is not
    #: the same as applied: an ineligible coupon stays selected while the check
    #: gets the auto promotion (if any) — the applied one is the `promotion`
    #: row in `order_discounts`.
    applied_coupon_promotion_id: UUID | None = None
    #: The staff member whose employee code an `employee` coupon was selected
    #: with, or null.
    employee_code_user_id: UUID | None = None
    branch_id: UUID | None
    table_id: UUID | None
    device_id: UUID | None
    till_id: UUID | None
    order_type: str | None
    source: str | None
    #: What the customer chose to pay with: `card` or `cod`. The website only
    #: offers `cod` on a store-pickup order (delivery is card-only), so an online
    #: `cod` order is always cash collected at the counter — the receipt flags it
    #: "CASH ON COLLECTION" so the cashier takes the money before handing the bag
    #: over. Mutated to the actual tender (`cash`, `card`, `mixed`) once a payment
    #: is rung at the register. Null on a historical order that carried none.
    payment_method: str | None = None
    pos_status: str | None
    #: The e-commerce lifecycle — `confirmed`, `packed`, `out_for_delivery`,
    #: `delivered`. `pos_status` beside it is the counter's own lifecycle, and
    #: the two are genuinely different shapes: a website order can be an open
    #: check on a register (`pos_status = active`) and still be sitting at
    #: `confirmed` with no courier booked.
    #:
    #: Carried because the register is where somebody decides the box is
    #: finished, and it cannot offer "mark packed" without knowing whether that
    #: has already happened.
    status: str | None = None
    delivery_status: str | None
    business_date: str | None
    guests: int
    customer_id: UUID | None = None
    customer_name: str | None
    customer_phone: str | None
    #: A code to enter after dialling to reach the customer (Deliveroo). Kept apart
    #: from the number; the register joins it for display / the driver slip.
    customer_phone_access_code: str | None = None
    notes: str | None
    kitchen_notes: str | None
    #: Whoever else's number this order is also known by, printed on the ticket
    #: when set. Null on everything the website takes directly.
    external_reference: str | None = None
    #: For an aggregator order, which app it arrived on — `Talabat`, `Noon`,
    #: `Careem`, `Deliveroo`, `Keeta 2.0`. Null otherwise. The register prints
    #: it and the board labels the order with it.
    aggregator_channel: str | None = None
    #: The delivery charge the marketplace showed the customer on an aggregator
    #: order — printed on the receipt as what they paid to have it brought, and
    #: never part of any MM total. Null on everything else.
    aggregator_delivery_fee: Decimal | None = None
    #: Who is carrying it, as a badge (code, name, logo) so the board and cards
    #: can show a logo at every stage — the dispatched courier for a website
    #: order, the marketplace for an aggregator one. Null on a counter sale.
    courier: CourierBadge | None = None
    #: Where a website order is going, flattened for the ticket. Null for a
    #: counter order, which has nowhere to go but the counter.
    delivery_address: str | None = None
    #: Who is carrying it — `lalamove`, `noon_send` or `third_party`. The live
    #: answer, so a third-party order an admin moved onto Lalamove reads as
    #: Lalamove here. Printed on the receipt because the person boxing the order
    #: has to know which driver to hand it to, and the counter has no other
    #: sight of the dispatch decision.
    delivery_provider: str | None = None
    #: The delivery polygon that priced the order, by name. A snapshot taken at
    #: checkout — the map is versioned and the zone may be redrawn tomorrow, so
    #: this is what the order was actually sold against.
    delivery_zone_name: str | None = None
    #: The seven-digit number a driver can read back down a phone. Null on a
    #: third-party zone that never meets an integrated courier.
    courier_reference: str | None = None
    #: Who is carrying it and how to reach them, once a courier has assigned
    #: somebody. Null until then, and null forever on a third-party zone where
    #: no integration reports a driver.
    #:
    #: On the register's payload — not just the admin's — because the counter is
    #: where somebody stands holding a box when a driver walks in, and "is this
    #: the right rider for this bag" is a question asked at the counter and
    #: nowhere else. It was answerable only on a laptop.
    driver_name: str | None = None
    driver_phone: str | None = None
    #: Which driver this is — 1 for the first, 2 for whoever took over from
    #: them. Zero until a courier matches anybody.
    #:
    #: The register keys its driver slip off this. A terminal keeps the number
    #: it last printed for an order and prints again when the server's is
    #: higher, which is what makes a reassignment reprint by construction rather
    #: than by anybody remembering to add a second trigger. A counter, not a
    #: timestamp: two terminals must not be able to read it differently, and it
    #: must never go backwards — a re-dispatch clears the driver but keeps this,
    #: precisely so the next driver's slip cannot look like one already printed.
    driver_assignment_count: int = 0
    #: Roughly how far the driver still is from this branch, in kilometres, and
    #: when that was last true. Null unless a named driver is on the way *here*
    #: — after collection the number would only grow, and a stale or undated
    #: position is refused rather than quoted. See `driver_proximity`.
    #:
    #: An estimate: straight line times the measured detour factor, the same
    #: figure the zone pricing is fitted against. It answers "ten minutes or
    #: two", which is what somebody standing over a boxed order is asking.
    driver_distance_km: float | None = None
    #: Minutes of driving against traffic as it was, or null when we only have
    #: the straight-line estimate. Never derived from the distance — a duration
    #: invented by dividing kilometres by an assumed speed is a guess wearing the
    #: clothes of a measurement, and the counter cannot tell the two apart.
    driver_eta_minutes: float | None = None
    driver_location_at: datetime | None = None
    #: Whether the accept call that returned this payload is the one that did
    #: it, or whether somebody else had already taken the order.
    #:
    #: Only ever meaningful on the response to `POST /accept`, which is
    #: idempotent — a second terminal pressing Accept gets the order back and a
    #: success, because failing it would be a lie. But *printing* is not
    #: idempotent, and every terminal at a branch now sees every online order:
    #: without this, two auto-accepting iPads race, both succeed, and the shop
    #: gets two receipts and two kitchen dockets for one cake.
    already_accepted: bool = False
    #: Whether a terminal set to accept by itself is allowed to accept *this*
    #: order by itself.
    #:
    #: False for an order placed while the shop was shut. Accepting is no longer
    #: a formality — it prints the ticket and calls a driver — and doing either
    #: at 03:00 for a website order somebody placed overnight sends a van to a
    #: dark counter. Those wait for a person, on every terminal, however the
    #: terminal is configured.
    #:
    #: The server decides rather than the app: the branch's hours live here, and
    #: two iPads at one counter must not disagree about whether the shop is open.
    may_auto_accept: bool = True
    #: A marketplace order cancelled after its rider collected it, coming back:
    #: the return PIN to give the rider and whether it has been received back.
    #: Null on every other order. Not `marketplace_return` on purpose — ORM
    #: validation would lazy-load the relationship; `_serialise` fills this from
    #: it only when the query eager-loaded it.
    return_info: MarketplaceReturnInfo | None = None

    subtotal: Decimal
    discount_amount: Decimal
    #: The fees a website order carries above the goods — delivery (or pickup)
    #: fee, then every surcharge such as the small-order fee — labelled, for the
    #: receipt to print line by line (`order_surcharges.fee_lines`). They are in
    #: `total` but not in `order_charges`, which are the counter's own charges.
    #: Empty on a counter or aggregator sale.
    fee_lines: list[SurchargeLine] = []
    charges_amount: Decimal
    #: A fraction (0.0500 == 5%). Zero on an order from a channel that is not
    #: VAT-registered — the receipt then prints no VAT line.
    vat_rate: Decimal = Decimal("0")
    vat_amount: Decimal
    total_excl_vat: Decimal
    #: The legal entity (trade licence) this order was issued under — the receipt
    #: reads its brand/TRN/title/logo from here. Null on a historical order.
    legal_entity: OrderLegalEntity | None = None
    rounding_amount: Decimal
    tips_amount: Decimal
    total: Decimal
    amount_paid: Decimal = Decimal("0")
    balance_due: Decimal = Decimal("0")

    creator_id: UUID | None
    closer_id: UUID | None
    opened_at: datetime | None
    closed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    items: list[OrderItemResponse] = []
    payments: list[OrderPaymentResponse] = []
    order_charges: list[OrderChargeResponse] = []
    order_discounts: list[OrderDiscountResponse] = []
    order_taxes: list[OrderTaxResponse] = []


class KitchenTicketItemResponse(ORMModel):
    id: UUID
    order_item_id: UUID | None
    product_name: str
    quantity: int
    modifiers_summary: str | None
    notes: str | None
    status: str
    completed_at: datetime | None


class KitchenTicketResponse(ORMModel):
    id: UUID
    order_id: UUID
    kitchen_flow_id: UUID | None
    branch_id: UUID
    sequence: int
    status: str
    sent_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    printed_at: datetime | None
    reprint_count: int
    #: `server` (fired through the API) or `device` (printed by a local-first
    #: register and recorded when the sale synced).
    origin: str = "server"
    items: list[KitchenTicketItemResponse] = []
    # Denormalised for the KDS header, which shows "Table 4 · Order 12".
    order_number: str | None = None
    check_number: int | None = None
    display_number: str | None = None
    order_type: str | None = None
    table_name: str | None = None
