"""
Which courier carries an order, and what happens when the first choice will not.

Three couriers now book themselves — Lalamove, noon Send and Slider — and the
code that triggers a dispatch (an order being packed, an admin pressing
re-dispatch, a batch window closing) should not have to know which. Everything
provider-shaped lives here; the call sites just ask for the order to go out.

**noon Send is the preferred courier where a zone names it**, because on a bike
it is cheaper than Lalamove at every distance it can reach, surge included: AED
12 flat to 10 road km against Lalamove's `17 + 0.70/km`. Every order in such a
zone is offered to them — which customer placed it, and whether they were signed
in at all, decides nothing. It briefly did: while the integration was being
proved on production, a named allow-list was the only thing that let a real
order reach noon's fleet. That list is gone, and routing is the map's business
again.

One thing still stands between a `noon_send` zone and an actual noon Send task.
*The fallback.* noon Send caps a run at 15 km, cannot cross an emirate boundary,
and can simply have nobody free. Any of those is a refusal, and a refusal must
not strand a paid, packed order — so it books somebody else and records why:
the Slider bike first where the zone is priced between the two, then Lalamove.
The reverse does not apply: a Lalamove zone is never handed to noon Send,
because noon Send probably cannot reach it.

**Slider carries its own zones, for everyone.** A `slider` zone goes to Slider
whenever Slider is configured — routing is the map's business, like it is for
the other two, and which customer placed the order decides nothing. It briefly
did: while the integration was being proved on production a named allow-list was
the only thing that let a real order reach Slider's fleet. That list is gone.

One thing still stands between a `slider` zone and a Slider task, and it is the
same fallback the others have: an absent credential, or a refusal at booking,
must not strand a paid, packed order — so it drops to whoever carried that
ground before Slider, noon Send inside Sharjah (and anywhere the zone is priced
between the two) and Lalamove outside it, and records why.

Third-party zones fall through everything here untouched, exactly as before.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import NoInspectionAvailable
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import trading_hours
from app.core.alerting import capture_issue
from app.models.delivery_polygon import FulfilmentProviderEnum
from app.models.order import Order, OrderStatusEnum
from app.models.order_delivery import OrderDelivery, is_failed
from app.models.polygon_branch_fulfilment import PolygonBranchFulfilment
from app.services import branch_holiday_service, branch_hours_service
from app.services.couriers import lalamove_service, noon_send_service, slider_service

logger = logging.getLogger(__name__)

__all__ = [
    "FALLBACKS",
    "books_itself",
    "cancel",
    "carrier_for",
    "comparison_candidates",
    "effective_provider",
    "may_be_carried_by",
    "dispatch",
    "estimate_for_point",
    "is_enabled",
    "may_use_noon_send",
    "resolve_and_estimate",
]

LALAMOVE = FulfilmentProviderEnum.LALAMOVE.value
NOON_SEND = FulfilmentProviderEnum.NOON_SEND.value
SLIDER_BIKE = FulfilmentProviderEnum.SLIDER_BIKE.value
SLIDER_CAR = FulfilmentProviderEnum.SLIDER_CAR.value
THIRD_PARTY = FulfilmentProviderEnum.THIRD_PARTY.value

#: Slider's two tier-pinned providers. A zone naming either is Slider's — the
#: tier only decides which vehicle, not which courier — so the routing here
#: treats them together and `slider_service` is the one that cares about bike
#: versus car. (The bare legacy `slider` was retired in
#: `241_drop_legacy_slider`; its rows are now `slider_car`.)
SLIDER_PROVIDERS = frozenset({SLIDER_BIKE, SLIDER_CAR})

#: The one pair of couriers a single zone can be priced **live between**: noon
#: Send and a Slider **bike**. Both can carry the same short urban run — noon
#: Send on its flat rate card, a Slider bike on a live fare — and which is
#: cheaper flips from order to order (the card has a surge; the bike fare is a
#: live quote that swings well above the survey). Everywhere else the map's one
#: courier stands. **Lalamove is deliberately not a candidate**, here or in a
#: Slider car zone, even where its bike is cheaper (the owner's decision,
#: 2026-12-29): it is the courier of last resort. Ordered noon-first so a tie
#: resolves to it — noon Send makes no network call, cannot time out, and does
#: not spend Slider's rate limit.
_COMPARABLE_PAIR: tuple[str, str] = (NOON_SEND, SLIDER_BIKE)

#: How long to wait between re-tries of a single order's dispatch, one rung per
#: attempt. A failure that outlives the last rung stops retrying and goes on the
#: admin's needs-a-human list. (This used to live in `batching_service`, shared
#: with the batch-retry ladder; batching is gone and the single-order retry keeps
#: it here.)
RETRY_BACKOFF = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=45),
)


def books_itself(provider: str | None) -> bool:
    """Whether this provider is one we dispatch over an API."""
    return provider in {LALAMOVE, NOON_SEND} or provider in SLIDER_PROVIDERS


def is_enabled(provider: str | None) -> bool:
    """Whether the credentials for this provider are actually present."""
    if provider == NOON_SEND:
        return noon_send_service.is_enabled()
    if provider == LALAMOVE:
        return lalamove_service.is_enabled()
    if provider in SLIDER_PROVIDERS:
        return slider_service.is_enabled()
    return False


def may_use_noon_send(order: Order) -> tuple[bool, str | None]:
    """
    Whether this particular order is allowed onto noon Send, and why not.

    Only one thing can refuse now — no credentials — but the shape is kept:
    the reason is returned rather than logged and dropped, because "this went
    Lalamove even though the zone says noon Send" is otherwise invisible and
    looks like a bug. It is also where a future rule would go, and one caller
    already knows how to report whatever this says.
    """
    if not noon_send_service.is_enabled():
        return False, "noon Send is not configured"
    return True, None


#: preferred courier -> the couriers the **automatic** routing may hand an order
#: to instead, in the order it tries them.
#:
#: Not the same thing as `delivery_polygons.alternate_providers`, and the two
#: are deliberately separate. Alternates are where a *person* may move a stuck
#: order; this is where the code sends one on its own, with nobody watching. A
#: zone can reasonably allow a manual move somewhere the dispatcher would never
#: go by itself.
#:
#: Written down rather than left implicit in `_dispatch_once` because two other
#: places have to ask the same question without an order in hand: whether a run
#: booked with one courier is a run this zone's orders can ever be on. See
#: `may_be_carried_by`.
FALLBACKS: dict[str, tuple[str, ...]] = {
    # noon Send inside Sharjah, Lalamove outside it — where a Slider zone falls
    # when Slider is unconfigured or refuses at booking. The tier does not change
    # the fallback: neither a bike nor a car can be dispatched without Slider, so
    # both go to the courier that carried that ground before. (Upgrading a bike
    # to a car is a manual, human-only move — `fulfilment_reassignment` — not an
    # automatic fallback the dispatcher takes on its own.)
    SLIDER_BIKE: (NOON_SEND, LALAMOVE),
    SLIDER_CAR: (NOON_SEND, LALAMOVE),
    # noon Send cap a run at 20 km, cannot cross an emirate boundary, and can
    # simply have nobody free. The Slider bike comes first only in a zone priced
    # between the two (`_zone_couriers`); anywhere else it is Lalamove.
    NOON_SEND: (SLIDER_BIKE, LALAMOVE),
}


def may_be_carried_by(preferred: str | None, courier: str | None) -> bool:
    """
    Whether an order in a `preferred` zone can end up on `courier` by itself.

    The question a shared run has to ask about a zone. A run is one booking with
    one courier, so a zone may only ride one its orders can actually be carried
    by — and since `126` that is no longer the same as "the zone names this
    courier": every order in a Slider zone but the pilot account's is handed
    straight back to Lalamove, so a Lalamove run is exactly where they belong.
    """
    return courier == preferred or courier in FALLBACKS.get(preferred or "", ())


def carrier_for(order: Order, delivery: OrderDelivery) -> tuple[str, str | None]:
    """
    Who will actually carry this order, and why it is not the zone's choice.

    The zone decides for all three couriers now, and this is the thin adapter
    that reads an `Order` and an `OrderDelivery` and asks `effective_provider`
    the question in strings. The only time the answer is not the zone's own is a
    Slider zone with Slider unconfigured, which falls back to whoever carried
    that ground before — noon Send inside Sharjah, Lalamove outside it.

    That fallback is chosen from the **zone**, not the address, and by name.
    `Sharjah Core` was carved out of `Sharjah Central`, which is noon Send's; the
    Ajman, Dubai and Umm al-Quwain Slider zones were carved out of Lalamove's.
    The zone name is a statement about who used to carry this ground, which is
    exactly the question — where the address's `city` is a string a customer
    typed and can say "Dubai" for a pin in Sharjah. The address is consulted only
    for a delivery row too old to carry a zone name.

    Returns the provider to book and, when it is not the zone's, the reason.

    **One decision, asked in more than one place that must not disagree.**
    `_dispatch_once` asks who to book, and the fare quote and order-creation stamp
    have to reach the same verdict — a row stamped for one courier and dispatched
    on another parks the wrong error and prints the wrong carrier. So the core
    lives in `effective_provider`, which knows nothing about an `Order`, and this
    reads the two rows and calls it.
    """
    return effective_provider(
        delivery.provider,
        delivery.zone_name,
        # Read tolerantly with `getattr`: a non-Slider zone returns from
        # `effective_provider` before `city` is looked at, and some callers pass
        # an order carrying only an id and a number. Keeping the read lazy keeps
        # that true.
        city=str(
            (getattr(order, "shipping_address_snapshot", None) or {}).get("city") or ""
        ),
    )


def effective_provider(
    zone_provider: str | None,
    zone_name: str | None,
    *,
    city: str | None = None,
) -> tuple[str, str | None]:
    """
    The courier a zone actually resolves to, and why it is not the zone's own.

    Everything a Slider zone's fallback needs, expressed in strings rather than
    rows, so the one decision can be asked at dispatch (`carrier_for`), at the
    fare quote (`estimate_for_point`) and at order creation — where the answer
    must agree or the customer is shown one courier, charged against a second
    and delivered by a third.

    A non-Slider zone passes straight through: the map decides for the other two
    couriers and nothing here changes that. A Slider zone is Slider's whenever
    Slider is configured; only an absent credential falls back — to noon Send
    inside Sharjah, Lalamove outside it — the same "unconfigured is a fallback,
    never an outage" contract the other two couriers have.

    `city` is consulted only for that fallback on a Slider zone with no name to
    read, which in practice is a delivery row too old to carry one: the zone name
    is a statement about who used to carry this ground and is trusted first,
    where the address's `city` is a string a customer typed and can say "Dubai"
    for a pin in Sharjah. Every zone name begins with its emirate by
    construction, so the fare quote — which has a name but no address — needs no
    `city` at all.
    """
    if zone_provider not in SLIDER_PROVIDERS:
        return zone_provider, None

    if slider_service.is_enabled():
        # The zone's own tier, unchanged — `slider_bike` stays `slider_bike`. The
        # vehicle is `slider_service`'s business; this only decides the courier.
        return zone_provider, None

    # The same contract the other two have: an absent credential is a fallback,
    # never an outage.
    return (
        NOON_SEND if _is_sharjah_ground(zone_name, city) else LALAMOVE
    ), "Slider is not configured"


def _was_noon_send_ground(order: Order, delivery: OrderDelivery) -> bool:
    """Whether this drop is in Sharjah, and so was noon Send's before Slider."""
    return _is_sharjah_ground(
        delivery.zone_name,
        str((order.shipping_address_snapshot or {}).get("city") or ""),
    )


def _is_sharjah_ground(zone_name: str | None, city: str | None) -> bool:
    """
    Whether this drop is in Sharjah, and so was noon Send's before Slider.

    The zone name wins where there is one — it is the statement about who used
    to carry this ground, which is exactly the question — and the customer-typed
    `city` is the fallback for a row too old to carry a name.
    """
    zone = (zone_name or "").strip().lower()
    if zone:
        return zone.startswith("sharjah")
    return (city or "").strip().lower().startswith("sharjah")


# ── dispatch ──────────────────────────────────────────────────────────────────


async def dispatch(
    db: AsyncSession, order: Order, *, lock: bool = True
) -> OrderDelivery | None:
    """
    Send one order out, on whichever courier its zone named.

    Returns the delivery row, whatever happened to it. A failure is written to
    `last_error` and returned quietly rather than raised: the order is already
    paid for, and refusing to change its status because a courier is unreachable
    helps nobody.

    **This is also the one place that records whether it worked.** The provider
    modules write `last_error` and know nothing about retries; the ladder is
    applied here, once, on the way out — so a rung cannot be skipped by whichever
    provider happened to answer, and a fallback (noon Send → Slider → Lalamove
    included) counts as the single attempt it is rather than several.

    **And the one place that serialises two dispatches of the same order.** The
    row is read `FOR UPDATE` (F-COU-3): the admin Dispatch button took no lock,
    so two admins — or an admin and the retry sweep — could each read an unbooked
    row and each book a courier for one cake. Held against a concurrent caller,
    the second waits, re-reads the row the first one booked, and the already-booked
    guard in `_dispatch_once` returns it untouched. `lock=False` is the opt-out
    for a caller that must not take the lock here: `retry_failed_dispatches`
    already holds one on this row and has in-memory writes a refresh would undo,
    and the `packed` consequence re-enters with the row already loaded.
    """
    delivery = await _delivery_for_dispatch(db, order.id, lock=lock)
    if delivery is None or not books_itself(delivery.provider):
        return delivery

    # The gift recipient drives the courier drop-off contact
    # (`address_format.delivery_contact`), which reads `order.receiver` only when
    # it is loaded — a lazy relationship access on an async order is a
    # `MissingGreenlet`, not a query. Callers reach dispatch with the order
    # loaded any number of ways, so it is guaranteed here rather than at each.
    await _ensure_receiver_loaded(db, order)

    return await _record_outcome(db, order, await _dispatch_once(db, order, delivery))


async def enqueue_for_dispatch(db: AsyncSession, order: Order) -> OrderDelivery | None:
    """
    Mark this order's delivery due for the scheduler to book, without calling a
    courier here.

    The booking spends real money and commits the session on the way out
    (`lalamove_service.dispatch_order`, and its noon Send / Slider siblings, all
    `db.commit()` because a driver has been engaged outside our transaction and
    cannot be rolled back with it). Inside a request that is *confirming* an
    order that commit is a trap: the payment webhook still owes its dedup row and
    the confirmation email their own commit, so a booking here flushes a
    half-finished handler to disk, and anything that fails afterwards leaves the
    dedup row committed — Stripe's retry is discarded as a duplicate and the
    email never goes (F-ORD-8).

    So confirmation enqueues instead of booking. The delivery is stamped due
    *now* and left with no `courier_order_id`, which is exactly the shape
    `retry_failed_dispatches` sweeps up — it re-reads the row `FOR UPDATE SKIP
    LOCKED` on its own session, on the very next delivery-scheduler tick, and
    books the courier there, after this request has safely committed. The
    register was already told inline (`arrival_service.land` transitions to
    `arrived_at_pos` before it calls this), so only the van waits for the tick,
    not the kitchen.

    Returns the row (untouched for an order no courier books itself, or one
    already out with a driver), so a caller can log what it queued.
    """
    delivery = await _delivery_for_dispatch(db, order.id, lock=False)
    if delivery is None or not books_itself(delivery.provider):
        return delivery
    # Already out with a live booking — the same guard `_dispatch_once` applies.
    # A terminal-and-failed id is not a booking, so a re-confirm of a rejected
    # order still re-queues.
    if delivery.courier_order_id and not is_failed(
        delivery.provider, delivery.courier_status
    ):
        return delivery
    delivery.next_attempt_at = datetime.now(timezone.utc)
    return delivery


async def _ensure_receiver_loaded(db: AsyncSession, order: Order) -> None:
    """Load `order.receiver` if the caller's order load did not.

    Mirrors `order_service._ensure_items_loaded`: a transient/pending order (the
    POS path, a hand-built test order) has no identity to refresh and its
    relationship is already real, and an already-loaded one is left untouched. A
    stand-in that is not an ORM instance at all (a test's `SimpleNamespace`) has
    nothing to load and is skipped.
    """
    try:
        state = sa_inspect(order)
    except NoInspectionAvailable:
        return
    if state.transient or state.pending:
        return
    if "receiver" in state.unloaded:
        await db.refresh(order, ["receiver"])


async def _delivery_for_dispatch(
    db: AsyncSession, order_id: uuid.UUID, *, lock: bool
) -> OrderDelivery | None:
    """
    This order's delivery row, optionally held against a concurrent dispatch.

    `FOR UPDATE` is what makes two dispatches of one order safe (F-COU-3): the
    second waits until the first commits, then reads the booked row rather than
    an unbooked snapshot of it. `populate_existing` because the row is usually
    already in the session's identity map — from `record_order_delivery` at
    checkout or the order load a moment earlier — and a lock that returned those
    stale attributes would defeat the re-check it exists for. It mirrors the
    pattern `fulfilment_reassignment._locked` and the inventory services use.
    """
    statement = select(OrderDelivery).where(OrderDelivery.order_id == order_id)
    if lock:
        statement = statement.with_for_update().execution_options(
            populate_existing=True
        )
    return (await db.execute(statement)).scalars().first()


def _note_auto_fallback(
    order: Order,
    delivery: OrderDelivery,
    *,
    zone_provider: str | None,
    carrier: str,
    reason: str | None,
    map_provider: str | None = None,
) -> None:
    """Record and raise the alarm that automatic dispatch left the zone's courier.

    The fallback booking still succeeds, so this must **not** reach `last_error`,
    which drives `needs_attention` — it would put every gated order on the
    admin's needs-a-human list. It goes to two places that a success does not
    poison: `fallback_reason`, the durable copy of the log line, and a
    fingerprinted Sentry warning.

    Both exist because this was silent. A Slider account whose prepaid wallet
    could not cover a real fare returned 402 on every booking; every Slider order
    dropped to Lalamove; `last_error` was cleared by the Lalamove booking that
    worked; and nothing said Slider had stopped carrying anything. The log line
    alone was an INFO nobody reads. The fingerprint groups a recurring condition
    into one alertable issue rather than one event per order — "Slider is falling
    back to Lalamove" is the thing worth waking up for.

    `zone_provider` is the courier that refused, read off the row; in a zone
    priced between two couriers that is whichever won, not necessarily the one
    the map names. `map_provider` is the map's, so the log can say both.
    """
    delivery.fallback_reason = reason
    logger.info(
        "Order %s was for %s (zone courier: %s) and is going by %s: %s",
        order.order_number,
        zone_provider,
        map_provider or zone_provider,
        carrier,
        reason,
    )
    capture_issue(
        f"Courier auto-fallback: {zone_provider} → {carrier} ({reason})",
        level="warning",
        fingerprint=["courier-auto-fallback", zone_provider or "?", carrier],
        tags={
            "order_number": order.order_number,
            "zone_provider": zone_provider or "",
            "map_provider": map_provider or zone_provider or "",
            "carrier": carrier,
        },
    )


def _flip_provider(delivery: OrderDelivery, new_provider: str) -> None:
    """Move a row to a different courier, leaving no foreign booking on it.

    A flip only ever happens after the already-booked guard in `_dispatch_once`
    has let the row through, so any `courier_order_id` still on it is a *dead*
    booking from the courier the zone named — terminal-and-failed, by that guard.
    Left in place it is worse than useless (F-COU-7): the next courier's
    `dispatch_order` reads the foreign `courier_status` against its own
    vocabulary — Slider's `cancelled` is not Lalamove's `CANCELED`, so
    `is_failed` reads it as a *live* booking — and short-circuits to a silent
    "success", which `_record_outcome` then treats as a booking: it clears the
    retry ladder and stamps the order packed with no courier actually engaged.

    So the dead id is archived and the three courier-verbatim columns are nulled
    before the provider changes, exactly as `fulfilment_reassignment._release`
    does for a manual move. Deduped, so a flip that re-books the same courier a
    second time does not list one id twice.
    """
    if delivery.courier_order_id:
        previous = list(delivery.previous_courier_order_ids or [])
        if delivery.courier_order_id not in previous:
            previous.append(delivery.courier_order_id)
        delivery.previous_courier_order_ids = previous
        delivery.courier_order_id = None
        delivery.courier_status = None
        delivery.courier_previous_status = None
    delivery.provider = new_provider


@dataclass(frozen=True)
class ZoneCouriers:
    """What the map says about who serves a zone, from this order's kitchen."""

    provider: str | None = None
    #: Priced between noon Send and a Slider bike, so each is the other's first
    #: stand-in, ahead of Lalamove.
    compares_pair: bool = False


async def _zone_couriers(
    db: AsyncSession, order: Order, delivery: OrderDelivery
) -> ZoneCouriers:
    """
    The couriers this order's zone names, from the kitchen that is making it.

    The row cannot answer this: `delivery.provider` is whoever *won* the checkout
    comparison, so a Slider zone that noon Send priced lower reads as noon's. Per
    kitchen rather than off the polygon, because a second kitchen's run to the
    same zone has its own courier and its own alternates.

    An order a person has moved (`original_provider`) never reports a pair. They
    may have moved it off the very courier the pair would hand it back to.
    """
    if delivery.polygon_id is None or order.branch_id is None:
        return ZoneCouriers()
    row = (
        await db.execute(
            select(
                PolygonBranchFulfilment.fulfilment_provider,
                PolygonBranchFulfilment.alternate_providers,
            ).where(
                PolygonBranchFulfilment.polygon_id == delivery.polygon_id,
                PolygonBranchFulfilment.branch_id == order.branch_id,
            )
        )
    ).first()
    if row is None:
        return ZoneCouriers()
    provider, alternates = row
    return ZoneCouriers(
        provider=provider,
        compares_pair=(
            delivery.original_provider is None
            and comparison_candidates(provider, alternates) is not None
        ),
    )


async def _try_slider(
    db: AsyncSession, order: Order
) -> tuple[OrderDelivery | None, str | None]:
    """Offer the order to Slider: `(row, None)` if they have it, else `(None, why)`.

    "Have it" includes a create they never confirmed. No answer is not a no
    (MM-20261031-003): Slider created that delivery three seconds before our wait
    ran out, and falling through booked Lalamove on top of it.
    """
    allowed, refusal = await slider_service.may_serve(db, order)
    if not allowed:
        return None, refusal
    result = await slider_service.dispatch_order(db, order)
    if result is None:
        return None, "Slider failed"
    if result.courier_order_id or slider_service.is_awaiting_confirmation(result):
        return result, None
    return None, result.last_error or "Slider failed"


async def _book_lalamove(
    db: AsyncSession,
    order: Order,
    delivery: OrderDelivery,
    zone: ZoneCouriers | None,
) -> OrderDelivery | None:
    """
    The last resort, on the vehicle the order was already going to travel on.

    A zone whose own courier is noon Send or a Slider bike sends its orders by
    bike, so Lalamove's cheaper bike is a like-for-like stand-in. A Slider car
    zone gets a car, and so does anything the map cannot vouch for: no zone, or
    an order somebody moved by hand, perhaps because the box is too big.

    Read off the map and not the row, which says `lalamove` by now and says so
    again on every retry. A booking still on the row here is a Lalamove one that
    ended without a delivery, most often a bike nobody took, so the next is a car.
    """
    zone = zone or await _zone_couriers(db, order, delivery)
    by_bike = (
        zone.provider in _COMPARABLE_PAIR
        and delivery.original_provider is None
        and not delivery.courier_order_id
    )
    return await lalamove_service.dispatch_order(
        db,
        order,
        service_type=lalamove_service.BIKE_SERVICE_TYPE if by_bike else None,
    )


async def _dispatch_once(
    db: AsyncSession, order: Order, delivery: OrderDelivery
) -> OrderDelivery | None:
    """One attempt, on whichever courier ends up carrying it."""
    # The one already-booked guard, for every courier (F-COU-1). A successful
    # booking stamps the order `packed`, whose consequence re-enters `dispatch`,
    # so the happy path arrives here a second time on a row that already has a
    # courier — and without this every noon Send and Slider order booked twice,
    # a second driver to one cake. (Lalamove alone was safe, by the local copy of
    # this check in `lalamove_service.dispatch_order`.) A *failed* booking is not
    # a booking: the row keeps a `courier_order_id` from an earlier attempt only
    # when that attempt was not terminal-and-failed, so a re-dispatch of a
    # rejected order still gets through. Read `FOR UPDATE` in `dispatch`, this is
    # also where the second of two racing dispatches turns back.
    if delivery.courier_order_id and not is_failed(
        delivery.provider, delivery.courier_status
    ):
        return delivery
    # The same guard for a booking Slider may have made and not confirmed: asking
    # again — Slider or anyone else — could send a second rider. Slider's own
    # push completes it; a person moves it if that never comes.
    if slider_service.is_awaiting_confirmation(delivery):
        return delivery

    # Cleared before the attempt, so a re-dispatch that now succeeds on the
    # zone's own courier leaves no stale "fell back" note behind. Set again below
    # only if this attempt actually falls back.
    delivery.fallback_reason = None
    carrier, gated = carrier_for(order, delivery)
    # What the map says about this zone, read only once somebody has refused.
    zone: ZoneCouriers | None = None
    slider_refused = False

    if carrier in SLIDER_PROVIDERS:
        booked, gated = await _try_slider(db, order)
        if booked is not None:
            return booked
        slider_refused = True
        zone = await _zone_couriers(db, order, delivery)
        # Slider publishes no serviceability endpoint, so an address outside
        # their area is only ever discovered here. Falling through rather than
        # reporting it is what stops that discovery stranding a paid order.
        carrier = (
            NOON_SEND
            if zone.compares_pair or _was_noon_send_ground(order, delivery)
            else LALAMOVE
        )

    if gated is not None:
        # A swap the zone did not choose. The reason goes to the log and **not**
        # to `last_error`: a booking that succeeded is not a problem, and
        # `last_error` drives `needs_attention`, so filling it here would put
        # every gated order on the admin's needs-a-human list.
        #
        # And **not** to `original_provider` either, which is the same rule the
        # noon Send fallback below already follows. That column means "a human
        # moved this order", and three separate things read it that way: the
        # admin prints "moved from X" beside the courier, `allowed_targets`
        # treats it as the map's own choice when there is no zone to ask, and
        # `fulfilment_service._estimate` reads it as "this order was written
        # against a third-party zone" and answers tomorrow-before-10-PM instead
        # of an hour. Setting it here would put a hand-moved badge and a
        # next-day promise on every Dubai order in a Slider zone — which is to
        # say on almost all of them, since the gate hands almost all of them
        # back.
        #
        # What makes the swap visible is the same thing that makes the noon Send
        # one visible: the zone says one courier and the row says another, and
        # `_note_auto_fallback` is the explanation — a durable `fallback_reason`
        # and a Sentry warning, because the log line alone let an unfunded Slider
        # wallet route every order to Lalamove with nothing red anywhere.
        _note_auto_fallback(
            order,
            delivery,
            zone_provider=delivery.provider,
            carrier=carrier,
            reason=gated,
            map_provider=zone.provider if zone else None,
        )
        # Clears any dead booking the zone's own courier left on the row before
        # the courier changes (F-COU-7) — otherwise the new courier's dispatch
        # reads the foreign status as live and short-circuits.
        _flip_provider(delivery, carrier)

    # The zone decides for the rest, and nothing else does. A `lalamove` zone is
    # never offered to noon Send — their fleet probably cannot reach it.
    if carrier != NOON_SEND:
        return await _book_lalamove(db, order, delivery, zone)

    allowed, reason = may_use_noon_send(order)
    if allowed:
        in_range, out_of_range = await noon_send_service.may_serve(db, order)
        if in_range:
            result = await noon_send_service.dispatch_order(db, order)
            if result is not None and result.courier_order_id:
                return result
            reason = result.last_error if result is not None else "noon Send failed"
        else:
            reason = out_of_range

    zone = zone or await _zone_couriers(db, order, delivery)

    # A zone priced between noon Send and a Slider bike has a second courier who
    # serves this ground, and noon Send having won on price does not change that.
    # Asked before Lalamove, unless Slider has already refused this attempt.
    # MM-20261229-001: a Slider zone, noon Send AED 2 cheaper that evening, one
    # 403 from noon — and the order went to Lalamove with Slider never asked.
    if zone.compares_pair and not slider_refused and slider_service.is_enabled():
        _note_auto_fallback(
            order,
            delivery,
            zone_provider=NOON_SEND,
            carrier=SLIDER_BIKE,
            reason=reason,
            map_provider=zone.provider,
        )
        # Before the booking, not after: `slider_service` reads the vehicle off
        # the row, and a create nobody confirmed is only held for Slider's push
        # when the row says it is Slider's.
        _flip_provider(delivery, SLIDER_BIKE)
        booked, refusal = await _try_slider(db, order)
        if booked is not None:
            return booked
        reason = f"{reason}; {refusal}"

    # Either noon Send would not take it or was not allowed to. The order still
    # has to travel, so it travels with the courier that has no such limits, and
    # the row records honestly who ended up carrying it.
    #
    # The reason goes to `fallback_reason` and a Sentry warning rather than to
    # `last_error`, because a booking that succeeded is not a problem:
    # `last_error` drives `needs_attention` and filling it here would put every
    # fallback on the admin's needs-a-human list. A `noon_send` zone showing a
    # `lalamove` delivery is the signal, and `_note_auto_fallback` is the
    # explanation.
    _note_auto_fallback(
        order,
        delivery,
        zone_provider=NOON_SEND,
        carrier=LALAMOVE,
        reason=reason,
        map_provider=zone.provider,
    )
    # Clears any dead noon Send booking off the row before the courier changes
    # (F-COU-7), so Lalamove's dispatch does not read a foreign status as live.
    _flip_provider(delivery, LALAMOVE)
    return await _book_lalamove(db, order, delivery, zone)


# ── retry ─────────────────────────────────────────────────────────────────────


async def _record_outcome(
    db: AsyncSession, order: Order, delivery: OrderDelivery | None
) -> OrderDelivery | None:
    """
    Whether anything will happen to this order on its own, written down.

    Called on the way out of every dispatch, including the ones that worked. A
    success that did not clear the counter would have the next failure start
    three rungs up the ladder and give up almost immediately.
    """
    if delivery is None:
        return None

    if delivery.courier_order_id and not delivery.last_error:
        delivery.dispatch_attempts = 0
        delivery.next_attempt_at = None
        # Imported here rather than at the top: it imports this module.
        from app.services.orders import order_service

        # A driver has been called for this box, which is the closest thing to
        # "packed" that anybody now says out loud — the press that used to say
        # it is gone from the register.
        await order_service.stamp_packed(
            db, order, note=f"{delivery.provider} booking accepted"
        )
        return delivery

    if slider_service.is_awaiting_confirmation(delivery):
        # Not a failure to retry: a second create could be a second rider. It
        # waits for Slider's push, and stays on the needs-attention list (its
        # `last_error`, no `next_attempt_at`) until that push clears it.
        delivery.next_attempt_at = None
        return delivery

    if not delivery.last_error:
        # Neither booked nor failed: the provider declined to act at all, which
        # is what a re-dispatch of an order already out with a driver does.
        # Nothing to schedule and nothing to clear.
        return delivery

    # The branch's own hours, not a default pair, because the whole point of the
    # kitchen-hours cutoff is that this particular counter will be dark. A
    # primary-key get rather than `resolve_pickup`: the zone's fallback logic is
    # for deciding where a driver collects from, and all this needs is two
    # strings off a row the session has usually already loaded.
    branch_id = getattr(order, "branch_id", None)
    sched = await branch_hours_service.schedule(db, branch_id) if branch_id else None
    today = trading_hours.local(datetime.now(timezone.utc)).date()
    # `window_for`, not `effective_window`: the latter falls forward to the next
    # open day, so on a closed day it would hand back *that* day's hours and a
    # retry could be scheduled onto a shut shop. The closed days go to `_retry_at`
    # too, so a holiday shuts the retry the same way an after-close does — a
    # driver sent to a dark counter on Eid is the same failure as one at 00:05
    # (F-COU-13). `closed_dates_for` also folds the weekly non-trading days.
    window = branch_hours_service.window_for(sched, today)
    opens_at, closes_at = window if window else ("00:00", "23:59")
    closed_dates = (
        await branch_holiday_service.closed_dates_for(db, branch_id, today=today)
        if branch_id
        else frozenset()
    )
    # `or 0` because the column default is applied by the database at INSERT: a
    # delivery row built in memory and not yet flushed still reads None, and a
    # dispatch can be attempted on one — the checkout writes the row and the
    # register accepts the order inside the same request.
    delivery.dispatch_attempts = (delivery.dispatch_attempts or 0) + 1
    delivery.next_attempt_at = _retry_at(
        delivery, opens_at=opens_at, closes_at=closes_at, closed_dates=closed_dates
    )
    if delivery.next_attempt_at is None:
        logger.warning(
            "Dispatch for delivery %s failed after %s attempt(s) and needs a human: %s",
            delivery.id,
            delivery.dispatch_attempts,
            delivery.last_error,
        )
    else:
        logger.info(
            "Dispatch for delivery %s failed (attempt %s); retrying at %s",
            delivery.id,
            delivery.dispatch_attempts,
            delivery.next_attempt_at.isoformat(),
        )
    return delivery


def _retry_at(
    delivery: OrderDelivery,
    *,
    now: datetime | None = None,
    opens_at: str = "00:00",
    closes_at: str = "23:59",
    closed_dates: frozenset[str] = frozenset(),
) -> datetime | None:
    """
    When to ask again, or None for "not on its own".

    Two things end it. Running out of rungs (`RETRY_BACKOFF`), which means the
    failure has outlived the kind of problem that fixes itself. And landing when
    the kitchen is shut — the driver collects from a physical counter, and a
    booking made at 00:05 for something that failed at 23:00, or one that lands
    on a branch holiday, sends somebody to a dark shop. `closed_dates` makes the
    holiday count the same as the after-close (F-COU-13).
    """
    if delivery.dispatch_attempts > len(RETRY_BACKOFF):
        return None
    moment = now or datetime.now(timezone.utc)
    when = moment + RETRY_BACKOFF[delivery.dispatch_attempts - 1]
    if not trading_hours.is_open(when, opens_at, closes_at, closed_dates):
        return None
    return when


#: The statuses an order can be in and still want a driver. Anything else has
#: either already travelled or stopped being a delivery. `undelivered` is
#: deliberately not here: a failed handover ends in a refund conversation a
#: person starts, not a second unattended van for an order somebody wrote off.
_RETRYABLE_STATUSES = {
    OrderStatusEnum.CONFIRMED,
    OrderStatusEnum.ARRIVED_AT_POS,
    OrderStatusEnum.PACKED,
}


async def retry_failed_dispatches(db: AsyncSession, *, limit: int = 20) -> list:
    """
    Re-dispatch every order whose retry has fallen due.

    An order that failed to book a courier is left with a `next_attempt_at` and
    no `courier_order_id` by `_record_outcome`; the retry ladder (`_retry_at`)
    set the time. This sweep asks again rather than leaving it for a human to
    spot a red box on an admin screen — MM-20260815-001 waited six hours on an
    error a deploy had fixed in twenty-six minutes. It runs on its own session
    in the delivery scheduler.
    """
    now = datetime.now(timezone.utc)
    due = (
        (
            await db.execute(
                select(OrderDelivery)
                .where(
                    OrderDelivery.next_attempt_at.isnot(None),
                    OrderDelivery.next_attempt_at <= now,
                    OrderDelivery.courier_order_id.is_(None),
                )
                .order_by(OrderDelivery.next_attempt_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )

    retried: list = []
    for delivery in due:
        order = await db.get(Order, delivery.order_id)
        if order is None:  # pragma: no cover — FK is RESTRICT
            delivery.next_attempt_at = None
            continue
        # A settled order stops asking — a cake going out for a refunded order is
        # worse than a late one.
        if order.status not in _RETRYABLE_STATUSES:
            logger.info(
                "Order %s is %s; abandoning its retry",
                order.order_number,
                order.status.value,
            )
            delivery.next_attempt_at = None
            await db.commit()
            continue

        # Cleared before the attempt: `dispatch` writes a fresh `next_attempt_at`
        # if it fails again, and leaving the old one would have the sweep pick the
        # same order up on the next tick.
        delivery.next_attempt_at = None
        try:
            # `lock=False`: the sweep already selected this row `FOR UPDATE
            # SKIP LOCKED` above and has just cleared `next_attempt_at` in
            # memory. A second `FOR UPDATE` here would refresh the row and undo
            # that clear before the failure path could rewrite it.
            await dispatch(db, order, lock=False)
        except Exception:  # pragma: no cover — defensive
            logger.exception(
                "Retry for order %s blew up; it will be left for a human",
                order.order_number,
            )
        await db.commit()
        retried.append(delivery.id)
    return retried


async def cancel(db: AsyncSession, order: Order) -> OrderDelivery | None:
    """
    Call off whichever courier is holding this order.

    Every booking is this order's own — one dispatch, one courier order id — so
    calling it off with the provider is always the right thing.
    """
    delivery = await lalamove_service.get_delivery(db, order.id)
    if delivery is None:
        return None

    if delivery.provider == NOON_SEND:
        return await noon_send_service.cancel_delivery(db, order)
    if delivery.provider in SLIDER_PROVIDERS:
        return await slider_service.cancel_delivery(db, order)
    return await lalamove_service.cancel_delivery(db, order)


async def estimate_for_point(
    db: AsyncSession,
    provider: str | None,
    latitude: float,
    longitude: float,
    address: str | None = None,
    branch_id: uuid.UUID | None = None,
    zone_name: str | None = None,
):
    """
    What this zone's courier would charge us to reach this point.

    Never raises and never blocks a sale: this runs inside the pricing call the
    checkout makes on every pin move.

    The courier asked is the one that will actually carry the order:
    `effective_provider` resolves the zone first, so a Slider zone with Slider
    unconfigured is quoted against its fallback — noon Send inside Sharjah,
    Lalamove outside it — rather than against a Slider fare endpoint nobody will
    be booked at. `zone_name` carries the emirate by construction, which is all
    that fallback needs to tell Sharjah ground from the rest, so no address is
    required here even though `carrier_for` reads one at dispatch.

    Everything else — including third-party zones and pins outside every zone —
    is still quoted against Lalamove, unchanged. Those quotes are not used to
    dispatch anything; they are the evidence for whether a manually-served area
    could be served by a courier instead, and that question stops being
    answerable the moment we stop asking it.
    """
    # Resolved before the dispatch below, so a Slider zone with Slider
    # unconfigured is quoted against the courier that will actually carry it
    # rather than a fare endpoint the order will never reach.
    provider, _ = effective_provider(provider, zone_name)

    if provider == NOON_SEND and noon_send_service.is_enabled():
        return await noon_send_service.estimate_for_point(
            db, latitude, longitude, address, branch_id
        )
    if provider in SLIDER_PROVIDERS and slider_service.is_enabled():
        return await slider_service.estimate_for_point(
            db,
            latitude,
            longitude,
            address,
            branch_id,
            # Slider prices a bike and a car differently. A tier-pinned zone names
            # the vehicle outright (`slider_bike`/`slider_car`), so quote it as
            # named; a bare legacy `slider` zone passes no tier and it is computed
            # from the drop's emirate, which — at a checkout with nothing but a
            # pin — only the polygon knows.
            drop_emirate=zone_name,
            vehicle=slider_service.vehicle_for_provider(provider),
        )
    return await lalamove_service.estimate_for_point(
        db, latitude, longitude, address, branch_id
    )


def comparison_candidates(
    provider: str | None,
    alternate_providers: object = (),
) -> tuple[str, str] | None:
    """The two couriers this branch's zone should be priced live between, or None.

    A branch-row is *comparable* when its own courier is one of the pair
    (`noon_send` / `slider_bike`) **and** the other of the pair is listed among
    its `alternate_providers` — the signal, seeded from the fare survey, that
    both can actually reach this ground from this branch. Everything else (a
    `slider_car` / `lalamove` / `third_party` zone, or a bike zone noon Send
    cannot serve, or a noon zone no bike can reach) returns None and is priced
    against its single courier exactly as before.

    Inferred from the providers already on the row rather than a new flag: the
    pair-mate in `alternate_providers` *is* the eligibility, and it doubles as
    the manual-move target it already was.
    """
    if provider not in _COMPARABLE_PAIR:
        return None
    mate = SLIDER_BIKE if provider == NOON_SEND else NOON_SEND
    try:
        alts = set(alternate_providers or ())
    except TypeError:
        return None
    if mate not in alts:
        return None
    return _COMPARABLE_PAIR


async def _estimate_one(
    db: AsyncSession,
    candidate: str,
    latitude: float,
    longitude: float,
    address: str | None,
    branch_id: uuid.UUID | None,
    zone_name: str | None,
    pickup: lalamove_service.PickupPoint | None = None,
):
    """One comparable candidate's estimate, or `(None, reason)` — never raises.

    noon Send is priced as a bike (`bulky=False`, the default) and Slider is
    pinned to `bike` — the comparison is bike-against-bike by construction, a
    car is never silently substituted. A courier whose credential is absent is
    simply dropped from the contest, mirroring `estimate_for_point`.

    `pickup` is the branch both couriers collect from, resolved once by the
    caller; None lets each resolve it for itself, as they always have.
    """
    if candidate == NOON_SEND:
        if not noon_send_service.is_enabled():
            return None, "noon Send is not configured"
        return await noon_send_service.estimate_for_point(
            db, latitude, longitude, address, branch_id, pickup=pickup
        )
    if not slider_service.is_enabled():
        return None, "Slider is not configured"
    return await slider_service.estimate_for_point(
        db,
        latitude,
        longitude,
        address,
        branch_id,
        pickup=pickup,
        drop_emirate=zone_name,
        vehicle=slider_service.vehicle_for_provider(SLIDER_BIKE),
    )


async def resolve_and_estimate(
    db: AsyncSession,
    *,
    provider: str | None,
    alternate_providers: object = (),
    latitude: float,
    longitude: float,
    address: str | None = None,
    branch_id: uuid.UUID | None = None,
    zone_name: str | None = None,
):
    """What to charge for this branch's run **and which courier wins it**.

    A superset of `estimate_for_point`: the same never-raises,
    never-blocks-a-sale contract, but it returns the chosen provider alongside
    the estimate so the fee, the cart's parked courier, the stamped
    `OrderDelivery.provider` and the dispatch all name the one courier that was
    actually the cheapest — quote, creation and dispatch cannot disagree.

    For a non-comparable row it is exactly today's behaviour: one courier,
    resolved through `effective_provider` (so a Slider zone with Slider
    unconfigured is quoted against its fallback). For a comparable row it prices
    both couriers of the pair and returns the cheaper serviceable one, a tie
    going to noon Send. If neither can serve — a bike with no fare and a drop
    past noon Send's 20 km — it degrades to the single-courier path rather than
    inventing a price.
    """
    candidates = comparison_candidates(provider, alternate_providers)
    if candidates is None:
        estimate, error = await estimate_for_point(
            db, provider, latitude, longitude, address, branch_id, zone_name
        )
        chosen, _ = effective_provider(provider, zone_name)
        return estimate, error, chosen

    # Both couriers collect from the same branch, so it is resolved once, here.
    # Each used to resolve it for itself inside the `gather` below — two queries
    # racing on one `AsyncSession`, which is not safe to share between
    # concurrent tasks. With the pickup in hand neither touches the session, so
    # the two quotes (Slider's is a network call) still run side by side.
    pickup = await lalamove_service.resolve_pickup(db, branch_id)
    if pickup is None:
        # Nothing to share: each would resolve the same None for itself, and
        # one at a time keeps them off the session together. Same answers.
        results = [
            await _estimate_one(
                db, candidate, latitude, longitude, address, branch_id, zone_name
            )
            for candidate in candidates
        ]
    else:
        results = await asyncio.gather(
            *(
                _estimate_one(
                    db,
                    candidate,
                    latitude,
                    longitude,
                    address,
                    branch_id,
                    zone_name,
                    pickup=pickup,
                )
                for candidate in candidates
            )
        )

    priced = [
        (candidate, estimate, error)
        for candidate, (estimate, error) in zip(candidates, results)
        if estimate is not None
    ]
    if priced:
        # Cheapest wins; the pair is ordered noon-first so `min` breaks a tie to
        # noon Send without a second comparison.
        candidate, estimate, error = min(priced, key=lambda row: row[1].cost)
        comparison = {
            name: {"cost": str(quote.cost)} if quote is not None else {"error": why}
            for name, (quote, why) in zip(candidates, results)
        }
        return replace(estimate, comparison=comparison), error, candidate

    # Nobody in the pair could serve this drop. Return the same unserviceable
    # answer the caller would have had before, with the first courier's reason to
    # log rather than a silent None.
    error = next((err for _, err in results if err), None)
    chosen, _ = effective_provider(provider, zone_name)
    return None, error, chosen
