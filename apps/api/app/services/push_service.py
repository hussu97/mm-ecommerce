"""
Telling a branch's registers that something happened.

Two events matter, and they are the two the shop cannot afford to miss: an order
has arrived, and a rider has been assigned to one. Everything else the register
can find out by looking.

**A push is a nudge, never the record.** The order is already written and already
visible to anyone who pulls the pending list; a notification that fails to send
must not fail the order, so nothing here raises into a caller. That matters more
than usual because a push crosses a network we do not control on the way to a
device that may be in a drawer.

**Dead tokens are retired, not retried.** APNs answers `BadDeviceToken` or 410
for a device that has uninstalled, restored, or simply been reissued a token by
iOS. Sending to it again is guaranteed to fail, so the row is marked revoked and
skipped from then on.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import post_commit
from app.core.config import settings
from app.core.database import AsyncSessionFactory
from app.core.trading_hours import DELIVERY_TIMEZONE
from app.models.device_push_token import DevicePushToken
from app.models.order import Order
from app.models.pos_order import OrderSourceEnum
from app.services.providers.apns_provider import ApnsError, provider

logger = logging.getLogger(__name__)

_TZ = ZoneInfo(DELIVERY_TIMEZONE)

__all__ = [
    "is_enabled",
    "notify_order_placed",
    "notify_rider_assigned",
    "notify_custom_order_created",
    "notify_transfer_created",
    "register_token",
    "tokens_for_branch",
]


def is_enabled() -> bool:
    return provider.is_configured


async def register_token(
    db: AsyncSession,
    *,
    token: str,
    bundle_id: str,
    branch_id: uuid.UUID | None,
    device_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    is_sandbox: bool = False,
) -> DevicePushToken:
    """
    Record a device, or bring an existing registration up to date.

    Upsert on the token rather than insert: an app re-registers on every launch,
    and a row per launch would mean the same iPad buzzing five times. A device
    that had been revoked and is registering again is alive, so it is un-revoked.
    """
    existing = (
        (
            await db.execute(
                select(DevicePushToken).where(DevicePushToken.token == token)
            )
        )
        .scalars()
        .first()
    )

    now = datetime.now(timezone.utc)
    if existing is None:
        existing = DevicePushToken(token=token)
        db.add(existing)

    existing.bundle_id = bundle_id
    existing.branch_id = branch_id
    existing.device_id = device_id
    existing.user_id = user_id
    existing.is_sandbox = is_sandbox
    existing.last_seen_at = now
    existing.revoked_at = None
    existing.revoked_reason = None
    await db.flush()
    return existing


async def tokens_for_branch(
    db: AsyncSession, branch_id: uuid.UUID
) -> list[DevicePushToken]:
    result = await db.execute(
        select(DevicePushToken).where(
            DevicePushToken.branch_id == branch_id,
            DevicePushToken.revoked_at.is_(None),
        )
    )
    return list(result.scalars().all())


async def _send_to_branch(
    db: AsyncSession,
    branch_id: uuid.UUID | None,
    *,
    payload: dict,
    collapse_id: str,
) -> int:
    """Deliver to every live register on a branch. Returns how many landed."""
    if branch_id is None:
        return 0
    if not is_enabled():
        logger.info("APNs is not configured; not notifying branch %s", branch_id)
        return 0

    rows = await tokens_for_branch(db, branch_id)
    if not rows:
        return 0

    # Every register on a branch at once, over the provider's one pooled HTTP/2
    # client, rather than a round-trip per token in series (F-POS-12). Dead-token
    # revocation is applied afterwards, on the caller's session, so the write
    # ordering is unchanged — only the network waits overlap.
    async def _send(row: DevicePushToken):
        return await provider.send(
            token=row.token,
            bundle_id=row.bundle_id,
            payload=payload,
            sandbox=row.is_sandbox,
            collapse_id=collapse_id,
        )

    results = await asyncio.gather(
        *(_send(row) for row in rows), return_exceptions=True
    )

    delivered = 0
    for row, result in zip(rows, results):
        if isinstance(result, ApnsError):  # configuration, not delivery
            logger.warning("APNs refused the whole send: %s", result)
            continue
        if isinstance(result, BaseException):  # pragma: no cover — defensive
            logger.warning(
                "Unexpected error pushing to %s…: %s", row.token[:12], result
            )
            continue
        if result.delivered:
            delivered += 1
        elif result.dead:
            # Guaranteed to fail forever. Retire it so the next order does not
            # spend a request on a device that no longer exists.
            row.revoked_at = datetime.now(timezone.utc)
            row.revoked_reason = result.reason[:100]
            logger.info(
                "Retired dead push token %s…: %s", row.token[:12], result.reason
            )

    return delivered


async def _send_after_commit(
    db: AsyncSession,
    branch_id: uuid.UUID | None,
    *,
    payload: dict,
    collapse_id: str,
) -> None:
    """
    `_send_to_branch`, once *db* has committed — and not at all if it rolls back.

    For the two pushes sent from inside transactions other requests queue on: an
    order confirmed by a payment webhook (holding the order row and the branch's
    inventory advisory lock to the commit) and a rider assigned by a courier's
    webhook (holding the delivery). An APNs round-trip awaited in there is one
    every till sale at that branch waits behind. It is also the right moment on
    its own terms: the push wakes a register that immediately reads the order
    back, and before the commit there was nothing yet for it to read.

    The payload is built by the caller, in the transaction; only the network goes
    later. The tokens are read, and dead ones retired, on a session of this
    task's own — the request's belongs to the next request by then — which is
    why this, unusually, commits: it is the whole of that session's work.
    """
    if branch_id is None or not is_enabled():
        if branch_id is not None:
            logger.info("APNs is not configured; not notifying branch %s", branch_id)
        return

    async def _deliver() -> None:
        async with AsyncSessionFactory() as session:
            sent = await _send_to_branch(
                session, branch_id, payload=payload, collapse_id=collapse_id
            )
            # This task's own session, not a caller's (CLAUDE.md rule 2): the
            # dead-token retirements are the whole of its work.
            await session.commit()
        logger.info(
            "Push %s reached %s register(s) at branch %s", collapse_id, sent, branch_id
        )

    await post_commit.defer(db, _deliver, name=f"push:{collapse_id}")


async def notify_transfer_created(
    db: AsyncSession,
    *,
    destination_branch_id: uuid.UUID,
    reference: str,
    item_count: int,
    kind: str = "transfer",
) -> int:
    """Tell the receiving branch's tills a transfer (or return) is on its way.

    A quiet notification, deliberately unlike the order alarm: interruption level
    ``active`` and a standard sound, no ``content-available`` wake. Nothing is
    time-critical about receiving stock — it should sit as a badge on POS actions,
    not ring a counter. The app turns ``event: transfer_created`` into that badge.
    """
    if not is_enabled():
        return 0
    noun = "return" if kind == "return" else "transfer"
    plural = "s" if item_count != 1 else ""
    payload = {
        "aps": {
            "alert": {
                "title": f"Incoming {noun}",
                "body": f"{reference}: {item_count} item{plural} to receive",
            },
            "sound": "default",
            "interruption-level": "active",
        },
        "event": "transfer_created",
        "kind": kind,
        "reference": reference,
    }
    return await _send_to_branch(
        db,
        destination_branch_id,
        payload=payload,
        collapse_id=f"transfer:{reference}",
    )


async def notify_branch_busy(
    db: AsyncSession,
    *,
    branch_id: uuid.UUID,
    branch_name: str,
    busy: bool,
) -> int:
    """Tell every register at the branch that busy mode changed.

    Quiet, like a transfer — never the order alarm. The alert is what a person
    sees; ``content-available`` is what makes a backgrounded till refresh its
    banner without waiting for the two-minute heartbeat. The app turns
    ``event: branch_busy_changed`` into that refresh.
    """
    if not is_enabled():
        return 0
    if busy:
        title = "Busy mode is on"
        body = f"{branch_name} is offline for website and delivery-app orders"
    else:
        title = "Busy mode is off"
        body = f"{branch_name} is back online for website and delivery-app orders"
    payload = {
        "aps": {
            "alert": {"title": title, "body": body},
            "sound": "default",
            "interruption-level": "active",
            "content-available": 1,
        },
        "event": "branch_busy_changed",
        "busy": busy,
    }
    return await _send_to_branch(
        db, branch_id, payload=payload, collapse_id=f"branch-busy:{branch_id}"
    )


async def notify_custom_order_created(db: AsyncSession, order: Order) -> int:
    """Wake the custom-orders branch's registers to print a new order's docket.

    Sent for an order taken in the console (a register that takes one prints it
    itself). A background wake (`content-available`) so a sleeping iPad claims
    and prints without anybody touching it, with a quiet alert beside it — not
    the order alarm: a custom order is made days ahead, nothing is waiting at
    the counter. Every register is woken; the claim (`claim-print`) decides the
    one that prints.
    """
    if not is_enabled():
        return 0
    payload = {
        "aps": {
            "alert": {
                "title": "New custom order",
                "body": f"{order.order_number}: docket to print",
            },
            "sound": "default",
            "interruption-level": "active",
            "content-available": 1,
        },
        "event": "custom_order_created",
        "order_id": str(order.id),
        "reference": order.order_number,
    }
    return await _send_to_branch(
        db,
        order.branch_id,
        payload=payload,
        collapse_id=f"custom-order:{order.order_number}",
    )


def _alert(
    title: str,
    body: str,
    *,
    sound: str,
    extra: dict,
    wake_the_app: bool = False,
) -> dict:
    aps: dict = {
        "alert": {"title": title, "body": body},
        "sound": sound,
        # Cuts through a Focus mode. An order arriving is the one thing a
        # counter iPad exists to be told about, and "time-sensitive" is what
        # iOS calls exactly that.
        "interruption-level": "time-sensitive",
    }
    if wake_the_app:
        # Runs the app's background handler as well as showing the banner, which
        # is what lets a backgrounded iPad fetch the order and put it on the
        # printer instead of waiting to be picked up. Needs the
        # `remote-notification` background mode in the receiving app — see
        # `MMPosPad/Info.plist` — and does nothing at all without it.
        #
        # Alongside the alert rather than instead of it. A push that is *only*
        # `content-available` is throttled by iOS at its own discretion and is
        # not shown to anybody; the alarm cannot be built on something the
        # system is free to deliver in an hour.
        aps["content-available"] = 1
    return {"aps": aps, **extra}


def _channel_line(order: Order) -> str:
    """
    Which kind of order this is — the first thing the counter needs to read.

    An aggregator order says which marketplace it came from (`Talabat`, `Noon`,
    …), because "aggregator" alone tells a register nothing it can act on, and
    names the aggregator's own rider once GrubOps has assigned one. A storefront
    order is `Website`. Everything else falls back to its source spelled as a
    word rather than the enum value.
    """
    if order.source == OrderSourceEnum.AGGREGATOR.value:
        # `aggregator_channel` now holds the canonical code ("noon_food") not a
        # display label (F-AGG-9), so resolve the human name for the notification —
        # falling back to the stored value (handles a pre-backfill label or an
        # unknown channel) then to "Aggregator".
        from app.services.couriers import courier_catalog

        code = courier_catalog.code_for_channel(order.aggregator_channel)
        channel = (
            (courier_catalog.COURIER_NAMES.get(code) if code else None)
            or order.aggregator_channel
            or "Aggregator"
        )
        if order.aggregator_driver_name:
            return f"{channel} · {order.aggregator_driver_name}"
        return channel
    if order.source == OrderSourceEnum.ONLINE.value:
        return "Website"
    return (order.source or "Order").replace("_", " ").title()


def _when(moment: datetime, *, precision: str | None) -> str:
    """A delivery estimate as a counter would read it, in shop time.

    "Today"/"Tomorrow" rather than a date whenever they apply — that is the
    answer somebody glancing at a register actually wants. A `day`-precision
    promise carries no clock, because we only ever committed to a day.
    """
    local = moment.astimezone(_TZ)
    today = datetime.now(_TZ).date()
    delta = (local.date() - today).days
    if delta == 0:
        day = "Today"
    elif delta == 1:
        day = "Tomorrow"
    else:
        day = local.strftime("%a %-d %b")
    if precision == "day":
        return day
    return f"{day} {local.strftime('%-I:%M %p')}"


def _when_line(order: Order) -> str | None:
    """The delivery/pickup estimate, or nothing when there is none to show.

    Aggregator orders carry no `promised_at` (the marketplace owns the promise),
    so this is in practice a website line — which is where the estimate is most
    worth reading.
    """
    if order.promised_at is None:
        return None
    when = _when(order.promised_at, precision=order.promised_precision)
    if order.delivery_method == "pickup":
        return f"Pickup: {when}"
    return f"Delivery: {when}"


def _customer_line(order: Order) -> str | None:
    """Name and phone where we have them, joined; nothing where we do not.

    Never a stand-in like "A customer": a blank line reads as "no name on this
    order", and an invented one reads as a real person who is not there.

    A Deliveroo access code — the digits dialled *after* the shared number to be
    put through — rides on the phone when both are present, the way the admin
    order page joins them. It is meaningless without a number to enter it into,
    so it never shows on its own.
    """
    phone = order.customer_phone
    if phone and order.customer_phone_access_code:
        phone = f"{phone} (Code {order.customer_phone_access_code})"
    parts = [p for p in (order.customer_name, phone) if p]
    return " · ".join(parts) if parts else None


async def notify_order_placed(db: AsyncSession, order: Order) -> None:
    """
    A new order has landed on this branch's register — website or aggregator.

    The title is the two facts a counter triages on: which order, and how much
    it is worth. Everything else — which channel it came from, when it is due,
    and who it is for — is a line in the body, most-useful first, with anything
    we do not have simply left out.

    Uses the app's own alert sound rather than the default. The requirement is a
    tone that keeps going until somebody dismisses it, and iOS will not loop a
    notification sound — so the push carries the *event*, and the app plays and
    repeats the sound itself once it is open. A push alone can only be the
    doorbell, never the alarm.

    Sent after the caller's transaction commits (`_send_after_commit`).
    """
    if not order.branch_id:
        return

    lines = [
        line
        for line in (
            _channel_line(order),
            _when_line(order),
            _customer_line(order),
        )
        if line
    ]
    payload = _alert(
        f"#{order.order_number} · AED {order.total:.2f}",
        "\n".join(lines),
        sound=settings.APNS_ORDER_SOUND,
        extra={
            "event": "order_placed",
            "order_number": order.order_number,
            "order_id": str(order.id),
            "check_number": order.check_number,
            "source": order.source,
            "aggregator_channel": order.aggregator_channel,
            "branch_id": str(order.branch_id),
            # The app starts its own repeating tone off this, and stops when the
            # cashier accepts the order.
            "requires_acknowledgement": True,
        },
        # The one push worth waking a suspended app for. A terminal set to accept
        # by itself does the accept and the print inside the handler this
        # enables, so a receipt reaches the kitchen whether or not anybody has
        # the app open.
        wake_the_app=True,
    )
    await _send_after_commit(
        db,
        order.branch_id,
        payload=payload,
        # One order, one notification, however many times we are asked to send.
        collapse_id=f"order-{order.order_number}",
    )


async def notify_order_rejected(
    db: AsyncSession, order: Order, *, reason: str | None
) -> None:
    """A marketplace order was turned away before it reached the shop.

    GrubTech rejects an order on arrival when it holds one of its items out of
    stock, and the customer sees a cancellation. Nothing was made, so this is a
    notice rather than an order: no alarm, no print, no acknowledgement. It is
    the one way the counter learns that a customer tried to buy something it had
    off sale, which is often the cue to restock or put it back on.
    """
    if not order.branch_id:
        return
    channel = (order.aggregator_channel or "Marketplace").title()
    reference = order.external_reference or order.order_number
    body = f"{channel} #{reference} · AED {order.total:.2f}"
    if reason:
        body = f"{body}\n{reason}"
    payload = _alert(
        f"{channel} order rejected",
        body,
        sound="default",
        extra={
            "event": "order_rejected",
            "order_number": order.order_number,
            "order_id": str(order.id),
            "branch_id": str(order.branch_id),
            "requires_acknowledgement": False,
        },
    )
    await _send_after_commit(
        db,
        order.branch_id,
        payload=payload,
        collapse_id=f"rejected-{order.order_number}",
    )


async def notify_rider_assigned(
    db: AsyncSession,
    order: Order,
    *,
    rider_name: str | None = None,
    rider_phone: str | None = None,
    assignment: int = 1,
) -> None:
    """
    A courier has a name and is on the way to collect — or a different one is.

    A swap says so in the title. "Rider assigned" arriving twice for one order
    reads as a duplicate notification and gets dismissed, which is exactly the
    wrong response: somebody else is coming, the number on the counter's screen
    has changed, and a slip with the new name on it is about to print.

    The number rides along in the body because this is what a counter reads when
    a driver is late, and the alternative was unlocking an iPad to look it up.

    *assignment* is which stint this is — 1 for the first driver, 2 for the
    person who took over from them. One argument rather than a name and a
    separate "is this a replacement" flag, because two arguments can disagree
    and this one is already the number the register keys its printing off.

    **The collapse id carries it.** Left as one id per order, APNs would replace
    the first driver's alert with the second's — fine on a locked screen and
    wrong in a notification list somebody scrolls back through to work out who
    they spoke to.

    Sent after the courier webhook's transaction commits (`_send_after_commit`),
    so the slip the register prints off it reads a committed driver.
    """
    if not order.branch_id:
        return

    reassigned = assignment > 1
    who = rider_name or "A rider"
    reference = f"#{order.check_number or order.order_number}"
    body = (
        f"{who} has taken over {reference}"
        if reassigned
        else f"{who} is collecting {reference}"
    )
    if rider_phone:
        body = f"{body} · {rider_phone}"
    payload = _alert(
        "Rider changed" if reassigned else "Rider assigned",
        body,
        sound="default",
        extra={
            "event": "rider_assigned",
            "order_number": order.order_number,
            "order_id": str(order.id),
            "branch_id": str(order.branch_id),
            # So the register can nudge the right queue rather than re-reading
            # everything, and can tell a first driver from a replacement without
            # parsing the words a person reads.
            "reassigned": reassigned,
            "assignment": assignment,
            # Informational: nothing to dismiss, no tone to repeat.
            "requires_acknowledgement": False,
        },
    )
    await _send_after_commit(
        db,
        order.branch_id,
        payload=payload,
        collapse_id=f"rider-{order.order_number}-{assignment}",
    )


async def notify_return_expected(
    db: AsyncSession, order: Order, *, pin: str | None
) -> int:
    """
    A marketplace cancelled an order after its rider collected it; it is coming
    back, and this is the PIN to give the rider.

    Sent once the PIN is known, so the register that printed the order's receipt
    prints the return docket now rather than on its next 45-second poll. The PIN
    is in the body because the person at the counter needs it the moment the rider
    walks in, possibly before anyone unlocks the iPad.
    """
    if not order.branch_id:
        return 0
    reference = order.external_reference or order.order_number
    channel = (order.aggregator_channel or "Marketplace").title()
    body = f"{channel} #{reference} is coming back"
    if pin:
        body = f"{body} · Return PIN {pin}"
    payload = _alert(
        "Return incoming",
        body,
        sound="default",
        extra={
            "event": "return_expected",
            "order_number": order.order_number,
            "order_id": str(order.id),
            "branch_id": str(order.branch_id),
            "return_pin": pin,
            "requires_acknowledgement": False,
        },
        # Wakes a backgrounded register so it can print the return docket.
        wake_the_app=True,
    )
    return await _send_to_branch(
        db,
        order.branch_id,
        payload=payload,
        collapse_id=f"return-{order.order_number}",
    )
