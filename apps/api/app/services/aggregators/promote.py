"""Promote a scraped aggregator order into a real MM order — a records mirror.

Reconciliation (`reconcile.py`) checks a marketplace's ledger against the MM
order it *became*; but only Barsha and Sharjah produce that MM order, through the
GrubOps ingest. This module fills the gap for the other two branches and the
orders GrubOps never saw, so every branch's aggregator sales exist as full
`orders` + `order_items` + status the same way a website order does.

The rules, per the branch:

* **DSO / Karama** — off-platform, no GrubOps, no register. Promotion *owns* these
  orders: it creates and updates them.
* **Barsha / Sharjah** — GrubOps/Foodics is the source of truth. Promotion only
  **gap-fills**: if GrubOps already made the MM order (its `grubops_order_map`
  row carries an `mm_order_id`) promotion leaves it alone; only an order GrubOps
  never produced is created here.

**Nothing here touches the POS.** A promoted order never attaches to a register,
never rings a device, never mirrors out to Foodics — status is driven through
`order_lifecycle.transition` under `acting_as(AGGREGATOR)`, and every outward
consequence (register publish, courier dispatch, refund, Foodics mirror-out) is
already gated to a storefront order or a non-aggregator actor (see
`order_lifecycle._consequences`).

**It does draw down stock**, because these are real sales that took product off
the shelf. Each line is mapped to a catalog product by name and the sale is
decremented on creation (only `is_stock_product` items move); a cancellation
restores it through the lifecycle. An unmatched line keeps `product_id` null and
moves no stock. To keep this from double-drawing history, promotion is **windowed
to the last `AGGREGATOR_LOOKBACK_DAYS`** — the single window the sweep uses too, so
what is mirrored and what becomes a real MM order stay in lockstep.

Convergence: both this path and the GrubOps ingest resolve an aggregator order to
one MM row through `orders (aggregator_channel, external_reference)` — the partial
unique key from migration 156 — so a Barsha order GrubOps later delivers adopts
the promotion gap-fill instead of duplicating it. `aggregator_channel` is the
GrubOps display name (`CHANNEL_GRUBOPS_LABEL`), so both sides spell the key alike.

Incremental like reconciliation: an order is (re)promoted only when it has no
`promoted_at` yet or its `updated_at` has advanced past it. Per the transaction
convention nothing here commits — the caller's sweep does.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, and_, cast, delete, func, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import settings
from app.core.money import money
from app.models.aggregator import (
    GRAIN_LINE,
    AggregatorOrder,
    AggregatorOrderItem,
    AggregatorStatement,
    AggregatorStatementLine,
)
from app.models.base import utcnow
from app.models.modifier import ModifierOption, ProductModifier
from app.models.order import Order, OrderItem, OrderStatusEnum
from app.models.order_status_event import (
    OrderStatusEvent,
    StatusSourceEnum,
    acting_as,
)
from app.models.pos_order import OrderSourceEnum, OrderTax
from app.models.product import Product
from app.services.aggregators import (
    _isolation,
    address_geocoding,
    aggregator_fulfilment,
    policy,
    reconcile,
)
from app.services.aggregators.catalog_diff import normalize_name
from app.services.aggregators.modifiers import modifiers_from_json
from app.services.catalog import external_item_map_service
from app.services.orders import (
    order_fees,
    order_lifecycle,
    order_numbers,
    tax_identity_service,
)
from app.services.orders.order_pricing import VAT_RATE
from app.services.pos import pos_order_service, pos_pricing

logger = logging.getLogger(__name__)

_TZ = ZoneInfo("Asia/Dubai")

#: The forward ladder, as GrubOps climbs it — created→confirmed→arrived→packed→
#: delivered — so a promoted order's timeline reads like a real one and each
#: rung's (no-op, for an aggregator order) consequence fires once. Cancellation is
#: not on the ladder; it is attempted directly.
_LADDER: list[OrderStatusEnum] = [
    OrderStatusEnum.CREATED,
    OrderStatusEnum.CONFIRMED,
    OrderStatusEnum.ARRIVED_AT_POS,
    OrderStatusEnum.PACKED,
    # The parcel has left the kitchen, which is the last thing a marketplace
    # actually tells us in the moment. It was missing from this ladder, so an
    # order jumped `packed → delivered` and MM asserted a handover nobody had
    # reported.
    OrderStatusEnum.OUT_FOR_DELIVERY,
    OrderStatusEnum.DELIVERED,
]

#: Source statuses a MARKETPLACE cancellation may leave, beyond what the map
#: allows. The map refuses `packed → cancelled` and `out_for_delivery → cancelled`
#: on purpose, and that reasoning is sound for a delivery WE run: our rider failing
#: does not cancel an order that is paid for and boxed — the delivery row records
#: the failure and an admin re-dispatches.
#:
#: A marketplace is the other case. Talabat cancelling is not a courier hiccup, it
#: is the order ending: the marketplace owns the customer and the money, it has
#: already refunded them, and our copy saying the cake is on its way is simply
#: wrong. Talabat 3872488968 sat `delivered` in MM for a day for want of this.
#:
#: `delivered` is deliberately NOT in here. Once we have real evidence the customer
#: received it, a later cancellation is a refund/dispute question and not a status
#: to quietly rewind.
_CANCEL_EXTRA_FROM = (
    OrderStatusEnum.PACKED,
    OrderStatusEnum.OUT_FOR_DELIVERY,
)

#: The one cancellation that may leave `delivered`: a marketplace cancelling an
#: order it had already delivered because it refunded the customer in full (a
#: post-delivery dispute, see `_refunded_after_delivery`). Kept out of
#: `_CANCEL_EXTRA_FROM` so an ordinary late cancellation still cannot undo a
#: delivery. `order_lifecycle` treats delivered → cancelled as a relabel only
#: (no restock, no refund, no register void): the goods were made and handed
#: over, and the money went back at the marketplace.
_FULL_REFUND_EXTRA_FROM = (*_CANCEL_EXTRA_FROM, OrderStatusEnum.DELIVERED)

#: `actor_label` on the delivered event `autodeliver_stale_out_for_delivery`
#: books. It marks a `delivered` MM inferred, not one the channel reported.
_AUTODELIVER_ACTOR = "auto-deliver"

#: Shown on the order when a marketplace refunds it after delivery. Talabat's
#: export carries no cancellation reason of its own.
_REFUNDED_AFTER_DELIVERY = "Refunded after delivery"

# ── What each channel's own words mean ────────────────────────────────────────
#
# MM's status is no longer inferred from our own timers — an aggregator order
# reaches `delivered` only when the channel says so — which puts the whole weight
# on this vocabulary being right. So it is grounded rather than assumed: the
# per-channel maps below list what prod has ACTUALLY recorded across 2,422
# aggregator orders (2026-07-01 → 2026-09-05), and a word outside them is left
# indeterminate (promoted no further than `confirmed`, and logged) rather than
# guessed. `test_aggregator_promotion` pins the observed vocabulary, so a channel
# that starts sending a new word fails a test instead of silently stranding orders.

#: Words that mean the same thing on every portal. A channel's own map extends
#: this; it is never used as a channel's map on its own, so a word one channel has
#: never sent is not quietly accepted for it.
_COMMON_STATUS_TO_MM: dict[str, OrderStatusEnum] = {
    "delivered": OrderStatusEnum.DELIVERED,
    "completed": OrderStatusEnum.DELIVERED,
    # A rider holding the box is not a customer holding the box. This used to say
    # DELIVERED, which is the same invention as the auto-close: it reads the last
    # thing we hear as though it were the last thing that happens.
    "picked up": OrderStatusEnum.OUT_FOR_DELIVERY,
    "out for delivery": OrderStatusEnum.OUT_FOR_DELIVERY,
    "on the way": OrderStatusEnum.OUT_FOR_DELIVERY,
    "canceled": OrderStatusEnum.CANCELLED,
    "cancelled": OrderStatusEnum.CANCELLED,
    "rejected": OrderStatusEnum.CANCELLED,
    "failed": OrderStatusEnum.CANCELLED,
    "declined": OrderStatusEnum.CANCELLED,
}

#: Careem — observed: `delivered` (37 of 37). Its `driver_status` corroborates with
#: `TRIP_ENDED` but carries no information the status does not already give, so it
#: is deliberately not consulted: a second source that never disagrees is a second
#: thing to keep right for nothing.
_CAREEM_STATUS_TO_MM: dict[str, OrderStatusEnum] = {**_COMMON_STATUS_TO_MM}

#: Deliveroo — observed: `delivered` (41), `cancelled` (1).
_DELIVEROO_STATUS_TO_MM: dict[str, OrderStatusEnum] = {**_COMMON_STATUS_TO_MM}

#: Talabat — observed: `Delivered` (374), `Cancelled` (6). Capitalised on the wire;
#: `_target_status` lower-cases before the lookup.
_TALABAT_STATUS_TO_MM: dict[str, OrderStatusEnum] = {**_COMMON_STATUS_TO_MM}

#: Noon — observed: `delivered` (186), `canceled` (2, one "l").
_NOON_STATUS_TO_MM: dict[str, OrderStatusEnum] = {**_COMMON_STATUS_TO_MM}

#: Keeta — observed: `completed` (1,748), `50` (25), blank (2 of 1,775).
#:
#: The numeric codes are Meituan's, and `keeta_provider._decode_status` now turns
#: them into words at the edge (`40` → completed, `50` → cancelled — the latter
#: evidenced from prod: every status-50 order carries a `cancelCode` and none of
#: the completed ones do). They stay here as well, because 25 rows are ALREADY
#: STORED with the raw "50" and a re-promotion of one must still map: the decoder
#: only shapes what arrives from now on. A promotion-owned Keeta order (DSO / Al
#: Karama) whose status this map does not recognise stalls at `confirmed` and never
#: reaches the register or the reports — which is exactly what once left 16 of a
#: day's Keeta orders off the daily sales report.
_KEETA_STATUS_TO_MM: dict[str, OrderStatusEnum] = {
    **_COMMON_STATUS_TO_MM,
    "40": OrderStatusEnum.DELIVERED,
    "50": OrderStatusEnum.CANCELLED,
}

_STATUS_MAPS: dict[str, dict[str, OrderStatusEnum]] = {
    "careem": _CAREEM_STATUS_TO_MM,
    "deliveroo": _DELIVEROO_STATUS_TO_MM,
    "keeta": _KEETA_STATUS_TO_MM,
    "noon": _NOON_STATUS_TO_MM,
    "talabat": _TALABAT_STATUS_TO_MM,
}


def _target_status(channel: str, raw: str | None) -> OrderStatusEnum | None:
    """The MM status a channel's raw status word means, or None if unknown."""
    if not raw:
        return None
    return _STATUS_MAPS.get(channel, {}).get(raw.strip().lower())


def _provider_cancelled_but_paid(agg: AggregatorOrder) -> bool:
    """A marketplace cancellation the ledger still PAYS us for — not the shop's.

    Keeta (and, by the same money test, any channel) cancels an order at its own
    customer-service desk after it was made and handed over, and still owes the
    restaurant its net: `net_payable` stays POSITIVE, the marketplace eats the
    customer's refund, and no cancellation fee is charged back. That is money we
    earned — the opposite of a merchant-funded cancellation (the shop rejecting an
    order, or honouring a customer's refund) which is money out of our pocket.

    The sign of `net_payable` is the FIRST filter, but not the whole test: at
    scrape time it is only the order's provisional fee breakdown, and a refund the
    merchant funds is not clawed out of it until the weekly statement. So a
    cancellation the shop pays for still shows a positive provisional net and would
    be wrongly kept on the money test alone. `_cancellation_paid_by_provider` is
    the second filter, and it is an ALLOWLIST: only a Keeta customer-service
    cancellation still paying us the net survives — that we keep. It should read
    `delivered` (its revenue counts) with the cancellation recorded, not vanish
    from the books as `cancelled`.
    """
    if _target_status(agg.channel, agg.status) != OrderStatusEnum.CANCELLED:
        return False
    if money(agg.net_payable or Decimal("0")) <= 0:
        return False
    # Positive provisional net is not enough — a cancellation the shop funds shows
    # one too, until the statement claws it back. Keep it delivered only when the
    # MARKETPLACE funded the refund and still owes us the net; everything else is
    # the shop's own loss and stays cancelled.
    return _cancellation_paid_by_provider(agg)


#: Keeta's `canceledScene` code for the one cancellation the marketplace funds at
#: its own customer-service desk while STILL paying the shop its net — the only
#: cancelled order whose revenue we keep. It is matched as an ALLOWLIST, not a
#: denylist, on purpose: every other cancelling party is the shop's own loss —
#: 5000 "Merchant" (the shop rejected it), 5011 "User" (a customer refund the shop
#: honours), 5042 "Not accepted before timeout" (the shop never accepted, e.g.
#: AGG-20260921-028) — and a scene code we have never seen must default to the
#: shop's cost (booked `cancelled`), never to revenue we did not earn.
_PROVIDER_FUNDED_CANCEL_SCENE_CODE = "5050"
#: The same party by its humanised `orderCancelSceneDesc` — the locale-dependent
#: fallback for a payload that somehow omits the numeric `canceledScene`.
_PROVIDER_FUNDED_CANCEL_SCENES = frozenset({"customer service"})
#: Who Keeta's customer-service desk held responsible for a 5050 cancellation, as
#: the cancel trace records it (`merchantOrderTraces[…].commonExt.responsible`).
#: The desk cancels for both parties. 50 and 60 are Keeta's own side, which it
#: compensates: every such order billed positive (5167841430845412 +37.42 "Meal
#: Compensation"; 4477840909416491, 4647843283131972, 4677840390710681 +40–42).
#: 20 is the store ("Refund reason: Incorrect order prepared", "Compensation from
#: Keeta: No compensation" on 5377840126154950), which it does not: both billed
#: ones settled negative (4627840397156918 −30.75, 4967841466887609 −27.00). An
#: allowlist, like the scene: a value we have not seen is the shop's cost until
#: the weekly bill says otherwise.
_PROVIDER_FUNDED_RESPONSIBLE = frozenset({"50", "60"})


def _cancellation_paid_by_provider(agg: AggregatorOrder) -> bool:
    """Whether the marketplace, not the shop, funds this cancellation's refund.

    An allowlist, not a denylist, on purpose: only Keeta's own customer-service
    desk (`canceledScene` 5050 / "Customer service") eats the customer's refund
    while still owing the shop its net. Every other cancelling party — the shop
    ("Merchant"), the customer ("User"), a no-accept timeout ("Not accepted before
    timeout") — is the shop's own loss. A scene we have never seen defaults to the
    shop's cost (booked `cancelled`), never to revenue we did not earn.

    Keyed on the numeric `canceledScene` first (locale-proof), falling back to the
    humanised `orderCancelSceneDesc` only when the code is absent.

    The desk is not always the party that pays, though: it also cancels orders it
    holds the store responsible for, and those it does not compensate. So where
    the cancel trace names who was responsible, only Keeta's own side
    (`_PROVIDER_FUNDED_RESPONSIBLE`) counts. A payload with no such trace keeps
    the scene-only reading it has always had.
    """
    raw = agg.raw or {}
    if not _keeta_desk_cancellation(raw):
        return False
    responsible = _cancel_responsible(raw)
    return responsible is None or responsible in _PROVIDER_FUNDED_RESPONSIBLE


def _keeta_desk_cancellation(raw: dict) -> bool:
    """Cancelled at Keeta's customer-service desk (`canceledScene` 5050), for
    either party. Keyed on the numeric code first (locale-proof), falling back to
    the humanised `orderCancelSceneDesc` only when the code is absent."""
    code = raw.get("canceledScene")
    if code is not None:
        return str(code).strip() == _PROVIDER_FUNDED_CANCEL_SCENE_CODE
    scene = raw.get("orderCancelSceneDesc")
    return (
        isinstance(scene, str)
        and scene.strip().lower() in _PROVIDER_FUNDED_CANCEL_SCENES
    )


def _cancel_responsible(raw: dict) -> str | None:
    """The party Keeta held responsible for the cancellation, from the cancel
    trace (`opType` 30); None when the payload carries no such trace."""
    traces = raw.get("merchantOrderTraces")
    if not isinstance(traces, list):
        return None
    for trace in traces:
        if not isinstance(trace, dict) or str(trace.get("opType")) != "30":
            continue
        ext = trace.get("commonExt")
        if isinstance(ext, dict) and ext.get("responsible") is not None:
            return str(ext["responsible"]).strip()
    return None


def _refunded_after_delivery(agg: AggregatorOrder) -> str | None:
    """'full' or 'partial' for a marketplace refund made after delivery, else None.

    A cancellation that arrives after the marketplace's own delivered timestamp
    is not the order failing. It is a customer dispute the marketplace settled
    by refunding them: Talabat delivers at 15:10 and cancels at 16:47 with a
    payout of 0 (AGG-20260927-016). MM had it delivered, the cancel was refused
    as a rewind, and the sale stayed in MM's figures while Talabat's excluded
    it: "Talabat amount 3820 not in agreement with Talabat record (3750)".

    Partial or full is read off the refund the provider normalised onto
    `refund_amount` (Talabat: Operational Charges, see `talabat_provider`).
    A refund below the gross is partial: the order still stands, delivered,
    with the refund booked on `refunded_amount` the way a Keeta vendor-fault
    deduction is. No refund figure, or one covering the whole gross, is full:
    the sale is unwound and the order is cancelled.
    """
    if _target_status(agg.channel, agg.status) != OrderStatusEnum.CANCELLED:
        return None
    if agg.delivered_at is None:
        return None
    if agg.cancelled_at is not None and agg.cancelled_at < agg.delivered_at:
        return None
    gross = money(agg.gross_sales or Decimal("0"))
    refunded = money(agg.refund_amount or Decimal("0"))
    if 0 < refunded < gross:
        return "partial"
    return "full"


async def _delivered_by_safety_net(
    db: AsyncSession, order: Order, agg: AggregatorOrder
) -> bool:
    """Whether the order's `delivered` is only the auto-deliver backstop's guess.

    `autodeliver_stale_out_for_delivery` books an order left `out_for_delivery`
    for 8h delivered, on the theory that the channel simply never carried it.
    When the channel later reports it cancelled, and never reported a delivery
    of its own (`delivered_at` unset), the guess was wrong: the order did not
    reach the customer. `_FULL_REFUND_EXTRA_FROM` keeps `delivered` sticky
    against late cancellations because it is normally evidence; this one is
    not: Talabat orders cancelled before pickup (AGG-20261114-063, "Courier
    unreachable") stayed `delivered` at their full gross, counted as sales the
    marketplace never paid for.
    """
    if order.status != OrderStatusEnum.DELIVERED or agg.delivered_at is not None:
        return False
    if getattr(order, "id", None) is None:
        return False
    label = await db.scalar(
        select(OrderStatusEvent.actor_label)
        .where(
            OrderStatusEvent.order_id == order.id,
            OrderStatusEvent.status == OrderStatusEnum.DELIVERED.value,
        )
        .order_by(OrderStatusEvent.at.desc())
        .limit(1)
    )
    return label == _AUTODELIVER_ACTOR


def _cancellation_net(
    agg: AggregatorOrder, *, provider_paid: bool, billed_without: bool = False
) -> Decimal | None:
    """What the marketplace settled on this cancelled order, signed; None if unknown.

    Only a figure the marketplace has committed to counts:

    * **Talabat** — the billed "Estimated earnings" (`net_payable`, None until the
      order is billed): +33 on an order cancelled in transit it compensated at 30%,
      -22.05 on a refund after delivery that kept the commission.
    * **Keeta** — the settled bill's net once the order is on one
      (`statement_id`), else, for a customer-service cancellation Keeta funds, its
      own provisional net (what it has said it will pay: 37.42 provisional and
      settled alike on 5167841430845412). Every other Keeta cancellation carries a
      provisional net that is NOT paid (a merchant cancellation shows +23.25 and
      settles at nothing or less), so it stays unknown until billed.

    * **Noon, Deliveroo** — the statement's net once the order is on one
      (`statement_id`). Before that, noon's `net_payable` is the OMS's
      `orderRestaurantToInvoice`, a pre-fee figure nobody has billed, so it
      stays unknown. Leaving these out entirely dropped what the statements
      said: noon paid +28.66 on FG9ONNBM32FWXVA (cancelled in its OMS, billed as
      a 40.00 sale on its 30 Sep statement) and the P&L booked nothing at all;
      Deliveroo charged −17.90 on a cancellation the P&L booked at −0.85,
      because its `cancelled_order_charge` lands on no fee column.

    Keeta, until its bill lands, also books a customer-service cancellation the
    store was responsible for at Keeta's provisional earnings — the figure its
    own order page shows — flagged provisional (`_cancellation_provisional`) so
    the P&L counts it as waiting on a fee. The bill overrides it: the settled
    net when the order is on the bill, **0 when the shop's bill for that week
    has arrived without it** (`billed_without`) — Keeta left it off, so it paid
    nothing (5097840598108149, absent from its 1–7 Sep bill).

    Careem: unknown, as before.
    """
    if agg.channel == "keeta" and billed_without and not agg.statement_id:
        return Decimal("0.00")
    net = agg.net_payable
    if net is None:
        return None
    if agg.channel == "talabat":
        return money(net)
    if agg.channel == "keeta":
        if getattr(agg, "statement_id", None) or provider_paid:
            return money(net)
        if _keeta_desk_cancellation(agg.raw or {}):
            return money(net)
    if agg.channel in ("noon", "deliveroo") and getattr(agg, "statement_id", None):
        return money(net)
    return None


def _cancellation_provisional(
    agg: AggregatorOrder, net: Decimal | None, *, billed_without: bool
) -> bool:
    """Whether `net` is still Keeta's provisional figure, not its bill's."""
    return (
        agg.channel == "keeta"
        and net is not None
        and not agg.statement_id
        and not billed_without
    )


async def _keeta_billed_without(db: AsyncSession, agg: AggregatorOrder) -> bool:
    """Whether the shop's weekly Keeta bill covering this order's day has landed
    — and the order is not on it (it would carry `statement_id` if it were)."""
    if agg.channel != "keeta" or agg.statement_id or not agg.business_date:
        return False
    shop = (agg.raw or {}).get("shopId")
    if shop is None:
        return False
    found = await db.scalar(
        select(AggregatorStatement.id)
        .where(
            AggregatorStatement.channel == "keeta",
            AggregatorStatement.external_outlet_id == str(shop),
            AggregatorStatement.period_start <= agg.business_date,
            AggregatorStatement.period_end >= agg.business_date,
        )
        .limit(1)
    )
    return found is not None


def _set_cancellation_net(
    order: Order, net: Decimal | None, *, provisional: bool = False
) -> None:
    """Write `marketplace_cancellation_net` (and whether it is provisional) only
    when it changes (idempotent re-promotes must not dirty the row)."""
    if getattr(order, "marketplace_cancellation_net", None) != net:
        order.marketplace_cancellation_net = net
    provisional = bool(provisional and net is not None)
    if bool(getattr(order, "marketplace_cancellation_provisional", False)) != (
        provisional
    ):
        order.marketplace_cancellation_provisional = provisional


def _cancel_reason(agg: AggregatorOrder) -> str | None:
    """A short, humanised reason the marketplace cancelled, for display only.

    Keeta exposes `orderCancelSceneDesc` ("Customer service", "Item unavailable")
    and Talabat's export its `Cancellation owner` / `Cancellation reason`; other
    channels don't carry one on the scrape, so this is best-effort and never
    invented. Kept to the `aggregator_cancel_reason` column width.
    """
    raw = agg.raw or {}
    reason = raw.get("orderCancelSceneDesc")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()[:60]
    # Talabat's export names who cancelled and why ("Customer" / "Unable to find
    # customer"). Empty on every Talabat order before 2026-09-29.
    owner = str(raw.get("Cancellation owner") or "").strip()
    why = str(raw.get("Cancellation reason") or "").strip()
    if why:
        return (f"{owner}: {why}" if owner else why)[:60]
    return None


async def _order_number(db: AsyncSession) -> str:
    """`AGG-YYYYMMDD-NNN` — the aggregator series, shared with the GrubOps ingest
    so promoted and GrubOps orders read alike and never collide with MM-/POS-."""
    prefix = f"AGG-{datetime.now(_TZ):%Y%m%d}-"
    last = (
        await db.execute(
            select(
                func.max(cast(func.split_part(Order.order_number, "-", 3), Integer))
            ).where(Order.order_number.like(f"{prefix}%"))
        )
    ).scalar_one_or_none()
    return f"{prefix}{int(last or 0) + 1:03d}"


async def _find_convergence_order(
    db: AsyncSession, agg: AggregatorOrder
) -> Order | None:
    """The MM order already filed for this marketplace order, if any.

    Primary key is the long marketplace id (`external_reference`), globally unique
    — the existing `uq_orders_source_external_reference` partial unique key — so
    promotion and the GrubOps ingest resolve to the same row regardless of how each
    spells `aggregator_channel`.

    A channel that also carries a short customer code (`display_ref` — Noon's
    `orderRef`, which GrubTech mirrors as its `externalId`) matches on that too, so
    a Barsha/Sharjah order GrubOps filed under the short code and a promotion that
    knows only the long `orderNr` still converge. That match is SCOPED to the same
    branch, business day AND channel: the short code is only a per-branch-per-day
    sequence number that DIFFERENT channels reuse on the same branch and day (a
    Keeta "127" and a Deliveroo "0127" are two unrelated orders), so without the
    channel scope a masked Keeta backfill converged onto — and overwrote the money,
    timestamps and blank customer of — a Deliveroo GrubOps order. The channel is
    matched on `aggregator_channel` against every spelling GrubTech uses for the
    channel (`reconcile.grubops_channel_names` — label plus aliases), the same set
    `_find_mm_order` scopes by. The day is read off `created_at` (the marketplace
    placed-at, which BOTH paths stamp) in Dubai time, because the GrubOps-made order
    carries no `business_date` column.
    """
    conds = [Order.external_reference == agg.external_order_id]
    if agg.display_ref and agg.branch_id is not None and agg.business_date:
        created_dubai_day = func.to_char(
            func.timezone("Asia/Dubai", Order.created_at), "YYYY-MM-DD"
        )
        # Match the short code verbatim OR zero-stripped, so a GrubOps order filed
        # under Deliveroo's padded externalId ("0127") is found by a scrape whose
        # display_ref dropped the pad ("127") — see `reconcile.leading_zero_stripped`.
        ref_match = Order.external_reference == agg.display_ref
        stripped = reconcile.leading_zero_stripped(agg.display_ref)
        if stripped is not None:
            ref_match = or_(
                ref_match, func.ltrim(Order.external_reference, "0") == stripped
            )
        conds.append(
            and_(
                ref_match,
                Order.branch_id == agg.branch_id,
                created_dubai_day == agg.business_date,
                Order.aggregator_channel.in_(
                    reconcile.aggregator_channel_match_values(agg.channel)
                ),
            )
        )
    return await db.scalar(
        select(Order)
        .where(
            Order.source == OrderSourceEnum.AGGREGATOR.value,
            or_(*conds),
        )
        # `legal_entity` (`selectin` by default) joined onto the same row
        # instead of a second round-trip: same loaded state.
        .options(joinedload(Order.legal_entity))
    )


def _money_fields(agg: AggregatorOrder, *, vat_registered: bool = True) -> dict:
    """The order's money, taken verbatim from the marketplace ledger. MM books no
    delivery fee and no discount for a promoted order — the aggregator charged and
    kept them — so only the customer-facing delivery charge is carried, on its own
    column, for the record.

    `vat_registered` is the (branch, aggregator) tax config's answer: false means
    this branch trades its marketplace sales under a non-VAT-registered license,
    so no VAT is booked (gross is all net). True — every branch today — keeps the
    derived-VAT behaviour below."""
    total = money(agg.gross_sales or Decimal("0"))
    # Output VAT is the shop's to owe on the gross it charged, not the aggregator's
    # to report: a UAE storefront price is VAT-inclusive and every catalogue item is
    # standard-rated, so VAT is DERIVED from the total the way the counter/website
    # canon does (order_pricing.VAT_RATE) rather than trusted from the provider's
    # `vat_amount` — which is absent or zero on ~1 in 4 orders and would otherwise
    # book a real sale VAT-free, leaving the shop owing 5% it never recorded.
    if vat_registered:
        excl, vat = pos_pricing.split_inclusive_tax(total, VAT_RATE)
    else:
        excl, vat = total, Decimal("0")
    # A post-delivery item reversal (Talabat "Operational Charges", noon outlet adj,
    # captured onto `agg.refund_amount` at ingest): the gross the customer was
    # charged stays on `total`, and the money that went back is booked on
    # `refunded_amount` — the exact field `order_economics`/`order_service` net
    # revenue already subtracts — so a promoted order's net follows the ledger
    # without lowering its gross. Capped at the total so net cannot go below zero.
    # This is a recorded fact, not a gateway refund: the money already moved at the
    # marketplace, so it is set here with the rest of the money rather than driven
    # through `order_lifecycle` (which owns status + real refund/restock side effects,
    # none of which apply — the order stays delivered). `refunded_at` is the delivery
    # moment (when the sale and its reversal economically settled), null when there
    # is no reversal so the refunds report ignores the order.
    refunded = money(min(agg.refund_amount, total)) if agg.refund_amount else money(0)
    return {
        # `subtotal` is VAT-INCLUSIVE, matching every other order writer (the
        # counter, the website and the GrubOps ingest all put the gross line sum
        # here) — so a report summing `subtotal` never mixes an inclusive base with
        # an exclusive one. Before F-AGG-6 promotion alone wrote the ex-VAT figure
        # here, and `sum(subtotal)` over a channel silently understated it by 5%.
        # For a genuinely discounted order (Noon) `_reconcile_total_to_lines` later
        # raises `subtotal` to the gross line sum, keeping `subtotal − discount =
        # total`; for every other channel `subtotal == total`.
        "subtotal": total,
        "discount_amount": Decimal("0"),
        "delivery_fee": Decimal("0"),
        "aggregator_delivery_fee": money(agg.delivery_fee or Decimal("0")),
        "low_order_fee": Decimal("0"),
        "total": total,
        "vat_rate": VAT_RATE if vat > 0 else Decimal("0"),
        "vat_amount": vat,
        "total_excl_vat": excl,
        "refunded_amount": refunded,
        "refunded_at": (agg.delivered_at or agg.placed_at or utcnow())
        if refunded > 0
        else None,
    }


def _overlay_refund(order: Order, agg: AggregatorOrder) -> None:
    """Book a scrape-discovered marketplace reversal onto a GrubOps-owned order.

    The standalone promote path books `refunded_amount` in `_money_fields`, but a
    GrubOps-owned order never runs that — its money header is GrubOps'. A
    post-delivery reversal (Noon `outlet_adj`, Talabat operational charges), though,
    is a fact only the scrape sees, so it is overlaid here the same way the actual
    fees are: the money already moved at the marketplace, net revenue subtracts
    `refunded_amount`, and gross stays on the header. Capped at the order total so
    net cannot go below zero; `refunded_at` marks when it settled. Idempotent —
    writes only when the figure changes, so a re-promote is a no-op."""
    if not agg.refund_amount:
        return
    refunded = money(min(agg.refund_amount, order.total or Decimal("0")))
    if order.refunded_amount == refunded:
        return
    order.refunded_amount = refunded
    order.refunded_at = agg.delivered_at or agg.placed_at or utcnow()


def _actual_fee_overrides(agg: AggregatorOrder) -> dict:
    """The marketplace's own settled figures, when it has reported them.

    `commission_amount` / `payment_fee` on the aggregator order are the fees the
    marketplace ACTUALLY took, read off its statement — dynamic, per-order, and
    null until the order settles. Handed to `order_fees.stamp`, they become the
    MM order's fees verbatim: a marketplace order's fees come ONLY from the
    marketplace's own figures, never a modelled configured-rate estimate. Until a
    channel settles (Careem monthly), the fee stays null — truthfully "not known
    yet" rather than a static guess. This is the fee half of the sales↔statement
    coupling reaching the MM order.
    """
    return {
        "actual_commission": _commission_to_the_net(agg),
        "actual_payment_fee": agg.payment_fee,
        "actual_cancellation_fee": agg.cancellation_fee,
        "actual_marketing_fee": agg.marketing_fee,
    }


#: The most a settled order's fees may miss its payout by and still be read as
#: rounding. Talabat rounds the NET it pays, not each fee's VAT: commission
#: 16.50 + VAT 0.825 is stored 17.33, so 55 − 17.33 − 1.26 = 36.41 where it paid
#: 36.42 (AGG-20260922-017). 173 September orders were 0.01 out that way, and 12
#: Careem ones. A gap any bigger than this is a real difference, left visible.
_ROUNDING_TOLERANCE = Decimal("0.05")


def _commission_to_the_net(agg: AggregatorOrder) -> Decimal | None:
    """The commission, nudged by the fils that make the order's fees reconcile
    to what the marketplace actually paid for it.

    Only for a settled order (on a statement, so `net_payable` is the
    marketplace's own figure) that sold, whose every fee is known, and whose
    gap is rounding (`_ROUNDING_TOLERANCE`). The commission takes it because
    its VAT is the line rounded. Otherwise the commission is returned as given.
    """
    commission = agg.commission_amount
    if commission is None or agg.net_payable is None or not agg.statement_id:
        return commission
    if _target_status(agg.channel, agg.status) == OrderStatusEnum.CANCELLED:
        return commission
    gross = money(agg.gross_sales or Decimal("0"))
    refunded = money(min(agg.refund_amount, gross)) if agg.refund_amount else money(0)
    fees = sum(
        (
            money(value or Decimal("0"))
            for value in (
                commission,
                agg.payment_fee,
                agg.cancellation_fee,
                agg.marketing_fee,
            )
        ),
        Decimal("0"),
    )
    gap = money(gross - refunded - fees - money(agg.net_payable))
    if gap == 0 or abs(gap) > _ROUNDING_TOLERANCE:
        return commission
    return money(money(commission) + gap)


async def _match_product(
    db: AsyncSession, channel: str, item_name: str | None
) -> tuple:
    """Resolve a scraped line name to a catalogue product, returning (product_id, sku).

    Order of precedence:
    1. an **approved** `external_item_map` override — a human's curated mapping,
       the place to fix a name the catalogue spells differently (a size-suffixed
       variant like "… (500 grams)", say);
    2. a direct exact (case-insensitive) product name, then SKU, match;
    3. the product's own Arabic name (`translations.ar.name`). A marketplace can
       hand back the line in the CUSTOMER's language — Deliveroo sent
       "علبة براونيز مشكلة من 3 قطع" for FG0040 Mix Brownies Box Of 3
       (AGG-20261121-103, AGG-20261125-005) — and an unmatched line lands in the
       dashboard's "Uncategorised" bucket and moves no stock. The catalogue
       already carries that exact Arabic name, so match it like the English one.

    Whatever the outcome, the name is recorded as a map *proposal* so an unmapped
    or newly-seen item surfaces in the review queue rather than silently staying
    unlinked. An unmatched line keeps `product_id` null — no stock moves for it.
    """
    if not item_name or not item_name.strip():
        return None, ""
    # 1. approved override wins.
    pid, sku = await external_item_map_service.resolve_product(db, channel, item_name)
    if pid is not None:
        return pid, sku
    # 2. direct name / SKU match.
    name = item_name.strip()
    hit = (
        await db.execute(
            select(Product.id, Product.sku)
            .where(func.lower(Product.name) == name.lower())
            .order_by(Product.id)
            .limit(1)
        )
    ).first()
    if hit is None:
        hit = (
            await db.execute(
                select(Product.id, Product.sku).where(Product.sku == name).limit(1)
            )
        ).first()
    if hit is None:
        hit = (
            await db.execute(
                select(Product.id, Product.sku)
                .where(
                    func.lower(Product.translations["ar"]["name"].astext)
                    == name.lower()
                )
                .order_by(Product.is_active.desc(), Product.id)
                .limit(1)
            )
        ).first()
    guess = hit[0] if hit is not None else None
    # 3. record the sighting for review (idempotent; never overwrites a curated row).
    await external_item_map_service.record_proposal(
        db, channel, item_name, guess_product_id=guess
    )
    if hit is None:
        return None, ""
    return hit[0], hit[1] or ""


def _rung_at(agg: AggregatorOrder, rung: OrderStatusEnum) -> datetime | None:
    """The most accurate timestamp for a rung transition.

    Prefers the portal's own event columns — the moment the event actually
    happened — over placed_at, which is only "when the order was placed". Using
    a single placed_at for every rung flattens the order's real timeline and
    confuses the status-event log when two rungs stamp the same second.
    """
    if rung == OrderStatusEnum.CANCELLED:
        return agg.cancelled_at or agg.placed_at
    if rung == OrderStatusEnum.DELIVERED:
        return agg.delivered_at or agg.placed_at
    # CONFIRMED / ARRIVED_AT_POS / PACKED: "accepted" is the closest event most
    # portals carry for the order-taken moment.
    return agg.accepted_at or agg.placed_at


async def _match_product_option(
    db: AsyncSession, product_id: Any, name: str | None
) -> Any:
    """The modifier_option_id on THIS product whose name matches `name`, or None.

    A quantity/choice modifier name ("3 Pieces") repeats across many products, each
    with its OWN option row carrying its OWN recipe — so a global name→option map is
    ambiguous by construction (`resolve_option` keys on the bare name). Scoping the
    match to the product's own option tree disambiguates it deterministically, with
    no per-product map row to curate: the same normalised-name key `resolve_option`
    uses, but resolved among the options this product actually offers. Ambiguity is
    refused, not guessed — if two of the product's options normalise to the same
    name, return None (a curated map row is the escape hatch there).
    """
    if external_item_map_service.normalize_ref(name) is None or product_id is None:
        return None
    rows = (
        await db.execute(
            select(
                ModifierOption.id,
                ModifierOption.name,
                ModifierOption.translations["ar"]["name"].astext,
            )
            .join(
                ProductModifier,
                ProductModifier.modifier_id == ModifierOption.modifier_id,
            )
            .where(
                ProductModifier.product_id == product_id,
                ModifierOption.is_active.is_(True),
            )
        )
    ).all()
    picked = _pick_product_option([(row[0], row[1]) for row in rows], name)
    if picked is not None:
        return picked
    # A pick in the customer's language ("براوني فيريرو" = Ferrero Brownie) —
    # resolved against the same options' own Arabic names, English first.
    return _pick_product_option(
        [(row[0], row[2]) for row in rows if len(row) > 2 and row[2]], name
    )


def _option_fold(name: str | None) -> str:
    """`catalog_diff.normalize_name` (`&`↔`and`, punctuation, plural) with "pc"/"pcs"
    read as "piece", so "3 Pcs" folds equal to "3 Pieces"."""
    return " ".join(
        "piece" if token in ("pc", "pcs") else token
        for token in normalize_name(name).split()
    )


#: What the shop's own words mean when a channel's listing shortens a product's
#: name: folded channel spelling → folded MM option name. Deliveroo lists the
#: mix-box pick as "Red Velvet Cookie"; the shop's red velvet cookie IS its "Red
#: Velvet and Nutella Cookie" (owner, 2026-10-10), and unresolved the pick
#: consumed no stock (AGG-20260904-047). Tried last, and only among the options
#: the line's own product offers, like the fold.
_OPTION_ALIASES: dict[str, str] = {
    "red velvet cookie": "red velvet and nutella cookie",
}


def _pick_product_option(options: list[tuple[Any, str]], name: str | None) -> Any:
    """The one option among a product's own `(id, name)` options that `name` means.

    Exact normalised name first. Only when nothing matches exactly, a cosmetic fold
    (`_option_fold`): channels spell a mix-box pick in the plural ("Cookies and
    Cream Cookies" for MM's "Cookies and Cream Cookie") or abbreviate a size ("3
    Pcs"), and an unmatched pick consumes nothing — the 2026-10-02 DSO count was
    short 8 brownies and cookies from exactly these. The fold is safe here, unlike
    in the global map, because it only ever chooses among options THIS product
    offers; two of them folding together is refused, never guessed.
    """
    key = external_item_map_service.normalize_ref(name)
    if key is None:
        return None
    exact = {
        oid
        for oid, opt in options
        if external_item_map_service.normalize_ref(opt) == key
    }
    if exact:
        return next(iter(exact)) if len(exact) == 1 else None
    fold = _option_fold(name)
    folded = {oid for oid, opt in options if _option_fold(opt) == fold}
    if folded:
        return next(iter(folded)) if len(folded) == 1 else None
    alias = _OPTION_ALIASES.get(fold)
    if alias is None:
        return None
    aliased = {oid for oid, opt in options if _option_fold(opt) == _option_fold(alias)}
    return next(iter(aliased)) if len(aliased) == 1 else None


async def _build_modifier_snapshot(
    db: AsyncSession,
    channel: str,
    mods: list,
    *,
    product_id: Any = None,
) -> tuple[list[dict], Decimal]:
    """Resolve a StandardModifier list to catalog options and build the snapshot.

    Returns (snapshot, options_price). options_price only sums unit_prices the
    aggregator reported — a None price contributes 0. The catalog lookup is used
    for modifier_option_id linkage only; we never substitute catalog price for an
    aggregator price the portal did not report, per the money convention.

    The snapshot shape mirrors the GrubOps ingest (option_name / option_price
    dialect) so the admin item table and the register decode it identically.

    `product_id` is the line's resolved product. The option is resolved against
    that product's OWN options FIRST (see `_match_product_option`), because an
    aggregator quantity/choice code is shared across products and the global
    option map can only point it at one — so a global-first lookup drew the wrong
    product's recipe (the 2026-09-20 noon shared-code bug). The global map is the
    fallback, for a genuine name mismatch or an unresolved product.
    """
    snapshot: list[dict] = []
    options_price = Decimal("0")
    for mod in mods:
        name = mod.name
        quantity = int(mod.quantity)
        # Resolve the option WITHIN the line's product FIRST. A quantity/choice
        # code an aggregator reuses across products — noon hands one "6 Pieces"
        # code (I706562576B) to every box size, and 25 of its 28 option codes are
        # shared across products — makes the GLOBAL option map ambiguous by
        # construction: one code maps to one internal option, so every product
        # sharing it drew that one option's recipe. That is the 2026-09-20 noon
        # bug where "[Eggless] Fudge Brownies · 6 Pieces" consumed Red Velvet
        # cookie, because the shared code's global row pointed at Red Velvet's
        # option. Matching the option name against the options THIS product
        # actually offers disambiguates it deterministically (the option that
        # carries the right recipe), with no per-product map row to curate. The
        # global map stays as the fallback for a genuine name mismatch or when the
        # product itself did not resolve (product_id is None).
        opt_id = await _match_product_option(db, product_id, name)
        if opt_id is None:
            opt_id, _, _ = await external_item_map_service.resolve_option(
                db, channel, name, ref=mod.external_ref
            )
        if opt_id is None:
            # Some channels glue the chosen quantity onto the option name
            # ("1 Nutella Cookie", "2 x Fudge Brownie", "1 3 Pieces" — Talabat's
            # CSV export in particular). Only strip it AFTER the verbatim name has
            # failed, so a legitimate option that begins with a number
            # ("3 Pieces") is matched as-is and never mangled, and adopt the
            # stripped form only when it actually resolves.
            stripped_qty, stripped_name = _split_leading_count(name)
            if stripped_name and stripped_name != name:
                retry = await _match_product_option(db, product_id, stripped_name)
                if retry is None:
                    retry, _, _ = await external_item_map_service.resolve_option(
                        db, channel, stripped_name, ref=mod.external_ref
                    )
                if retry is not None:
                    opt_id = retry
                    name = stripped_name
                    if stripped_qty:
                        quantity = stripped_qty
        if opt_id is None:
            await external_item_map_service.record_option_proposal(
                db, channel, mod.name, ref=mod.external_ref
            )
        unit_price = mod.unit_price if mod.unit_price is not None else Decimal("0")
        options_price += unit_price * quantity
        snapshot.append(
            {
                "option_name": name,
                "option_price": float(unit_price),
                "option_id": str(opt_id) if opt_id is not None else None,
                "modifier_option_id": str(opt_id) if opt_id is not None else None,
                "modifier_name": None,
                "modifier_id": None,
                "quantity": quantity,
            }
        )
    return snapshot, options_price


_LEADING_COUNT_RE = re.compile(r"^\s*(\d+)\s*(?:x|×)?\s+(.+\S)\s*$", re.IGNORECASE)


def _split_leading_count(name: str | None) -> tuple[int | None, str | None]:
    """Split a leading selection count off a modifier name.

    ``"1 Nutella Cookie" -> (1, "Nutella Cookie")``,
    ``"2 x Fudge Brownie" -> (2, "Fudge Brownie")``,
    ``"1 3 Pieces" -> (1, "3 Pieces")``. Returns ``(None, name)`` when there is
    no leading count. Callers use this only AFTER a verbatim match fails, so an
    option whose real name starts with a number ("3 Pieces") is never stripped.
    """
    if not name:
        return None, name
    match = _LEADING_COUNT_RE.match(name)
    if not match:
        return None, name
    try:
        return int(match.group(1)), match.group(2).strip()
    except ValueError:
        return None, name


def _line_prices(
    *,
    unit_price: Decimal | None,
    gross_sales: Decimal | None,
    quantity: int,
    options_price: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """(base, options, unit, total) for one promoted line, per unit except total.

    When the line's money is known, the line total is the truth and the base is
    what is left of a unit once its options are paid for. A channel's own unit
    price cannot be the base: Careem's and Talabat's already INCLUDE the priced
    option (a "Fudge Brownies · 3 Pieces" line is 50 with the 50 on the option), so
    adding the options again showed a 100 unit on a 50 line — 40 lines across
    October and November. Without a known total, the channel's unit price is all
    there is, and options are added to it as before.
    """
    options = money(options_price)
    if gross_sales is None:
        base = money(unit_price or Decimal(0))
        unit = money(base + options)
        return base, options, unit, money(unit * quantity)
    total = money(gross_sales)
    per_unit = total / quantity if quantity else total
    base = money(max(per_unit - options, Decimal(0)))
    return base, options, money(base + options), total


async def _add_lines(db: AsyncSession, order: Order, agg: AggregatorOrder) -> int:
    """Write the order's lines from the aggregator's line-grain items, mapping each
    to a catalog product by name where one is found. Returns the count of lines
    left unmapped (product_id null — no stock moved for those).

    Aggregate-grain rows (a period window, no per-order breakdown) carry nothing to
    file as a line and are skipped. Called only on a freshly built order, so it
    never reads `order.items` (an async lazy-load on a new row) — it only adds.
    """
    items = await db.scalars(
        select(AggregatorOrderItem).where(
            AggregatorOrderItem.aggregator_order_id == agg.id,
            AggregatorOrderItem.grain == GRAIN_LINE,
        )
    )
    unmapped = 0
    for it in items:
        qty = int(it.quantity) if it.quantity is not None else 1
        # Resolve the product first so the modifier snapshot can fall back to this
        # product's own option tree when the global option map misses (scoped
        # quantity modifiers like "3 Pieces" carry the recipe).
        product_id, sku = await _match_product(db, agg.channel, it.item_name)
        if product_id is None:
            unmapped += 1
        mods = modifiers_from_json(it.modifiers)
        snapshot, opt_price = await _build_modifier_snapshot(
            db, agg.channel, mods, product_id=product_id
        )
        base_price, opt_price, unit_price, total = _line_prices(
            unit_price=it.unit_price,
            gross_sales=it.gross_sales,
            quantity=qty,
            options_price=opt_price,
        )
        db.add(
            OrderItem(
                order_id=order.id,
                product_id=product_id,
                product_name=it.item_name or "Item",
                product_sku=sku,
                product_translations={},
                quantity=qty,
                base_price=base_price,
                options_price=opt_price,
                unit_price=unit_price,
                total_price=total,
                selected_options_snapshot=snapshot,
                tax_amount=Decimal("0"),
            )
        )
    await db.flush()
    return unmapped


async def _all_line_amounts_known(db: AsyncSession, agg: AggregatorOrder) -> bool:
    """True when EVERY line-grain aggregator item carries a known amount.

    A single unpriced line (``amount_is_known`` False — a Talabat box the statement
    splits without per-line money, a Careem line the scrape dropped the price on)
    makes the summed ``order_items.total_price`` a PARTIAL undercount, because
    ``_add_lines`` writes ``total_price = 0`` for a null-priced line. Reconciling the
    header to that partial sum silently lowers a good total, so the line sum may only
    be trusted when nothing is unknown.
    """
    unknown = await db.scalar(
        select(func.count())
        .select_from(AggregatorOrderItem)
        .where(
            AggregatorOrderItem.aggregator_order_id == agg.id,
            AggregatorOrderItem.grain == GRAIN_LINE,
            AggregatorOrderItem.amount_is_known.is_(False),
        )
    )
    return not unknown


async def _reconcile_total_to_lines(
    db: AsyncSession, order: Order, agg: AggregatorOrder, *, vat_registered: bool = True
) -> None:
    """Reconcile a promoted order's money against the sum of its priced line items,
    per the channel's gross basis — the rule migration 198 encodes, made durable so
    a re-promote can never revert it.

    The scraped ``gross_sales`` promotion books as ``order.total`` means a different
    thing per channel, so this is NOT a channel-agnostic rewrite:

    * **Careem &c** (``gross_basis`` net-of-markup / plain customer total): the line
      items carry the true menu price the customer paid, and the scraped gross can
      undercut it (Careem's is net of its own markup — 168889697 read 63 for a 90
      menu order). RAISE the header to the line sum.
    * **Noon** (``gross_is_discounted_net``): the customer paid the lower net that
      ``gross_sales`` already gave us; the line sum is the pre-discount gross. KEEP
      the net total, set ``subtotal`` to the gross, and record ``gross − net`` as the
      discount — so ``subtotal − discount = total`` holds and a re-promote cannot
      re-inflate a genuinely discounted order.

    Two guards make this safe on partial data:

    * it does nothing unless EVERY line amount is known (``_all_line_amounts_known``)
      — otherwise the line sum is a partial undercount (F-AGG-1);
    * it NEVER LOWERS the header total — it acts only when ``line_sum > total`` — so a
      Talabat order whose lines carry no price (line sum 0), or any order already at
      or above its line sum, is left exactly as the scrape reported it.
    """
    if not await _all_line_amounts_known(db, agg):
        return
    line_sum = money(
        await db.scalar(
            select(func.coalesce(func.sum(OrderItem.total_price), 0)).where(
                OrderItem.order_id == order.id
            )
        )
        or Decimal("0")
    )
    # Only ever raise: never lower a header total to a (possibly partial) line sum.
    if line_sum <= 0 or line_sum <= order.total:
        return

    if policy.policy_for(agg.channel).gross_is_discounted_net:
        # Noon: keep the discounted net the customer paid; the gap is the discount.
        order.subtotal = line_sum
        order.discount_amount = line_sum - order.total
        return

    # Careem &c: the line sum is the menu price the customer paid — raise to it.
    if vat_registered:
        excl, vat = pos_pricing.split_inclusive_tax(line_sum, VAT_RATE)
    else:
        excl, vat = line_sum, Decimal("0")
    order.subtotal = line_sum
    order.total = line_sum
    order.total_excl_vat = excl
    order.vat_amount = vat
    order.vat_rate = VAT_RATE if vat > 0 else Decimal("0")


async def _stamp_vat_row(db: AsyncSession, order: Order) -> None:
    """(Re)state the order's single output-VAT row from its FINAL money.

    The VAT report sums ``order_taxes.amount``; the console and the P&L read
    ``orders.vat_amount``. They must agree. The row used to be written once, inline
    in the build, from the SCRAPED gross's VAT — computed before
    ``_reconcile_total_to_lines`` may have raised the header (Careem) — and the
    refresh path never restated it at all, so a reconciled or re-promoted order left
    ``order_taxes`` disagreeing with ``orders.vat_amount``. Writing it HERE, from the
    order's own reconciled ``vat_amount`` / ``total_excl_vat`` / ``vat_rate``, and
    calling it from BOTH the build and the refresh, keeps the two in lockstep.

    Idempotent: it clears the promotion-owned VAT row (``tax_id`` null, as both this
    path and the GrubOps ingest write it) before rewriting, so a re-promote never
    stacks a second row.
    """
    await db.execute(
        delete(OrderTax).where(OrderTax.order_id == order.id, OrderTax.tax_id.is_(None))
    )
    if order.vat_amount and order.vat_amount > 0:
        db.add(
            OrderTax(
                order_id=order.id,
                tax_id=None,
                name="VAT",
                rate=order.vat_rate,
                taxable_amount=order.total_excl_vat,
                amount=order.vat_amount,
            )
        )
    await db.flush()


async def _decrement_stock(db: AsyncSession, order_id) -> None:
    """Take the promoted sale off the shelf for its stock-tracked lines — the same
    rule the counter and GrubOps ingest use. Only `is_stock_product` products, only
    on creation; a cancellation restores it through `order_lifecycle._move_stock`,
    which recognises the aggregator source. Unmapped lines (null product_id) move no
    stock."""
    rows = (
        await db.execute(
            select(OrderItem.product_id, OrderItem.quantity).where(
                OrderItem.order_id == order_id,
                OrderItem.product_id.isnot(None),
            )
        )
    ).all()
    for product_id, quantity in rows:
        await db.execute(
            sql_update(Product)
            .where(Product.id == product_id, Product.is_stock_product.is_(True))
            .values(stock_quantity=Product.stock_quantity - quantity)
            .execution_options(synchronize_session=False)
        )


async def _drive_status(db: AsyncSession, order: Order, agg: AggregatorOrder) -> None:
    """Move the promoted order to the status the marketplace reports, through the
    one lifecycle door under an aggregator actor (so no POS/Foodics echo)."""
    target = _target_status(agg.channel, agg.status)
    if target is None:
        # Unknown status word — file it no further than confirmed rather than
        # guess it delivered or cancelled, and say so.
        logger.info(
            "promote %s %s: unmapped status %r — left at confirmed",
            agg.channel,
            agg.external_order_id,
            agg.status,
        )
        target = OrderStatusEnum.CONFIRMED

    if target == OrderStatusEnum.CANCELLED:
        # Record the marketplace's own cancellation reason regardless of what we
        # do with the status — it is display-only and true either way.
        reason = _cancel_reason(agg)
        if reason:
            order.aggregator_cancel_reason = reason

        if (refund := _refunded_after_delivery(agg)) == "partial":
            # Refunded in part after delivery: the sale stands. Stays (or climbs
            # to) delivered, and the refund is booked on `refunded_amount` by the
            # money fields (`_money_fields` / `_overlay_refund`), which net
            # revenue subtracts. Falls through to the ladder climb below.
            _set_cancellation_net(order, None)
            order.aggregator_cancel_reason = order.aggregator_cancel_reason or (
                "Partly refunded after delivery"
            )
            logger.info(
                "promote %s %s: cancelled after delivery with a partial refund "
                "(%s of %s) — kept delivered",
                agg.channel,
                agg.external_order_id,
                agg.refund_amount,
                agg.gross_sales,
            )
            target = OrderStatusEnum.DELIVERED
        else:
            # Cancelled — and booked at what the marketplace actually settled,
            # which is not always nothing. A Keeta customer-service cancellation
            # (`_provider_cancelled_but_paid`) or a Talabat order cancelled in
            # transit that it compensated pays the shop; a refund after delivery
            # can still charge it the commission. `marketplace_cancellation_net`
            # carries that signed figure to the P&L. This used to book Keeta's
            # paid cancellations `delivered` at the FULL gross (55 when Keeta
            # paid 37.42), and Talabat's as a cancellation worth nothing (it paid
            # 162 on four orders): neither was what the marketplace paid.
            provider_paid = _provider_cancelled_but_paid(agg)
            billed_without = await _keeta_billed_without(db, agg)
            net = _cancellation_net(
                agg, provider_paid=provider_paid, billed_without=billed_without
            )
            _set_cancellation_net(
                order,
                net,
                provisional=_cancellation_provisional(
                    agg, net, billed_without=billed_without
                ),
            )
            if refund == "full":
                order.aggregator_cancel_reason = (
                    order.aggregator_cancel_reason or _REFUNDED_AFTER_DELIVERY
                )
                # The customer had the food before the refund, so it left the
                # shelf. An order first seen after the refund was otherwise
                # cancelled straight from `created`: it never passed `confirmed`,
                # where consumption posts, and drew no stock (AGG-20261005-070,
                # AGG-20261008-080, AGG-20261010-043). Climb it to delivered first,
                # the same rungs an order seen before its refund has already
                # taken, so both arrive at "delivered, then cancelled".
                await _climb_ladder(db, order, agg, OrderStatusEnum.DELIVERED)
            inferred = await _delivered_by_safety_net(db, order, agg)
            with acting_as(StatusSourceEnum.AGGREGATOR, at=_rung_at(agg, target)):
                await order_lifecycle.transition(
                    db,
                    order,
                    target,
                    # A full refund after delivery, a cancellation the
                    # marketplace paid for after handover, or a `delivered` only
                    # our own safety net asserted may leave `delivered` (a
                    # relabel only — see `_FULL_REFUND_EXTRA_FROM`).
                    extra_from=(
                        _FULL_REFUND_EXTRA_FROM
                        if refund == "full" or provider_paid or inferred
                        else _CANCEL_EXTRA_FROM
                    ),
                    on_invalid="skip",
                )
            if order.status == OrderStatusEnum.CANCELLED:
                # Cancelled after the rider collected it and never delivered:
                # the box is coming back, with a return PIN the sales sweep read
                # from the portal. The backstop for the GrubOps trigger, and the
                # only path for a branch GrubOps does not own.
                from app.services.aggregators import marketplace_returns

                await marketplace_returns.record_from_scrape(db, order, agg)
            return
    else:
        _set_cancellation_net(order, None)

    await _climb_ladder(db, order, agg, target)


async def _climb_ladder(
    db: AsyncSession, order: Order, agg: AggregatorOrder, target: OrderStatusEnum
) -> None:
    """Advance the order one rung at a time up to `target`, never back down."""
    if target not in _LADDER:
        return
    target_idx = _LADDER.index(target)
    while True:
        try:
            current_idx = _LADDER.index(order.status)
        except ValueError:
            return  # off the ladder (already cancelled/delivered) — nothing to climb
        if current_idx >= target_idx:
            return
        rung = _LADDER[current_idx + 1]
        with acting_as(StatusSourceEnum.AGGREGATOR, at=_rung_at(agg, rung)):
            moved = await order_lifecycle.transition(db, order, rung, on_invalid="skip")
        if not moved:
            return


def _display_code(external_reference: str | None) -> str | None:
    """The short, driver-facing pickup code for a promotion-owned order.

    Promotion owns exactly the orders GrubOps never sees — the branches not on
    GrubTech (DSO/Al Karama on Keeta) — so unlike grubops `_driver_code` there is
    no console sequence number to read. This is that function's reference-only
    subset: a marketplace id that is already short and numeric IS the code
    (Noon "5717", Deliveroo "0037"); a long machine id — Keeta's 16-digit
    `orderViewId` — collapses to its last four, so the handoff ticket shows a
    short code instead of the whole string. `external_reference` still keeps the
    full marketplace id. Kept in step with grubops `_driver_code` rules 2 and 4.
    """
    ext = str(external_reference).strip() if external_reference else ""
    if not ext:
        return None
    if ext.isdigit() and len(ext) <= 6:
        return ext
    return ext[-4:]


async def _build_order(
    db: AsyncSession, agg: AggregatorOrder, label: str, *, draw_stock: bool
) -> Order:
    # The legal entity this branch's marketplace sales trade under — Fatema
    # (registered) for every branch today, so booking VAT is unchanged; a
    # non-registered aggregator config would zero it. The entity is frozen on
    # the order for the receipt/reports.
    entity = await tax_identity_service.resolve(
        db, branch_id=agg.branch_id, source=OrderSourceEnum.AGGREGATOR.value
    )
    entity_registered = tax_identity_service.is_vat_registered(entity)
    order = Order(
        order_number=await _order_number(db),
        user_id=None,
        email="",
        customer_name=agg.customer_name or None,
        customer_phone=agg.customer_phone or None,
        # The marketplace's delivery address, into the same JSONB column a website
        # order snapshots its address into, so the admin renders both the same way.
        shipping_address_snapshot=agg.customer_address or None,
        # The marketplace's own rider, into the same columns the GrubOps ingest
        # fills on a Barsha/Sharjah order — so a DSO/Karama promote-owned order
        # shows a driver on the packed screen too.
        aggregator_driver_name=agg.driver_name or None,
        aggregator_driver_phone=agg.driver_phone or None,
        aggregator_driver_status=agg.driver_status or None,
        aggregator_customer_is_member=agg.customer_is_member,
        locale="en",
        delivery_method="delivery",
        order_type="delivery",
        status=OrderStatusEnum.CREATED,
        source=OrderSourceEnum.AGGREGATOR.value,
        aggregator_channel=label,
        external_reference=agg.external_order_id,
        # Prefer the marketplace's own short code (Noon's `orderRef`) so the ticket
        # and the GrubOps-adopt lookup both see the value GrubTech quotes, not the
        # last-four of a long machine id.
        aggregator_display_code=_display_code(agg.display_ref or agg.external_order_id),
        branch_id=agg.branch_id,
        business_date=agg.business_date,
        # Marketplace orders are prepaid through the app — card, not cash. The
        # scrape carries no per-order cash/card flag (only the GrubOps push does,
        # via `aggregator_payment_type`), so a scrape-promoted order defaults to
        # card, the overwhelmingly common case. MM never touched the card either
        # way, so this is a reporting label, not a refund route.
        payment_method="card",
        # The MM order's `created_at` is the moment the order was placed on the
        # MARKETPLACE, not the moment promotion happened to file it here — so order
        # history and any "created" sort/report line up with the aggregator's own
        # timeline. `placed_at` is that moment; fall back to now only if the scrape
        # carried no timestamp.
        created_at=agg.placed_at or utcnow(),
        legal_entity_id=entity.id if entity is not None else None,
        **_money_fields(agg, vat_registered=entity_registered),
    )
    await order_numbers.add_with_fresh_number(db, order, _order_number)
    unmapped = await _add_lines(db, order, agg)
    if unmapped:
        logger.info(
            "promote %s %s: %d line(s) unmapped to a product — no stock moved for those",
            agg.channel,
            agg.external_order_id,
            unmapped,
        )
    await _reconcile_total_to_lines(db, order, agg, vat_registered=entity_registered)
    # Load the collection now: driving status to cancelled walks order.items in
    # `_move_stock`, and an async lazy-load there would be a MissingGreenlet.
    await db.refresh(order, ["items"])
    # Take the sale off the shelf for its stock-tracked lines. On creation only,
    # and ONLY for an order inside the near-realtime sales window (`draw_stock`):
    # promotion now reaches back over the wider settlement window to close the
    # payout→statement→line→order→mm chain, but drawing stock for weeks-old
    # backfilled orders would corrupt inventory (the stock left the shelf when
    # the order was fresh, not now). A cancellation status below restores it via
    # the lifecycle (net zero for an order that arrives already cancelled).
    if draw_stock:
        await _decrement_stock(db, order.id)
        # Record that this order is holding drawn-down stock, so a later
        # cancellation returns it and — the F-AGG-4 fix — an order filed WITHOUT a
        # draw (a weeks-old backfill, `draw_stock` False) never restocks inventory
        # it did not take. The `is_stock_product` guard on both stock directions
        # makes this harmless for an order with no stock-tracked lines.
        order.stock_drawn = True
    # The output-VAT row is (re)stated from the order's FINAL reconciled money — see
    # `_stamp_vat_row` — so `order_taxes` always agrees with `orders.vat_amount`.
    await _stamp_vat_row(db, order)
    await order_fees.stamp(db, order, **_actual_fee_overrides(agg))
    await _drive_status(db, order, agg)
    return order


def _unmasked(value: Any) -> bool:
    """True when `value` is present and NOT a marketplace-redacted placeholder.

    A redactable field (customer/rider name, phone, address) comes back as `***`
    once a marketplace redacts it; a JSONB address masks to `{"address": "***"}`.
    Mirrors the SQL-side `ingest._prefer_unmasked_update` check (`*` anywhere in the
    text form) so the fill-only backfill agrees with the never-downgrade upsert."""
    if not value:
        return False
    return "*" not in str(value)


def _with_provider_pin(
    existing: dict[str, Any] | None, incoming: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Add a valid marketplace pin without replacing an existing address.

    Marketplace text can be redacted after delivery, while its precise pin is
    still available. Keep the canonical address text verbatim and update only
    the coordinate pair.
    """
    coordinates = address_geocoding.coordinates(incoming)
    if coordinates is None:
        return existing
    latitude, longitude = coordinates
    merged = dict(existing or {})
    merged["latitude"] = float(latitude)
    merged["longitude"] = float(longitude)
    return merged


def _fill_scraped_contact(order: Order, agg: AggregatorOrder) -> None:
    """Fill-only backfill of the scraped customer + rider onto an MM order.

    Writes each field ONLY when the order has no value there yet, so a GrubOps-
    sourced order (Barsha/Sharjah — it carries its own customer/rider from GrubTech)
    is never overwritten, while an order first filed WITHOUT contact receives what
    the scrape has since captured. Two orders need that backfill: a standalone
    promoted before its channel exposed the customer (Keeta's `recipientInfo`,
    Noon's `customerInfo`), and — the case this helper was extracted to also cover —
    a GrubOps push that landed with an empty/masked customer, which the GrubOps-
    owned promotion path would otherwise link and leave blank forever. The
    `_PREFER_UNMASKED` upsert already keeps `agg.customer_*` at the best (unmasked)
    value ever seen, so a fill here is normally the real value. But a channel that
    only ever exposed the order masked (a Keeta order captured after its few-hour
    redaction, then re-ingested from stored raw by a backfill) has `agg.customer_*`
    == `***`, and writing that into a blank order is never useful — it just replaces
    "no data" with "redacted" and, being truthy, blocks the real value from ever
    filling in later. So skip a masked value here: leave the field blank until a
    real one is captured. `driver_status` is a plain lifecycle word, never masked.
    """
    if not order.customer_name and _unmasked(agg.customer_name):
        order.customer_name = agg.customer_name
    if not order.customer_phone and _unmasked(agg.customer_phone):
        order.customer_phone = agg.customer_phone
    if not order.shipping_address_snapshot and _unmasked(agg.customer_address):
        order.shipping_address_snapshot = agg.customer_address
    else:
        pinned = _with_provider_pin(
            order.shipping_address_snapshot, agg.customer_address
        )
        if pinned is not None and pinned != order.shipping_address_snapshot:
            order.shipping_address_snapshot = pinned
    # DA info: fill-only against a GrubOps-sourced order, which carries its own rider
    # from GrubTech and must not be overwritten.
    if not order.aggregator_driver_name and _unmasked(agg.driver_name):
        order.aggregator_driver_name = agg.driver_name
    if not order.aggregator_driver_phone and _unmasked(agg.driver_phone):
        order.aggregator_driver_phone = agg.driver_phone
    if not order.aggregator_driver_status and agg.driver_status:
        order.aggregator_driver_status = agg.driver_status
    # Loyalty membership (Talabat Pro): the marketplace's own flag wins, since
    # GrubOps sends none. Unlike the fill-only fields above it may correct a
    # stored value, but a channel that doesn't say (None) never clears one.
    if (
        agg.customer_is_member is not None
        and order.aggregator_customer_is_member != agg.customer_is_member
    ):
        order.aggregator_customer_is_member = agg.customer_is_member


async def _refresh_order(db: AsyncSession, order: Order, agg: AggregatorOrder) -> None:
    """Bring an already-promoted order back in line with the ledger — its money
    and status, in case the marketplace mutated the order after we first filed it."""
    entity = await tax_identity_service.resolve(
        db,
        branch_id=getattr(order, "branch_id", None),
        source=OrderSourceEnum.AGGREGATOR.value,
    )
    entity_registered = tax_identity_service.is_vat_registered(entity)
    for field, value in _money_fields(agg, vat_registered=entity_registered).items():
        setattr(order, field, value)
    tax_identity_service.stamp(order, entity)
    # The lines are the truth for the total (see helper); reapply after the scrape's
    # header money so a re-promote cannot revert a Careem order to its low gross or
    # re-inflate a discounted Noon order.
    await _reconcile_total_to_lines(db, order, agg, vat_registered=entity_registered)
    # Backfill the customer + rider the scraper captured onto an order first filed
    # without it — one promoted before its channel exposed the customer, or one this
    # pass converged onto by `(source, external_reference)`. Fill-only (see helper);
    # `_build_order` already sets these on a fresh promote.
    _fill_scraped_contact(order, agg)
    # If the marketplace's short customer code has since landed, correct the
    # pickup/display code first derived from the long id (its last-4), so the
    # ticket and any later GrubOps-adopt lookup see the value GrubTech quotes.
    if agg.display_ref:
        want = _display_code(agg.display_ref)
        if want and order.aggregator_display_code != want:
            order.aggregator_display_code = want
    # Correct the created_at of an order first filed before this rule (or one this
    # pass converged onto) to the marketplace placed_at, so historical rows line
    # up with the aggregator timeline too. Only when the scrape has a timestamp.
    if agg.placed_at is not None and order.created_at != agg.placed_at:
        order.created_at = agg.placed_at
    await db.flush()
    # Restate the VAT row from the refreshed, reconciled money too — the build path
    # is not the only one that moves the total (a late statement, a Careem raise, a
    # Noon discount can all land on a re-promote), and the VAT report must follow.
    await _stamp_vat_row(db, order)
    await order_fees.stamp(db, order, **_actual_fee_overrides(agg))
    await _drive_status(db, order, agg)


def _marketplace_line_ids(agg: AggregatorOrder) -> list[str]:
    """Ids a statement line might carry for this aggregator order.

    Deliveroo invoice CSV `Order ID` is detail `drn_id`, not `external_order_id`
    (sales `order_id`) and not `display_ref` (short `order_number`).
    """
    ids = [agg.external_order_id]
    if agg.display_ref:
        ids.append(agg.display_ref)
    raw = agg.raw if isinstance(getattr(agg, "raw", None), dict) else {}
    detail = raw.get("detail") if isinstance(raw.get("detail"), dict) else {}
    drn = str((detail or {}).get("drn_id") or raw.get("drn_id") or "").strip()
    if drn:
        ids.append(drn)
    return ids


async def _backfill_statement_lines(
    db: AsyncSession, channel: str, marketplace_ids: list[str] | str, mm_order_id
) -> None:
    """Link statement lines for the same marketplace ids to the MM order just
    promoted, so finance queries can join without a separate aggregator_order hop.
    Only touches rows that are still null — a row already linked by an earlier
    promotion or by a direct write is left as is."""
    ids = (
        [marketplace_ids]
        if isinstance(marketplace_ids, str)
        else [i for i in marketplace_ids if i]
    )
    if not ids:
        return
    await db.execute(
        sql_update(AggregatorStatementLine)
        .where(
            AggregatorStatementLine.channel == channel,
            AggregatorStatementLine.external_order_id.in_(ids),
            AggregatorStatementLine.mm_order_id.is_(None),
        )
        .values(mm_order_id=mm_order_id)
        .execution_options(synchronize_session=False)
    )


def _grubops_adopt_grace_elapsed(agg: AggregatorOrder) -> bool:
    """Whether enough time has passed that a still-absent GrubOps order means
    GrubOps will not ingest this order — so promotion may file a standalone —
    rather than merely that the aggregator and GrubOps ingests raced.

    Dated off the marketplace `placed_at` (tz-aware after ingest), falling back to
    the Dubai `business_date`. With neither, do not defer forever.
    """
    grace = timedelta(hours=max(settings.AGGREGATOR_GRUBOPS_ADOPT_GRACE_HOURS, 0))
    placed = agg.placed_at
    if placed is not None:
        if placed.tzinfo is None:  # defensive — ingest stamps Dubai, but guard
            placed = placed.replace(tzinfo=_TZ)
        return utcnow() - placed >= grace
    if agg.business_date:
        try:
            bd = datetime.strptime(agg.business_date, "%Y-%m-%d").replace(tzinfo=_TZ)
        except ValueError:
            return True
        return utcnow() - bd >= grace
    return True  # nothing to date it by — do not defer indefinitely


async def _stamp_promoted(
    db: AsyncSession, agg: AggregatorOrder, mm_order_id: Any
) -> None:
    """Record the promotion (`mm_order_id` + `promoted_at`) WITHOUT advancing
    `updated_at`.

    `updated_at` is the honest per-scrape change signal that the incremental promote
    (`updated_at > promoted_at`) and reconcile (`updated_at > reconciled_at`) cursors
    both key on — reconcile.py says so in as many words: "Promotion advances
    promoted_at, not updated_at." But `updated_at` carries `onupdate=utcnow`, so ANY
    ORM flush of a dirtied `aggregator_order` row bumps it to flush-time — a few
    hundred microseconds AFTER the `promoted_at` we just set. That makes
    `updated_at > promoted_at` true again the instant we promote, so every order
    re-selects on the very next sweep: a full re-promote AND re-reconcile of the
    whole ~30-day window every pass, pinning the box's CPU (F-AGG-11).

    A Core UPDATE that lists `updated_at` explicitly keeps `onupdate` from firing
    (it fills only columns absent from the SET clause), and `set_committed_value`
    mirrors the new values onto the in-memory object without marking it dirty — so
    the later `db.flush()` in `promote_order` emits no second UPDATE that would bump
    `updated_at` again.
    """
    now = utcnow()
    await db.execute(
        sql_update(AggregatorOrder)
        .where(AggregatorOrder.id == agg.id)
        # `updated_at=updated_at` is a no-op self-assignment that keeps the column IN
        # the SET clause — `onupdate` only fills columns that are ABSENT — so the value
        # is preserved rather than advanced to flush-time.
        .values(
            mm_order_id=mm_order_id,
            promoted_at=now,
            updated_at=AggregatorOrder.updated_at,
        )
    )
    # Mirror the promotion metadata onto the in-memory row so the rest of the pass
    # sees it — as ALREADY-committed values, never as dirty attributes: a dirty flush
    # would re-fire `onupdate=utcnow` on `updated_at` and undo the whole point above.
    if isinstance(agg, AggregatorOrder):
        set_committed_value(agg, "mm_order_id", mm_order_id)
        set_committed_value(agg, "promoted_at", now)
    else:  # unit-test stand-ins that are not ORM-mapped instances
        agg.mm_order_id = mm_order_id
        agg.promoted_at = now


async def promote_order(
    db: AsyncSession, agg: AggregatorOrder, *, draw_stock: bool = True
) -> Order | None:
    """Create or update the MM order for one aggregator order, honouring the
    per-branch ownership rules. Returns the MM order, or None when skipped.

    `draw_stock` gates the on-creation inventory decrement to the near-realtime
    sales window — a backfilled order (older than the sales lookback, promoted
    only to close the reconciliation chain) is filed without moving stock.
    """
    if agg.branch_id is None:
        return None  # cannot file an order without a branch

    # The one canonical spelling stored on `orders.aggregator_channel` — the
    # courier-catalog code — so this promotion writer and the GrubOps ingest agree
    # on the `(source, aggregator_channel, external_reference)` unique key and never
    # file the same sale twice (F-AGG-9). Was the GrubOps DISPLAY label, which
    # GrubTech could spell differently from the ingest ("Noon" vs "Noon Food").
    label = reconcile.canonical_channel_code(agg.channel) or agg.channel

    # Barsha/Sharjah: GrubOps/Foodics owns the order when it exists. Link to it so
    # the association is recorded, and never create it or touch its items/status
    # here. The one exception, and it is deliberate: once the marketplace settles
    # the order we overlay the ACTUAL commission / payment fee it charged onto the
    # order's fee columns (only those), because the GrubOps ingest could only
    # stamp the static configured-rate estimate and the real cut is what makes the
    # P&L honest. It is a null-guarded overlay — nothing happens until a statement
    # reports a figure — and the reconciliation recomputes its own modelled
    # estimate rather than reading these columns, so the variance check is not
    # blinded by the overlay.
    if await reconcile._branch_has_grubops(db, agg.branch_id):
        grubops_order = await reconcile._find_mm_order(
            db,
            agg.channel,
            agg.external_order_id,
            agg.display_ref,
            branch_id=agg.branch_id,
            business_date=agg.business_date,
        )
        if grubops_order is not None:
            await _stamp_promoted(db, agg, grubops_order.id)
            await _backfill_statement_lines(
                db, agg.channel, _marketplace_line_ids(agg), grubops_order.id
            )
            # Fill-only overlay of the scraped customer + rider. The GrubOps push
            # often lands with an empty (or masked) customer, and linking alone left
            # that order blank forever — the scrape captured the contact but only the
            # standalone path ever wrote it. Fill-only, so a GrubOps order that DID
            # carry its own customer/rider from GrubTech is untouched; this only
            # closes the gap where GrubTech gave us nothing and the scrape has it.
            _fill_scraped_contact(grubops_order, agg)
            if agg.commission_amount is not None or agg.payment_fee is not None:
                await order_fees.stamp(db, grubops_order, **_actual_fee_overrides(agg))
            # A scrape-discovered post-delivery reversal (Noon `outlet_adj`, a
            # Talabat vendor refund) is a fact the GrubOps push never carries —
            # like the actual fees just above — so overlay it onto the GrubOps-
            # owned order's `refunded_amount`, the field net revenue subtracts.
            _overlay_refund(grubops_order, agg)
            # Carry the terminal status the scrape reports. This is the one
            # deliberate exception to "never touch a GrubOps order's status here":
            # GrubOps' live push climbs the order only as far as out_for_delivery —
            # its "OrderCompleted" event means the parcel left the kitchen, and
            # GrubTech emits no delivered signal at all — so the final rung was
            # always meant to come from the channel scrape (see grubops_orders_
            # service: "DELIVERED is left for the channel to carry"). Without it,
            # an order the marketplace has since delivered (or cancelled) sits at
            # out_for_delivery forever even after its scrape says delivered.
            # Driven through the same lifecycle door and status vocabulary as a
            # promotion-owned order, under acting_as(AGGREGATOR) so nothing echoes
            # to POS/Foodics. Idempotent: _drive_status only ever advances up the
            # ladder and skips an invalid move, so the live push and a later scrape
            # converge rather than fight. `items` is loaded because a cancel status
            # walks them in `_move_stock`.
            await db.refresh(grubops_order, ["items"])
            await _drive_status(db, grubops_order, agg)
            await db.flush()
            await _record_fulfilment(db, grubops_order)
            return grubops_order
        # No MM order found — but does GrubOps have this order at all? A map row
        # whose `_create_order` FAILED carries `mm_order_id` NULL, so `_find_mm_order`
        # (which requires it non-null) misses it and the order looks un-ingested. It
        # is not: the map row means GrubOps owns the order, and filing a standalone
        # now duplicates it the moment the create starts succeeding. Defer to GrubOps
        # and surface the push error (a missing branch map, say) for a human to fix —
        # rather than heal a duplicate later (F-AGG-10).
        gmap = await reconcile._find_grubops_map(
            db, agg.channel, agg.external_order_id, agg.display_ref
        )
        # The exception is an order GrubOps listed but never served the detail of
        # (`detail_never_served`): GrubOps cannot make it, and deferring to it for
        # ever lost Talabat 3930593079 (80.00, 2026-10-02) from the books. Past the
        # same adopt grace as an order GrubOps never listed, file it here; should
        # GrubOps serve it after all, its create adopts this order (same channel,
        # branch, day and externalId) instead of filing a second.
        if gmap is not None and not (
            gmap.detail_never_served and _grubops_adopt_grace_elapsed(agg)
        ):
            logger.warning(
                "promote %s %s: GrubOps owns this order (map row %s) but has no MM "
                "order yet (last_push_error=%r) — deferring rather than filing a "
                "duplicate",
                agg.channel,
                agg.external_order_id,
                gmap.grubops_order_id,
                gmap.last_push_error,
            )
            return None

        # No GrubOps order found on a GrubOps branch. GrubOps is the source of
        # truth here, so filing a standalone now is how the same order gets filed
        # twice — promotion racing ahead of the GrubOps ingest, or ahead of the
        # short `display_ref` that convergence keys on. Defer within the grace
        # window and retry next tick (the incremental cursor re-selects this order
        # until it links). Only past the grace — GrubOps genuinely never took the
        # order — fall through and file a standalone as recovery.
        if not _grubops_adopt_grace_elapsed(agg):
            logger.info(
                "promote %s %s: GrubOps branch, no GrubOps order yet — deferring "
                "(within adopt grace) rather than filing a duplicate",
                agg.channel,
                agg.external_order_id,
            )
            return None
        logger.warning(
            "promote %s %s: GrubOps branch, no GrubOps order after %dh grace — "
            "filing a standalone; GrubOps appears not to have ingested this order",
            agg.channel,
            agg.external_order_id,
            settings.AGGREGATOR_GRUBOPS_ADOPT_GRACE_HOURS,
        )

    existing = await _find_convergence_order(db, agg)
    if existing is None:
        order = await _build_order(db, agg, label, draw_stock=draw_stock)
    else:
        await db.refresh(existing, ["items"])
        await _refresh_order(db, existing, agg)
        order = existing

    # File the promotion-owned order onto the register as a historical, settled
    # POS order — so it appears in the POS screens, POS reports and the daily
    # sales email exactly like a GrubOps-ingested order, with no distinction. This
    # is the promotion-owned branch (DSO/Karama and any aggregator-only sale); the
    # Barsha/Sharjah GrubOps-owned path returned above already attached the order.
    # Idempotent (guarded on the check number) and a no-op until the order is
    # terminal, so a still-in-progress order is filed on a later re-promote.
    await pos_order_service.attach_promoted_aggregator_order(
        db, order, placed_at=agg.placed_at, delivered_at=agg.delivered_at
    )

    await _stamp_promoted(db, agg, order.id)
    await db.flush()
    await _backfill_statement_lines(
        db, agg.channel, _marketplace_line_ids(agg), order.id
    )
    await _record_fulfilment(db, order)
    return order


async def _record_fulfilment(db: AsyncSession, order: Order) -> None:
    """Mirror the order's marketplace rider into the shared fulfilment tables
    (`order_deliveries` + `order_drivers`), so the details page shows one
    fulfilment section for every order type. Reads the order's own
    `aggregator_driver_*` columns — populated by _build_order/_refresh_order on the
    scrape path and by the GrubOps ingest on the matched path — so this one call
    covers both promotion exits. Best-effort: a fulfilment write must never fail a
    promotion (the money side is already done)."""
    try:
        await aggregator_fulfilment.record_aggregator_fulfilment(
            db,
            order,
            channel=getattr(order, "aggregator_channel", None),
            driver_name=getattr(order, "aggregator_driver_name", None),
            driver_phone=getattr(order, "aggregator_driver_phone", None),
            driver_status=getattr(order, "aggregator_driver_status", None),
            cancel_reason=getattr(order, "aggregator_cancel_reason", None),
            delivery_fee=getattr(order, "aggregator_delivery_fee", None),
        )
    except Exception:  # noqa: BLE001 — never fail a promotion on the fulfilment mirror
        logger.exception(
            "promote: could not mirror fulfilment for order %s",
            getattr(order, "order_number", "?"),
        )


async def promote_channel(
    db: AsyncSession,
    channel: str,
    *,
    since: date | None = None,
    commit_each: bool = False,
) -> int:
    """Promote the channel's recent new-or-changed orders. Returns MM orders touched.

    Windowed by business date to `AGGREGATOR_PROMOTE_LOOKBACK_DAYS`, which is
    SEPARATE from and wider than the sales lookback: a settlement statement posts
    days-to-weeks after the sale, and a statement line only links to its MM order
    once that order is promoted — so promotion has to reach back over the whole
    settlement window or the payout→statement→line→order→mm chain never closes for
    anything older than the sales window (this is why a 1-day promotion left every
    statement line unlinked). Stock, by contrast, is drawn only for orders inside
    the tight sales window (`draw_stock`) — a weeks-old backfill is filed for
    linkage without moving inventory. Incremental within the window, like
    `reconcile_channel`: an order is (re)promoted only when it has no `promoted_at`
    yet or its `updated_at` has advanced past it. Idempotent and safe to re-run —
    the convergence key means a re-run updates rather than duplicates. A single
    order's failure is logged and does not stop the pass.

    `since` (a Dubai business date) OVERRIDES the rolling lookback clip for a ranged
    backfill: `run_range` passes its own `from_date` so orders older than the
    30-day promote window still promote (F-AGG-8 — 831 Keeta orders sat permanently
    unpromotable because the daily clip never reached them). Stock is still gated to
    the tight sales window regardless, so an old backfill never moves inventory.

    `commit_each` commits after every order, for a caller that owns its session
    (the scheduler sweep, on `held_session`). See the line that does it.
    """
    today = datetime.now(_TZ).date()
    default_cutoff = (
        today - timedelta(days=max(settings.AGGREGATOR_PROMOTE_LOOKBACK_DAYS, 0))
    ).isoformat()
    cutoff = since.isoformat() if since is not None else default_cutoff
    #: Orders on or after this date still move stock; older promoted orders are
    #: linkage-only backfill.
    stock_cutoff = (
        today - timedelta(days=max(settings.AGGREGATOR_LOOKBACK_DAYS, 0))
    ).isoformat()
    orders = (
        await db.scalars(
            select(AggregatorOrder).where(
                AggregatorOrder.channel == channel,
                AggregatorOrder.branch_id.is_not(None),
                AggregatorOrder.business_date >= cutoff,
                or_(
                    AggregatorOrder.promoted_at.is_(None),
                    AggregatorOrder.updated_at > AggregatorOrder.promoted_at,
                ),
            )
        )
    ).all()
    count = 0
    for agg in orders:
        # A SAVEPOINT per order, so one order's failure rolls back just its own
        # writes and leaves the transaction usable for the rest — a bare try/except
        # cannot, because asyncpg aborts the WHOLE transaction on the first error and
        # every later order then fails "current transaction is aborted" (F-AGG-5).
        # A systemic error (dead connection, schema mismatch) is re-raised so the
        # run fails honestly rather than silently promoting nothing.
        try:
            async with db.begin_nested():
                draw_stock = (agg.business_date or "") >= stock_cutoff
                promoted = await promote_order(db, agg, draw_stock=draw_stock)
            if commit_each:
                # A service committing its caller's session, on purpose (convention
                # 2): promoting an order takes the order-write locks — its `orders`
                # row, the branch's check-number and inventory advisory locks —
                # and one transaction per channel held them until the whole pass
                # ended, minutes on a Keeta push, while counter sales, accepts and
                # closes queued behind them. Per order, like F-AGG-18. Safe: the
                # sweep's lock is session-level and survives the commit, and
                # promotion is idempotent if the pass dies part-way.
                await db.commit()
            if promoted is not None:
                count += 1
        except _isolation._SYSTEMIC_DB_ERRORS:
            raise
        except Exception:  # noqa: BLE001 — one order must not stop the pass
            logger.exception(
                "promote %s order %s failed", channel, agg.external_order_id
            )
    return count


async def autodeliver_stale_out_for_delivery(
    db: AsyncSession, *, older_than_hours: int
) -> int:
    """Book any aggregator order stranded in `out_for_delivery` past
    `older_than_hours` to `delivered`. Returns the number moved.

    The `delivered` rung for an aggregator order has ONE source — the channel
    scrape, via `_drive_status` — because the GrubOps live push climbs an order
    only to `out_for_delivery` and GrubTech emits no delivered signal. So an order
    the scrape never carries (Talabat's Report Builder export silently dropped a
    contiguous block of real orders on 2026-09-17; a channel dead through the whole
    settlement window) sits `out_for_delivery` forever — the re-promote cursor
    can't heal it because there is no `aggregator_order` row to re-promote.

    This is the backstop. Real marketplace deliveries complete in 1-2h, so an order
    still open after 8h was delivered and simply never carried; book it delivered.
    Driven through `order_lifecycle.transition` under `acting_as(AGGREGATOR)` — the
    exact door `_drive_status` uses — so it is idempotent with a later scrape
    (delivered→delivered is a no-op), fires no POS/Foodics echo, and takes the same
    register-close consequence. The delivered event is stamped ~1h after the order
    entered `out_for_delivery` (a best-effort delivery moment that keeps the order
    on its own business day rather than the sweep's), never in the future.

    `older_than_hours <= 0` disables it (returns 0). Per-order SAVEPOINT so one
    order's failure cannot abort the rest, mirroring `promote_channel`.
    """
    if older_than_hours <= 0:
        return 0
    now = utcnow()
    cutoff = now - timedelta(hours=older_than_hours)
    # When each still-open order ENTERED out_for_delivery: the latest such status
    # event's timestamp. Measuring from the rung (not `created_at`, the placed time)
    # is the honest "how long has it been out for delivery" — an order can reach the
    # rung hours after it was placed.
    ofd_at = (
        select(
            OrderStatusEvent.order_id,
            func.max(OrderStatusEvent.at).label("ofd_at"),
        )
        .where(OrderStatusEvent.status == OrderStatusEnum.OUT_FOR_DELIVERY.value)
        .group_by(OrderStatusEvent.order_id)
        .subquery()
    )
    orders = (
        await db.scalars(
            select(Order)
            .join(ofd_at, ofd_at.c.order_id == Order.id)
            .where(
                Order.source == OrderSourceEnum.AGGREGATOR.value,
                Order.status == OrderStatusEnum.OUT_FOR_DELIVERY,
                ofd_at.c.ofd_at < cutoff,
            )
            # A cancellation walks items in `_move_stock`; delivered does not, but
            # load them so the transition never lazy-loads under asyncpg.
            .options(selectinload(Order.items))
        )
    ).all()
    moved = 0
    for order in orders:
        # The rung time again, per order, to date the delivered event ~1h later —
        # clamped below `now` so a very recent rung never stamps the future.
        entered = await db.scalar(
            select(func.max(OrderStatusEvent.at)).where(
                OrderStatusEvent.order_id == order.id,
                OrderStatusEvent.status == OrderStatusEnum.OUT_FOR_DELIVERY.value,
            )
        )
        at = min(entered + timedelta(hours=1), now) if entered else now
        try:
            async with db.begin_nested():
                with acting_as(
                    StatusSourceEnum.AGGREGATOR,
                    actor_label=_AUTODELIVER_ACTOR,
                    note=(
                        f"safety net: stranded in out_for_delivery > {older_than_hours}h "
                        "with no delivered signal from the channel scrape"
                    ),
                    at=at,
                ):
                    booked = await order_lifecycle.transition(
                        db, order, OrderStatusEnum.DELIVERED, on_invalid="skip"
                    )
            if booked:
                moved += 1
                logger.info(
                    "auto-deliver: %s (%s %s) booked delivered after > %dh "
                    "out_for_delivery",
                    order.order_number,
                    order.aggregator_channel,
                    order.aggregator_display_code or order.external_reference or "?",
                    older_than_hours,
                )
        except _isolation._SYSTEMIC_DB_ERRORS:
            raise
        except Exception:  # noqa: BLE001 — one order must not stop the sweep
            logger.exception(
                "auto-deliver: failed to book %s delivered", order.order_number
            )
    return moved
