"""
Taking money for an online order, without knowing who is taking it.

This module used to be a Stripe integration with a `provider` argument that only
ever had one useful value. It now knows about *methods* — card, cash, nothing to
pay — and delegates the question of which processor settles a card to
`payment_gateway_router`, which reads it out of a table.

The seam that makes this work is `providers/base.py`: every gateway hands back
the same `GatewaySession` and the same `GatewayEvent`, so everything below
`_apply_event` is written once and is the same code whether the money came
through Stripe, Ziina or Paymob. There is deliberately no `if gateway == "stripe"` in
this file, and adding one would be the first step back to where it started.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Mapping

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import post_commit
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.money import money, to_decimal
from app.models.base import utcnow
from app.models.order import DeliveryMethodEnum, Order, OrderStatusEnum
from app.models.order_status_event import StatusSourceEnum, acting_as
from app.models.payment_transaction import (
    PaymentTransaction,
    PaymentTransactionStatusEnum,
)
from app.models.pos_order import OrderSourceEnum
from app.models.user import User
from app.models.webhook_event import WebhookEvent
from app.services import email_service
from app.services.orders import order_lifecycle, order_service
from app.services.payments import payment_gateway_router
from app.services.payments.payment_methods import CARD, COD, normalise_method
from app.services.providers.base import (
    GatewayEvent,
    GatewayRefund,
    GatewayUnavailableError,
    PaymentEventType,
)
from app.services.providers.stripe_provider import provider as stripe_provider

__all__ = [
    "COD",
    "create_session",
    "expire_stale_checkouts",
    "get_status",
    "handle_webhook",
    "normalise_method",
]

logger = logging.getLogger(__name__)

#: The money endings a gateway may report on an order the map never expected
#: there. A dashboard refund can land on an order that never confirmed, and a
#: chargeback can arrive after anything. The gateway's ledger is the authority
#: on where the money went, so these widen where a `refunded`/`disputed` move
#: may *start* — never where an order may otherwise go.
_MONEY_FACTS_FROM = {
    OrderStatusEnum.CREATED,
    OrderStatusEnum.PAYMENT_FAILED,
}


async def _load_order(db: AsyncSession, order_number: str) -> Order:
    stmt = (
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.payment_transactions))
        .where(Order.order_number == order_number)
    )
    result = await db.execute(stmt)
    order = result.scalar_one_or_none()
    if not order:
        raise NotFoundError(f"Order '{order_number}' not found")
    return order


async def _load_order_by_handle(
    db: AsyncSession,
    gateway: str,
    *,
    payment_id: str | None = None,
    session_id: str | None = None,
) -> Order:
    """
    Find the order a gateway handle belongs to.

    This is the correlation path for a gateway that carries no metadata — which
    is to say for Ziina, whose `CreatePaymentIntentDto` has nowhere at all to
    put an order number. The handle we stored when we created the session is the
    only link, so it has to be a reliable one.

    `payment_transactions` is asked first because it is the record built for
    this, and `orders.payment_id` second because orders written before that
    table existed have nothing else. Both are scoped by gateway where they can
    be: Stripe and Ziina both mint IDs beginning `pi_`, and an unscoped lookup
    would eventually confirm the wrong order.
    """
    handles = [h for h in (payment_id, session_id) if h]
    if not handles:
        raise NotFoundError("Webhook carried no payment handle to match on")

    stmt = (
        select(Order)
        .join(PaymentTransaction, PaymentTransaction.order_id == Order.id)
        .options(selectinload(Order.items), selectinload(Order.payment_transactions))
        .where(
            PaymentTransaction.gateway == gateway,
            (PaymentTransaction.payment_id.in_(handles))
            | (PaymentTransaction.session_id.in_(handles)),
        )
        .limit(1)
    )
    order = (await db.execute(stmt)).scalars().first()
    if order is not None:
        return order

    # Scoped to the gateway that sent the event, exactly like the query above.
    # Both processors mint ids beginning `pi_`, and an unscoped match here would
    # let a Ziina event land on a Stripe order that happened to share a handle —
    # confirming an order nobody paid for and mailing the customer about it.
    # Vanishingly unlikely, and not a coin worth flipping on a code path whose
    # failure mode is "the shop bakes a cake".
    #
    # A null provider counts as Stripe, and only as Stripe: it is the one
    # gateway that existed when the rows carrying a bare `pi_…` were written.
    owner = Order.payment_provider == gateway
    if gateway == "stripe":
        owner = owner | Order.payment_provider.is_(None)

    legacy = (
        (
            await db.execute(
                select(Order)
                .options(
                    selectinload(Order.items), selectinload(Order.payment_transactions)
                )
                .where(Order.payment_id.in_(handles), owner)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if legacy is not None:
        return legacy

    raise NotFoundError(f"No order found for {gateway} handle {handles[0]}")


def _assert_may_act_on(
    order: Order, user_id: uuid.UUID | None, admin: bool = False
) -> None:
    """
    Refuse to touch an order the caller does not own.

    Order numbers are `MM-YYYYMMDD-NNN` — the day plus a counter — so anyone
    can write down a valid one. Without this check, guessing a pickup order's
    number was enough to POST `{"provider": "cod"}` at it and move it to
    CONFIRMED: the shop bakes a cake, sends the customer a confirmation, and
    nobody has paid. The same guess also reset a `payment_failed` order back to
    `created`, reopening a payment window on someone else's order.

    Checkout always mints a user before it creates the order (`ensureCheckoutAuth`
    on the web side), guest or otherwise, so every legitimate caller arrives
    holding the token of the order's own `user_id`.
    """
    if admin:
        return
    if user_id is None or order.user_id != user_id:
        raise ForbiddenError("Not your order")


def _is_paid(order: Order) -> bool:
    """
    Whether money has actually moved for this order.

    A settled `payment_transactions` row is the answer, and the legacy prefix
    check behind it is only for orders written before that table existed —
    those carry a bare `pi_…` on `orders.payment_id` and nothing else, and
    dropping the fallback would silently reopen a payment window on every one
    of them.

    The fallback is scoped to Stripe on purpose. Ziina mints its payment intent
    at session creation, so `pi_…` is present on a Ziina order the instant the
    customer is redirected — reading that as "paid" would mark every abandoned
    Ziina checkout as settled.
    """
    if any(t.is_settled for t in order.payment_transactions):
        return True
    if order.payment_provider in (None, "stripe"):
        return stripe_provider.is_confirmed_payment_id(order.payment_id)
    return False


async def create_session(
    db: AsyncSession,
    order_number: str,
    method: str,
    *,
    user_id: uuid.UUID | None = None,
    admin: bool = False,
) -> dict:
    """
    Create a payment checkout session for the given order.

    *method* is what the customer chose — `card` or `cod` — not a gateway.
    Which processor settles a card is chosen here, from the `payment_gateways`
    table, and reported back in the response so the caller can log it. The
    caller does not get to ask for one.
    """
    order = await _load_order(db, order_number)
    _assert_may_act_on(order, user_id, admin)
    method = normalise_method(method)

    if order.status == OrderStatusEnum.CANCELLED:
        raise BadRequestError("Cannot create payment session for a cancelled order")

    # Allow retry: reset payment_failed orders back to created
    if order.status == OrderStatusEnum.PAYMENT_FAILED:
        await order_lifecycle.transition(db, order, OrderStatusEnum.CREATED)
        await db.flush()

    # Idempotency: if already has a confirmed payment, reject
    if _is_paid(order):
        raise BadRequestError("Order has already been paid")

    # A cash order — including a zero-total one — is confirmed and emailed by
    # `create_order`, and for a pickup that confirmation has already carried it
    # to `arrived_at_pos`. `_is_paid` does not catch it (cash leaves no gateway
    # payment id), so a COD checkout's `create_session` call arrives here with
    # the order confirmed-or-beyond. Neither branch below may re-confirm it: the
    # transition is illegal from `arrived_at_pos` and the emails would be a
    # duplicate. The register was already told; publishing again no-ops.
    if order.status in _ALREADY_PAID_FOR:
        await order_service.publish_to_register(db, order)
        await db.flush()
        return {
            "provider": order.payment_provider or COD,
            "session_id": None,
            "checkout_url": None,
            "confirmed": True,
        }

    # Zero-total orders (100% discount) are confirmed immediately — no payment needed.
    order_total = (
        Decimal(str(order.total))
        if not isinstance(order.total, Decimal)
        else order.total
    )
    if order_total <= Decimal("0.00"):
        # `transition` publishes to the register on the way through.
        await order_lifecycle.transition(db, order, OrderStatusEnum.CONFIRMED)
        await db.flush()
        order_response = await order_service.to_response(db, order)
        # After the commit: the confirmation above holds the branch's inventory
        # lock until then (see `_handle_payment_succeeded`).
        await order_service.send_confirmation_emails_after_commit(db, order_response)
        return {
            "provider": "none",
            "session_id": None,
            "checkout_url": None,
            "confirmed": True,
        }

    # Cash on delivery: nothing to charge now, so the order is accepted on the
    # spot and the money is collected at the door. Cash is how most of this
    # market pays for food, and requiring a card up front turns those
    # customers away at the last screen.
    if method == COD:
        # Cash is offered for collection only: the customer pays at the counter
        # when they pick the order up. There is no cash handling on the delivery
        # side, so a cash *delivery* must not be creatable even by hand.
        if order.delivery_method != DeliveryMethodEnum.PICKUP:
            raise BadRequestError(
                "Cash payment is only available for store pickup orders"
            )
        # `create_order` already confirms a cash order and sends its
        # confirmation, and the confirmed-or-beyond guard above has already
        # returned for that usual path — so this branch is only reached by a
        # cash order still at `created`, which it confirms here.
        already_confirmed = order.status == OrderStatusEnum.CONFIRMED
        if not already_confirmed:
            # Confirms and publishes in one move. An order that has gone past
            # `confirmed` — packed, out the door — is not a thing a payment
            # session may walk backwards, and `transition` now says so instead
            # of silently rewriting it.
            await order_lifecycle.transition(db, order, OrderStatusEnum.CONFIRMED)
        order.payment_method = COD
        order.payment_provider = COD
        order.payment_id = None
        if already_confirmed:
            # The usual path has already published, and `publish_to_register`
            # no-ops on a second call — but a cash order that reached
            # `confirmed` without a check number still has to reach a counter.
            await order_service.publish_to_register(db, order)
        await db.flush()
        if not already_confirmed:
            order_response = await order_service.to_response(db, order)
            await order_service.send_confirmation_emails_after_commit(
                db, order_response
            )
        logger.info("Cash-on-delivery order confirmed: order=%s", order_number)
        return {
            "provider": COD,
            "session_id": None,
            "checkout_url": None,
            "confirmed": True,
        }

    return await _create_card_session(db, order, order_total)


async def _account_email(db: AsyncSession, order: Order) -> str | None:
    """
    The signed-in account paying for *order*, for a gateway's staged rollout.

    The account's own email, never the order's contact email — anyone can type
    an address into a guest checkout, so a guest order has no account here.
    """
    if order.user_id is None:
        return None
    user = await db.get(User, order.user_id)
    if user is None or user.is_guest:
        return None
    return user.email


async def _create_card_session(
    db: AsyncSession, order: Order, order_total: Decimal
) -> dict:
    """
    Route a card payment to a gateway, falling over to the next on an outage.

    The failover is the entire reason this feature exists, so it is worth being
    precise about what it will and will not do. A `GatewayUnavailableError` —
    a connection that never landed, a 502, a 201 with no redirect URL — means
    the processor never got as far as an opinion about this order, so asking a
    different one costs nothing and saves the checkout. Anything else is an
    opinion: a declined card, an amount out of range, a malformed request. Those
    propagate, because a second processor is not a second chance at a refusal.

    Every attempt leaves a row, including the abandoned ones. "Which gateway did
    this order try, in what order, and what did each one say" is the first
    question anyone asks about a checkout that misbehaved, and before this table
    it had no answer at all.
    """
    account_email = await _account_email(db, order)
    options = await payment_gateway_router.candidates(
        db, order_total, account_email=account_email
    )
    if not options:
        # Re-asks so the customer gets the specific reason — too small, versus
        # nothing available — rather than a generic failure. `select_gateway`
        # always raises on an empty list; the raise after it is here so that a
        # future edit which makes it return instead fails loudly rather than
        # falling into `options[0]` and an IndexError inside a checkout.
        await payment_gateway_router.select_gateway(
            db, order_total, account_email=account_email
        )
        raise BadRequestError(
            "Card payments are temporarily unavailable. Please try again shortly."
        )

    choice = options[0]
    tried: list[str] = []

    while choice is not None:
        tried.append(choice.code)

        try:
            session = await choice.provider.create_session(
                order, test_mode=choice.test_mode
            )
        except GatewayUnavailableError as exc:
            _record_failed_attempt(
                db, order, choice.code, order_total, "gateway_unavailable", str(exc)
            )
            logger.error(
                "Gateway '%s' could not create a session for %s: %s",
                choice.code,
                order.order_number,
                exc,
            )
            choice = payment_gateway_router.failover_after(tried, options)
            if choice is not None:
                logger.warning(
                    "Failing over from '%s' to '%s' for order %s",
                    tried[-1],
                    choice.code,
                    order.order_number,
                )
            continue
        except Exception as exc:
            # An opinion about this order, or a bug. Either way it propagates,
            # and `get_db` rolls the whole request back on the way out — so the
            # row added here does not survive, and is not meant to. Nothing
            # happened, and the database should say nothing happened. The
            # diagnosis lives in the log line, which is not transactional.
            _record_failed_attempt(
                db, order, choice.code, order_total, "refused", str(exc)
            )
            logger.error(
                "Gateway '%s' refused a session for %s: %s",
                choice.code,
                order.order_number,
                exc,
            )
            raise

        transaction = _attempt_for(order, choice.code, session.session_id)
        if transaction is None:
            transaction = PaymentTransaction(
                order_id=order.id,
                gateway=choice.code,
                amount=order_total,
                currency="AED",
            )
            order.payment_transactions.append(transaction)
            db.add(transaction)

        transaction.status = PaymentTransactionStatusEnum.PENDING.value
        transaction.session_id = session.session_id
        transaction.payment_id = session.payment_id
        transaction.checkout_url = session.checkout_url
        transaction.raw_status = session.raw_status
        transaction.amount = order_total

        order.payment_method = CARD
        order.payment_provider = choice.code
        order.payment_id = session.session_id
        await db.flush()

        logger.info(
            "Payment session created: order=%s gateway=%s session=%s%s",
            order.order_number,
            choice.code,
            session.session_id,
            f" (after {', '.join(tried[:-1])} failed)" if len(tried) > 1 else "",
        )

        return {
            "provider": choice.code,
            "session_id": session.session_id,
            "checkout_url": session.checkout_url,
        }

    logger.critical(
        "Every card gateway failed for order %s (tried %s) — card checkout is down",
        order.order_number,
        ", ".join(tried),
    )
    # The customer is told nothing about which processor failed or how. That
    # detail is in the CRITICAL above and on every abandoned transaction row,
    # which is where the person who can act on it is looking.
    raise BadRequestError(
        "Card payments are temporarily unavailable. Please try again shortly."
    )


def _attempt_for(
    order: Order, gateway: str, session_id: str | None
) -> PaymentTransaction | None:
    """
    The existing attempt this session belongs to, if there is one.

    **This is what stops a payment retry 500ing.** Stripe is called with
    `idempotency_key=f"sess_{order_number}"`, so a second `create_session` for
    the same order inside 24 hours returns the *same* Checkout Session — same
    `cs_…` id. Inserting a new row for it violates
    `uq_payment_transactions_gateway_session`, and the customer whose card was
    declined and who pressed "try again" gets a 500 instead of a payment page.

    Reusing the row is also the truthful reading: Stripe handed back the same
    session because it *is* the same attempt, not a new one. A retry that
    genuinely produces a new session — every Ziina one, since they take no
    idempotency key — finds nothing here and gets its own row.
    """
    if not session_id:
        return None
    for transaction in order.payment_transactions:
        if transaction.gateway == gateway and transaction.session_id == session_id:
            return transaction
    return None


def _record_failed_attempt(
    db: AsyncSession,
    order: Order,
    gateway: str,
    amount: Decimal,
    error_code: str,
    message: str,
) -> None:
    """
    Note an attempt that never produced a session.

    No `session_id`, which is what keeps it clear of the unique index — several
    of these can exist for one order, and on a bad day they should.

    It survives only if the request does: a failover that eventually finds a
    working gateway commits the whole set, so "Stripe was tried first and 502'd"
    is on the order. A request that ends in an exception rolls back and takes
    these with it, which is correct — nothing happened, and the database should
    not claim otherwise. `logger.error` above is the non-transactional record.
    """
    db.add(
        PaymentTransaction(
            order_id=order.id,
            gateway=gateway,
            status=PaymentTransactionStatusEnum.FAILED.value,
            amount=amount,
            currency="AED",
            error_code=error_code,
            error_message=message[:2000],
        )
    )


async def handle_webhook(
    db: AsyncSession,
    gateway: str,
    payload: bytes,
    headers: Mapping[str, str],
    query: Mapping[str, str] | None = None,
) -> dict:
    """
    Verify and process a payment webhook from *gateway*.

    One function for every processor. The gateway's provider verifies the
    signature and translates the event; everything after that is written against
    `PaymentEventType` and has no idea who sent it.

    Dedup is handled atomically via INSERT ... ON CONFLICT DO NOTHING so that
    concurrent duplicate deliveries cannot cause double-processing. The row is
    written in the same transaction as the work, so a rolled-back attempt leaves
    nothing behind and a retry is free to try again.

    The returned dict is both the HTTP body and what the route records in
    `webhook_logs`. `matched` is present only once a lookup was actually
    attempted — see `_apply_event` — because a null there means "the question
    did not arise" and a `false` means "we should have found an order and did
    not", and only the second is worth waking up for.
    """
    provider = payment_gateway_router.PROVIDERS.get(gateway)
    if provider is None:
        raise NotFoundError(f"Unknown payment gateway '{gateway}'")

    event = provider.parse_webhook(payload, headers, query=query or {})
    # Whatever the signature did not cover, confirmed with the gateway before
    # anything acts on it (Paymob's refunded amount). A no-op for a gateway
    # that signs the whole body.
    event = await provider.verify_event(event)
    return await _dedup_and_apply(db, gateway, event)


async def _dedup_and_apply(db: AsyncSession, gateway: str, event: GatewayEvent) -> dict:
    """
    Record *event* as seen and act on it — once, however it reached us.

    The one door for a verified event. A webhook, the customer's signed return
    redirect and the reconcile sweep can all report the same payment, and they
    produce the same `event_id` for it, so whichever lands first applies it and
    the rest are duplicates. The dedup row is written in the caller's
    transaction, so a failure that rolls the work back takes the row with it
    and the next report is free to try again.
    """
    if not event.event_id:
        # Without an ID there is no dedup, and without dedup a retry sends the
        # customer a second confirmation email. A gateway that issues none must
        # synthesise one; see `ziina_provider`.
        logger.error(
            "%s webhook had no event id (type=%s) — refusing to process it "
            "undeduplicated",
            gateway,
            event.raw_type,
        )
        raise BadRequestError("Webhook carried no event id")

    stmt = (
        pg_insert(WebhookEvent)
        .values(
            provider=gateway,
            event_id=event.event_id,
            event_type=event.raw_type[:100],
            order_number=event.order_number,
        )
        .on_conflict_do_nothing(index_elements=["event_id"])
    )
    #: What every answer carries, so a log row is identifiable even when the
    #: event was applied to nothing.
    described = {
        "received": True,
        "event_type": event.raw_type,
        "external_id": event.payment_id or event.session_id,
    }

    insert_result = await db.execute(stmt)
    if insert_result.rowcount == 0:
        logger.info("Duplicate webhook skipped: event_id=%s", event.event_id)
        return {**described, "duplicate": True}

    outcome = await _apply_event(db, gateway, event)
    return {**described, **outcome}


async def handle_gateway_return(
    db: AsyncSession, gateway: str, query: Mapping[str, str]
) -> tuple[str, str]:
    """
    The customer's signed return from a gateway's hosted page: settle what it
    proves, and say where to send them.

    For a gateway with one `redirection_url` for every outcome (Paymob), which
    the checkout's separate success and cancel URLs cannot be handed directly.
    The redirect carries the same signed transaction as the webhook, so it is
    applied through the same `_dedup_and_apply` — whichever of the two lands
    first confirms the order and the other is a duplicate. That closes the gap
    where a customer reaches the confirmation page before a webhook whose retry
    policy nobody has documented.

    Applied inside a savepoint. A failure here must not commit half of an event
    along with its dedup row — that would swallow the real webhook as a
    duplicate and strand the order — so it is rolled back to nothing and logged,
    and the customer is redirected regardless.

    Returns where to send the customer and the order it was about.

    Raises `BadRequestError` for a signature that does not verify (the route
    sends the customer to the checkout with no side effects) and
    `NotFoundError` for a gateway with no return to parse.
    """
    from app.services.providers import checkout_urls

    provider = payment_gateway_router.PROVIDERS.get(gateway)
    parse_return = getattr(provider, "parse_return", None)
    if parse_return is None:
        raise NotFoundError(f"Gateway '{gateway}' has no return redirect")

    event = parse_return(query)
    if (
        event.event_type is PaymentEventType.UNHANDLED
        and event.raw_type == "foreign_integration"
    ):
        raise BadRequestError("Return for an integration not configured here")

    try:
        async with db.begin_nested():
            # Confirmed against the gateway like a webhook's is (Paymob's
            # refunded amount is unsigned). Inside the savepoint: a gateway that
            # cannot be reached just now must not turn a customer's return into
            # an error page — the webhook settles it instead.
            await _dedup_and_apply(db, gateway, await provider.verify_event(event))
    except Exception:  # noqa: BLE001 — the webhook is the fallback; see above
        logger.critical(
            "%s return could not be applied for %s — rolled back, the webhook "
            "will settle it",
            gateway,
            event.session_id,
            exc_info=True,
        )

    order = await _resolve_order(db, gateway, event)
    if order is None:
        raise BadRequestError("Return matched no order")

    # A verified success goes to the confirmation page even if applying it
    # failed just now: sending a customer who has paid back to the payment step
    # is how an order gets paid for twice.
    if event.event_type is PaymentEventType.SUCCEEDED or _is_paid(order):
        return checkout_urls.success_url(order), order.order_number
    return checkout_urls.cancel_url(order), order.order_number


async def apply_reconciled_event(
    db: AsyncSession, gateway: str, event: GatewayEvent
) -> dict:
    """
    Apply what a gateway told us when asked (`fetch_outcome`) rather than pushed.

    The reconcile sweep's door, and deliberately the same one a webhook uses —
    same dedup, same handlers — so a payment found by asking and then announced
    by a late webhook is applied exactly once.
    """
    return await _dedup_and_apply(db, gateway, event)


# ── Applying a normalised event ───────────────────────────────────────────────


async def _apply_event(db: AsyncSession, gateway: str, event: GatewayEvent) -> dict:
    """
    Dispatch on what happened, not on who said it.

    Returns what the audit log needs to know about the attempt: whether an order
    was found, and which one. `matched` is deliberately absent from the answer
    when no lookup happened, rather than `false` — see `handle_webhook`.
    """
    if event.event_type is PaymentEventType.UNHANDLED:
        logger.info(
            "%s webhook %s acknowledged and applied to nothing",
            gateway,
            event.raw_type,
        )
        return {"applied": False}

    order = await _resolve_order(db, gateway, event)
    if order is None:
        return {"applied": False, "matched": False}

    # Which payments were already settled *before* this event touched anything.
    # Taken first because `_record_transaction` is about to settle the attempt
    # this event matches — and read afterwards, a second, distinct charge on a
    # second attempt looks like a redelivery of money we already had, and is
    # never given back (see `_handle_payment_succeeded`).
    if event.event_type in (PaymentEventType.REFUNDED, PaymentEventType.DISPUTED):
        # The order row first, before this event dirties an attempt row. A
        # request that issues a refund (a cancellation, an admin refund) holds
        # the order row and updates the attempt at commit; taking the attempt
        # here first and the order second deadlocked the two whenever the
        # gateway's webhook arrived inside that window. Waiting on the order
        # also means reading its committed refund — see `_handle_refund`.
        await db.execute(select(Order.id).where(Order.id == order.id).with_for_update())
        await db.refresh(
            order, attribute_names=["status", "refunded_amount", "refunded_at"]
        )

    settled_before = {
        t.payment_id
        for t in order.payment_transactions
        if t.is_settled and t.payment_id
    }
    matched = _record_transaction(order, gateway, event)

    # Four of the five branches below move the order's status, and this is the
    # one place all of them pass through. Attributing here rather than at each
    # assignment means a fifth branch is attributed correctly the day it is
    # written, instead of quietly recording itself as `system`.
    with acting_as(
        StatusSourceEnum.PAYMENT.value,
        actor_label=gateway,
        note=event.raw_type,
    ):
        if event.event_type is PaymentEventType.SUCCEEDED:
            await _handle_payment_succeeded(
                db,
                gateway,
                order,
                event,
                settled_before=settled_before,
                matched=matched,
            )
        elif event.event_type is PaymentEventType.FAILED:
            await _handle_payment_failed(db, order, event)
        elif event.event_type is PaymentEventType.CANCELLED:
            logger.info(
                "Payment cancelled on %s for order %s — order left at %s",
                gateway,
                order.order_number,
                order.status,
            )
        elif event.event_type is PaymentEventType.EXPIRED:
            await _handle_checkout_expired(db, order)
        elif event.event_type is PaymentEventType.REFUNDED:
            await _handle_refund(db, order, event)
        elif event.event_type is PaymentEventType.DISPUTED:
            await _handle_dispute(db, order, event)

    return {
        "applied": True,
        "matched": True,
        "order_number": order.order_number,
    }


async def _resolve_order(
    db: AsyncSession, gateway: str, event: GatewayEvent
) -> Order | None:
    """
    Which order this event is about, or a CRITICAL log and nothing.

    Never raises. An event we cannot place is money that moved with no order to
    attach it to, and the only useful response is to record it loudly and answer
    200 — raising would make the gateway retry a lookup that will fail
    identically forever, and on Ziina that is three retries and then silence.
    """
    try:
        if event.order_number:
            return await _load_order(db, event.order_number)
        return await _load_order_by_handle(
            db,
            gateway,
            payment_id=event.payment_id,
            session_id=event.session_id,
        )
    except NotFoundError:
        level = (
            logger.critical
            if event.event_type
            in (
                PaymentEventType.SUCCEEDED,
                PaymentEventType.REFUNDED,
                PaymentEventType.DISPUTED,
            )
            else logger.error
        )
        level(
            "%s %s — no order found (order_number=%s payment=%s session=%s) "
            "— manual reconciliation required",
            gateway,
            event.raw_type,
            event.order_number,
            event.payment_id,
            event.session_id,
        )
        return None


def _record_transaction(
    order: Order, gateway: str, event: GatewayEvent
) -> PaymentTransaction | None:
    """
    Bring the attempt's row in step with what the gateway just said.

    Matched on the handles rather than on "the most recent row", because a
    customer who abandons one checkout and starts another leaves two live
    attempts and the events for the first can arrive after the second exists.
    An event whose handles match nothing — which is every event on an order
    created before this table — is left alone rather than written onto the
    wrong row.

    **The payment handle outranks the session handle.** An exact payment match
    is looked for first, and a session match is taken only when the row has no
    payment of its own yet or it is this same payment. A gateway session can
    carry more than one transaction — Paymob's does — so a second, distinct
    charge on one session would otherwise land on the row of the charge that
    already took the money: its refund marking the *kept* payment refunded, and
    the order then reading as unpaid with nothing left to refund against.
    """
    handles = {h for h in (event.payment_id, event.session_id) if h}
    if not handles:
        return None

    status = _status_for_attempt(order, event)
    rows = [t for t in order.payment_transactions if t.gateway == gateway]
    match = None
    if event.payment_id:
        match = next(
            (t for t in rows if event.payment_id in (t.payment_id, t.session_id)),
            None,
        )
    if match is None and event.session_id:
        match = next(
            (
                t
                for t in rows
                if event.session_id in (t.session_id, t.payment_id)
                and (
                    not t.payment_id
                    or not event.payment_id
                    or t.payment_id == event.payment_id
                )
            ),
            None,
        )
    if match is not None:
        _apply_to_attempt(match, event, status)
        return match

    # Nothing on file matched the handles this event carries. When the order was
    # resolved from its own number — metadata we put there and trust — and the
    # gateway has only now minted the payment handle, this is the Stripe
    # hosted-Checkout case: the attempt row still carries the `cs_…` session and
    # a null `payment_id`, and `payment_intent.succeeded` arrives quoting only
    # the `pi_…`, which intersects nothing. Left unadopted the attempt stays
    # `pending`, `_settled_attempt` finds it not, and a later refund silently
    # returns zero (F-ORD-1). Adopt the id onto the single pending attempt for
    # this gateway — and only when there is exactly one, so two live checkouts
    # are never guessed between.
    if event.order_number and event.payment_id:
        pending = [
            transaction
            for transaction in order.payment_transactions
            if transaction.gateway == gateway
            and transaction.status == PaymentTransactionStatusEnum.PENDING.value
            # Only an attempt still waiting for its payment handle — the
            # hosted-Checkout `cs_…` row this is for. One that already holds a
            # different payment (an Apple Pay `pi_…`) is a different attempt.
            and not transaction.payment_id
        ]
        if len(pending) == 1:
            _apply_to_attempt(pending[0], event, status)
            return pending[0]
    return None


def _status_for_attempt(order: Order, event: GatewayEvent):
    """
    The status this event moves the *attempt* to, or None to leave it as it is.

    A partial refund is the one place the event's own status must not be
    applied. Marking a settled attempt `refunded` for a partial drops it out of
    `SETTLED_STATUSES`, so the next `refund_order` finds no settled attempt and
    returns zero, and Ziina's `_is_paid` flips false and a fresh checkout mints
    a second intent against a paid order (F-ORD-7). Only a *full* refund unsettles.
    """
    status = _TRANSACTION_STATUSES.get(event.event_type)
    if status is PaymentTransactionStatusEnum.REFUNDED and not _is_full_refund(
        order, event
    ):
        return None
    # An underpaid success is not a success the attempt may record. Settling it
    # here would make `_is_paid` true for an order `_handle_payment_succeeded`
    # is about to refuse to confirm — the customer could not pay the difference
    # (a paid order refuses a new session) and the expiry sweep would never
    # close it out. The attempt keeps its status; `raw_status` still says what
    # the gateway reported, and the CRITICAL log says why it was not believed.
    if status is PaymentTransactionStatusEnum.SUCCEEDED and _is_underpaid(order, event):
        return None
    return status


def _is_underpaid(order: Order, event: GatewayEvent) -> bool:
    """Whether the gateway says it captured less than the order costs (F-ORD-19)."""
    if event.amount_captured is None or order.total is None:
        return False
    return event.amount_captured < int(money(order.total) * 100)


def _apply_to_attempt(
    transaction: PaymentTransaction, event: GatewayEvent, status
) -> None:
    """Bring one attempt row in step with *event*, given its resolved *status*."""
    # Stripe's Payment Intent does not exist until the customer pays, so this is
    # where a Stripe attempt learns its own payment handle.
    if event.payment_id and not transaction.payment_id:
        transaction.payment_id = event.payment_id
    # A cancel or a failure arriving after a success is a late duplicate, not a
    # reversal — gateways reorder deliveries and Ziina emits a status per
    # transition with no ordering guarantee at all. Only a refund or a dispute
    # may move an attempt off `succeeded`, because only those two actually undo it.
    if status is not None and not (
        transaction.is_settled
        and status
        not in (
            PaymentTransactionStatusEnum.REFUNDED,
            PaymentTransactionStatusEnum.DISPUTED,
        )
    ):
        transaction.status = status.value
    transaction.raw_status = event.raw_type[:60]
    if event.error_code:
        transaction.error_code = event.error_code[:80]
    if event.error_message:
        transaction.error_message = event.error_message[:2000]
    if event.failure_reason is not None:
        transaction.failure_reason = event.failure_reason.value


#: What each outcome means for the attempt's own row. `UNHANDLED` never gets
#: here, and `CANCELLED` deliberately does not clear a settled row — a cancel
#: arriving after a success is a late duplicate, not a reversal.
_TRANSACTION_STATUSES = {
    PaymentEventType.SUCCEEDED: PaymentTransactionStatusEnum.SUCCEEDED,
    PaymentEventType.FAILED: PaymentTransactionStatusEnum.FAILED,
    PaymentEventType.CANCELLED: PaymentTransactionStatusEnum.CANCELLED,
    # No status of its own on the attempt: `CANCELLED` is already spelled "the
    # customer walked away", which is exactly what an expiry is. A new column
    # value would split one fact across two words for no reader's benefit —
    # `raw_status` keeps `checkout.session.expired` for anyone who needs to know
    # which way the walking-away was noticed.
    PaymentEventType.EXPIRED: PaymentTransactionStatusEnum.CANCELLED,
    PaymentEventType.REFUNDED: PaymentTransactionStatusEnum.REFUNDED,
    PaymentEventType.DISPUTED: PaymentTransactionStatusEnum.DISPUTED,
}


#: Statuses a "payment succeeded" push has nothing left to do for. Not the same
#: set as "cannot reach `confirmed`" — an order further down the chain is
#: fulfilled rather than terminal, and telling a human to refund it would be
#: wrong in the loudest available way.
_ALREADY_PAID_FOR = frozenset(
    {
        OrderStatusEnum.CONFIRMED,
        OrderStatusEnum.ARRIVED_AT_POS,
        OrderStatusEnum.PACKED,
        OrderStatusEnum.OUT_FOR_DELIVERY,
        OrderStatusEnum.DELIVERED,
    }
)


async def _handle_payment_succeeded(
    db: AsyncSession,
    gateway: str,
    order: Order,
    event: GatewayEvent,
    *,
    settled_before: set[str] | None = None,
    matched: PaymentTransaction | None = None,
) -> None:
    payment_id = event.payment_id or event.session_id

    # Already paid for and already moving. `arrived_at_pos` belongs here as much
    # as `confirmed` does: confirmation now lands the arrival in the same act
    # for every zone without a shared run, so by the time a gateway's retry
    # arrives — and they all retry — the order has usually gone one further.
    # Reading only `confirmed` sent those down the terminal-status branch below
    # and logged a critical about money taken for an order that will not be
    # fulfilled, for the entirely ordinary event of a webhook being delivered
    # twice.
    if order.status in _ALREADY_PAID_FOR:
        # What was settled before this event arrived — see `_apply_event`. Read
        # from the live rows only when a caller has not taken the snapshot.
        settled_ids = (
            settled_before
            if settled_before is not None
            else {
                t.payment_id
                for t in order.payment_transactions
                if t.is_settled and t.payment_id
            }
        )
        # A *distinct* successful charge on an order we already have settled
        # money for is not a redelivery — those quote a `payment_id` we settled
        # — it is a second charge, real money taken twice (F-ORD-11). Shout,
        # record it so it shows in admin, and give the duplicate back.
        if event.payment_id and settled_ids and event.payment_id not in settled_ids:
            await _record_and_refund_duplicate(
                db, gateway, order, event, matched=matched
            )
            return
        if payment_id:
            order.payment_id = payment_id
        logger.info(
            "Payment succeeded webhook skipped — order %s is already %s",
            order.order_number,
            order.status.value,
        )
        return

    # An order that has already finished cannot be un-finished by a late
    # payment event. CANCELLED is the dangerous one: cancelling returns every
    # line's stock (order_service.update_status), so confirming it again would
    # put the order back into the kitchen holding no claim on ingredients that
    # may since have been sold twice. Gateways genuinely do deliver these —
    # a customer pays on a tab left open after the shop cancelled — so it is
    # recorded loudly for a human to refund rather than silently applied.
    if not order_lifecycle.can_transition(order.status, OrderStatusEnum.CONFIRMED):
        if payment_id:
            order.payment_id = payment_id
        logger.critical(
            "Payment succeeded for order %s in terminal status %s "
            "(gateway=%s payment=%s) — money was taken for an order that will "
            "not be fulfilled. Refund manually.",
            order.order_number,
            order.status,
            order.payment_provider,
            payment_id,
        )
        return

    # The gateway is the authority on what actually landed. If it captured less
    # than the order costs — a tampered amount, a currency mix-up, a capture
    # short of the authorisation — confirming would ship goods that were not
    # paid for. Refuse, loudly, and leave the order for a human (F-ORD-19).
    if event.amount_captured is not None:
        owed_minor = int(money(order.total) * 100)
        if event.amount_captured < owed_minor:
            logger.critical(
                "Payment for order %s captured %s of %s minor units — refusing "
                "to confirm an underpaid order (gateway=%s payment=%s). Manual "
                "review required.",
                order.order_number,
                event.amount_captured,
                owed_minor,
                order.payment_provider,
                payment_id,
            )
            # Parked for a person, visibly: the attempt keeps its status (see
            # `_status_for_attempt`) and carries why. The expiry sweep will not
            # cancel an order holding one — money was taken — and the sweeps
            # that ask gateways stop asking about it.
            if matched is not None:
                matched.error_code = UNDERPAID
            return

    if payment_id:
        order.payment_id = payment_id
    # The money has landed, so now the order becomes work: `transition` schedules
    # its arrival on the way through, and lands it there and then unless it is
    # waiting for a shared run. Before this the customer had only opened a
    # payment page, and a kitchen already shouted at about it would be baking
    # against a charge that might never be made.
    await order_lifecycle.transition(db, order, OrderStatusEnum.CONFIRMED)

    order_response = await order_service.to_response(db, order)

    logger.info(
        "Payment confirmed: order=%s gateway=%s payment=%s",
        order.order_number,
        order.payment_provider,
        payment_id,
    )

    # Sent once this transaction commits, not awaited inside it. Confirming took
    # the order row `FOR UPDATE` and the branch's inventory advisory lock
    # (`source_event_service.accept_order`), and both are held to the commit —
    # so two Resend round-trips awaited here were a p50 of ~4s that every till
    # sale at this branch posting stock spent queued behind a mail provider. A
    # rollback (a 500 the gateway will retry) sends nothing, and the retry sends
    # them once. The register push rides the same way (`push_service`).
    await order_service.send_confirmation_emails_after_commit(db, order_response)


#: Marks an attempt whose gateway reported a capture short of the order total:
#: money moved, the order was not confirmed, and a person has to decide.
UNDERPAID = "underpaid"

#: Attempt statuses a gateway may still turn into a payment. A decline is one of
#: them: a Paymob intention can take a successful retry after a declined card,
#: on the same attempt.
RECONCILABLE_ATTEMPT_STATUSES = (
    PaymentTransactionStatusEnum.PENDING.value,
    PaymentTransactionStatusEnum.FAILED.value,
)

#: Marks the row of a second charge this application gave back, so its own
#: refund webhook is not mistaken for a refund of the order (`_handle_refund`).
_DUPLICATE_CHARGE = "duplicate_charge"


async def _record_and_refund_duplicate(
    db: AsyncSession,
    gateway: str,
    order: Order,
    event: GatewayEvent,
    *,
    matched: PaymentTransaction | None = None,
) -> None:
    """
    A second, distinct successful charge on an already-paid order (F-ORD-11).

    The customer paid once and the order is already moving, so this money must
    go straight back. It is recorded as its own `payment_transactions` row first
    — so the second charge is visible in admin and not conjured out of a log
    line — then refunded in full through the gateway that took it. The refund
    key names the duplicate's own payment id, so a retried delivery of this same
    duplicate dedupes into one refund rather than chasing the money twice.

    Never raises: a gateway that cannot be reached leaves the row marked settled
    and the CRITICAL log standing, which is what the reconciliation list reads —
    exactly like `refund_order`, and for the same reason.

    When the second charge came through an attempt already on file — a second
    checkout, or the Apple Pay intention beside a hosted one — that attempt's
    row *is* the record of it, and is used rather than inserting another: a new
    row would repeat its `(gateway, session_id)` and violate
    `uq_payment_transactions_gateway_session`, failing the webhook forever.
    """
    captured = (
        money(Decimal(event.amount_captured) / 100)
        if event.amount_captured is not None
        else money(order.total)
    )
    logger.critical(
        "DOUBLE PAYMENT on order %s: already paid, but %s reports a second "
        "successful charge %s for AED %s — recording and auto-refunding it.",
        order.order_number,
        gateway,
        event.payment_id,
        captured,
    )

    if matched is not None and matched.payment_id == event.payment_id:
        # This charge's own attempt row (a second checkout), already carrying
        # the duplicate's handle — `_record_transaction` adopted it.
        duplicate = matched
        duplicate.status = PaymentTransactionStatusEnum.SUCCEEDED.value
        duplicate.amount = captured
    else:
        # A row of its own. Without a session when that session is already on
        # file (a second transaction on one gateway session), which keeps it
        # clear of the per-gateway session index and off the kept payment's row.
        session_taken = any(
            t.gateway == gateway and t.session_id == event.session_id
            for t in order.payment_transactions
        )
        duplicate = PaymentTransaction(
            order_id=order.id,
            gateway=gateway,
            status=PaymentTransactionStatusEnum.SUCCEEDED.value,
            session_id=None if session_taken else event.session_id,
            payment_id=event.payment_id,
            amount=captured,
            currency="AED",
            raw_status=event.raw_type[:60],
        )
        order.payment_transactions.append(duplicate)
        db.add(duplicate)
    duplicate.error_code = _DUPLICATE_CHARGE
    await db.flush()

    provider = payment_gateway_router.PROVIDERS.get(gateway)
    if provider is None or not event.payment_id:
        logger.critical(
            "Duplicate charge on order %s cannot be auto-refunded here "
            "(gateway=%s payment=%s) — refund it by hand.",
            order.order_number,
            gateway,
            event.payment_id,
        )
        return

    try:
        result = await provider.refund(
            payment_id=event.payment_id,
            amount=captured,
            idempotency_key=f"dup-refund-{order.order_number}-{event.payment_id}",
            # A charge we have only just learned about has had nothing refunded
            # on it by us — the order's own refunds are against the other one.
            expected_prior_refunded=Decimal("0"),
        )
    except Exception:  # noqa: BLE001 — a failed refund must not 500 the webhook
        logger.exception(
            "Could not auto-refund the duplicate charge on order %s; it needs a person",
            order.order_number,
        )
        return

    duplicate.refund_id = result.refund_id
    duplicate.status = PaymentTransactionStatusEnum.REFUNDED.value
    duplicate.raw_status = result.raw_status or duplicate.raw_status
    logger.info(
        "Auto-refunded duplicate charge %s for order %s (%s, %s)",
        result.amount,
        order.order_number,
        result.refund_id,
        result.status,
    )


async def _handle_checkout_expired(db: AsyncSession, order: Order) -> bool:
    """
    A checkout nobody finished, closed out. Returns whether the order moved.

    **Cancelled rather than left where it was.** Nothing more is going to happen
    to either kind of order this sweeps. A `created` one never attempted a
    charge — the customer left the page; a `payment_failed` one attempted one
    and was declined and was never retried. Cancelling both is right, and it
    sends nothing to anybody: the cancellation email is dispatched by its
    callers, not by `transition`, and neither an abandoned checkout nor a
    dead declined attempt needs telling.

    Left where it is, it is not harmless. The row keeps whatever the checkout
    claimed when it was written: a redemption of its promo code, and — for a
    stock product — stock taken off the shelf at checkout and never put back.
    A `payment_failed` order used to also hold a place in the customer's
    first-orders count, which is the sharper loss: a declined card burned the
    new-customer coupon for good, because `orders_placed_by` counted it. That
    counting is now fixed at the source (`payment_failed` is excluded there and
    in `_redemptions_by`, alongside `cancelled`), and this sweep is the other
    half — it moves the dead attempt to `cancelled` so `_consequences` restocks
    it and releases its promo use rather than leaving both stranded.

    MM-20260820-001 showed the `created` half: opened at 05:16, abandoned,
    re-ordered as -002 at 05:28, and the first one went on holding a use of the
    NEW code for a sale that never existed.

    Cancelling gives all of that back through `_consequences`, which restocks
    and releases the promo use.

    Guarded twice on purpose. Only `created` and `payment_failed` may be
    touched — an expiry arriving after a successful payment is a late duplicate,
    not a reversal — and `_is_paid` is asked as well, because the status is our
    record of the money and this is precisely the case where our record could be
    the thing that is wrong. A wrongly cancelled order cannot be walked back:
    `cancelled` is terminal outside `ADMIN_RECOVERABLE`.
    """
    if order.status not in _SWEEPABLE_STATUSES:
        logger.info(
            "Checkout expiry ignored — order %s is already %s",
            order.order_number,
            getattr(order.status, "value", order.status),
        )
        return False

    if _is_paid(order):
        # Paid, and sitting at `created` anyway. That is a webhook we missed,
        # not an abandoned basket, and cancelling it would restock a box
        # somebody bought. Loud, because it means the confirmation never ran.
        logger.critical(
            "Order %s expired at the gateway but reads as paid — "
            "it needs reconciling by hand, not cancelling",
            order.order_number,
        )
        return False

    if await _gateway_reports_paid(order):
        # Our record says unpaid; the gateway, asked directly, says otherwise.
        # A webhook we never received. Cancelling would restock a box somebody
        # paid for — leave it for the reconcile sweep, which confirms it through
        # the ordinary door.
        logger.critical(
            "Order %s is unpaid here but its gateway reports a payment — not "
            "cancelling; the reconcile sweep will settle it",
            order.order_number,
        )
        return False

    moved = await order_lifecycle.transition(
        db, order, OrderStatusEnum.CANCELLED, on_invalid="skip"
    )
    if moved:
        logger.info(
            "Order %s cancelled: its checkout expired without a payment",
            order.order_number,
        )
    return moved


async def _gateway_reports_paid(order: Order) -> bool:
    """
    Whether any unsettled attempt on *order* is, per its own gateway, paid.

    Declined attempts are asked too — a Paymob intention can take a paid retry
    after a decline, on the same attempt. Every such attempt is asked, not only the one `order.payment_provider`
    names: an order that failed over from one gateway to another can hold an
    older attempt that was paid after all. A gateway not wired for
    `fetch_outcome` answers None and is simply not asked. A gateway that cannot
    be reached reads as "maybe" — this is the guard in front of a cancellation
    that cannot be walked back, and one more tick costs nothing.
    """
    for attempt in getattr(order, "payment_transactions", None) or []:
        if getattr(attempt, "error_code", None) == UNDERPAID:
            # Money was taken and a person has to decide; never cancelled here.
            return True
        if getattr(attempt, "status", None) not in RECONCILABLE_ATTEMPT_STATUSES:
            continue
        provider = payment_gateway_router.PROVIDERS.get(getattr(attempt, "gateway", ""))
        fetch = getattr(provider, "fetch_outcome", None)
        if fetch is None:
            continue
        try:
            outcome = await fetch(attempt)
        except Exception:  # noqa: BLE001 — unknown is not "unpaid"
            logger.warning(
                "Could not ask %s about %s before expiring it; leaving it this tick",
                attempt.gateway,
                order.order_number,
                exc_info=True,
            )
            return True
        if outcome is not None and outcome.event_type is PaymentEventType.SUCCEEDED:
            return True
    return False


#: How long an unpaid checkout is left alone before it is closed out without
#: the gateway's say-so. Stripe gives a Checkout Session 24 hours and then fires
#: `checkout.session.expired` itself, so this is deliberately well past that:
#: anything still `created` two days later is an event that never arrived — a
#: webhook dropped, a signature secret rotated mid-flight, a deploy that was
#: down for the one delivery Stripe made — rather than a customer still
#: deciding. Being late here costs a coupon use sitting idle for an extra day.
#: Being early would cancel a checkout somebody is still paying for.
_ABANDONED_AFTER = timedelta(hours=48)

#: The statuses this sweep may close out. `created` is an abandoned checkout;
#: `payment_failed` is a declined card nobody retried — both leave a promo use
#: and (for a stock line) drawn stock stranded, and a declined card additionally
#: sat in the customer's first-orders count until it was excluded there. Neither
#: is coming back to life on its own, so both are swept to `cancelled` once past
#: `_ABANDONED_AFTER`. `_handle_checkout_expired` still asks `_is_paid` before
#: touching either, so a missed success webhook is never cancelled.
_SWEEPABLE_STATUSES = (OrderStatusEnum.CREATED, OrderStatusEnum.PAYMENT_FAILED)


async def expire_stale_checkouts(db: AsyncSession, *, limit: int = 100) -> list[str]:
    """
    Cancel checkouts nobody finished and nobody told us about. Returns what moved.

    The backstop under `checkout.session.expired`, not a replacement for it. The
    webhook is the timely answer and arrives with the gateway's own word for
    what happened; this is what covers the delivery that never landed, and the
    orders written before the event was mapped at all.

    Its whole safety lives in `_handle_checkout_expired`, which refuses anything
    that is not still `created` or `payment_failed`, and anything that reads as
    paid — and that is why the transactions are eager-loaded here rather than
    left to a lazy
    fetch that would raise inside async SQLAlchemy: the paid check is the one
    that must never be skipped, and `items` is what the restock walks.

    Sequential, and small. A hundred a tick is far more than a shop this size
    abandons in a day, and one order failing must not take the rest with it.
    """
    now = datetime.now(timezone.utc)
    stale = (
        (
            await db.execute(
                select(Order)
                .options(
                    selectinload(Order.items),
                    selectinload(Order.payment_transactions),
                )
                .where(
                    Order.status.in_(_SWEEPABLE_STATUSES),
                    # A counter sale is never in this state waiting for a card
                    # page, and a cashier's open check is not this function's
                    # business.
                    Order.source == OrderSourceEnum.ONLINE.value,
                    Order.created_at <= now - _ABANDONED_AFTER,
                )
                .order_by(Order.created_at)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )

    cancelled: list[str] = []
    for order in stale:
        # Ours, not the gateway's: no webhook said this, we decided it from a
        # clock. `acting_as` puts that in the status history rather than
        # attributing the cancellation to Stripe.
        with acting_as(
            StatusSourceEnum.SYSTEM.value,
            note="checkout abandoned without payment",
        ):
            if await _handle_checkout_expired(db, order):
                cancelled.append(order.order_number)
    return cancelled


async def _handle_payment_failed(
    db: AsyncSession, order: Order, event: GatewayEvent
) -> None:
    if not await order_lifecycle.transition(
        db, order, OrderStatusEnum.PAYMENT_FAILED, on_invalid="skip"
    ):
        logger.info(
            "Payment failed event ignored — order %s already in status %s",
            order.order_number,
            order.status,
        )
        return

    order_response = await order_service.to_response(db, order)

    logger.warning(
        "Payment failed: gateway=%s event=%s order=%s reason=%s",
        order.payment_provider,
        event.raw_type,
        order.order_number,
        event.error_message or event.error_code or "unstated",
    )

    # After the commit, for the reason the confirmation is (see
    # `_handle_payment_succeeded`): this transaction holds the order row.
    await post_commit.defer(
        db,
        lambda: email_service.send_payment_failed(order_response),
        name=f"payment-failed-email:{order.order_number}",
    )


async def _handle_refund(db: AsyncSession, order: Order, event: GatewayEvent) -> None:
    """
    A refund is not automatically the whole order.

    Stripe fires `charge.refunded` for a partial too. This used to move the
    order to REFUNDED either way, so knocking AED 5 off a damaged box marked the
    whole order refunded, dropped it out of the fulfilment views and told the
    customer by email that all their money was on its way back. A partial is now
    recorded, the customer is told the amount that went back, and the order
    keeps the status it had.

    **Reached with the order row locked** (`_apply_event` takes it before
    touching any attempt). The admin refund route holds this row `FOR UPDATE`
    across its gateway call, and a gateway that answers its refund webhook
    quickly can deliver it inside that window. Read without the lock, this
    handler saw neither the admin's slice row nor its status move, set the
    total, and moved a just-cancelled order to `refunded` with a second email.
    Waiting on the lock and re-reading means it sees the committed refund and
    stands down.
    """

    # The refund of a second charge this application already gave back
    # (`_record_and_refund_duplicate`). It is money on a charge that was never
    # the order's, so it says nothing about how much of the *order* went back:
    # set onto `refunded_amount` it would read as the order refunded, and move
    # a live order to `refunded`.
    if event.payment_id and any(
        t.payment_id == event.payment_id and t.error_code == _DUPLICATE_CHARGE
        for t in order.payment_transactions
    ):
        logger.info(
            "Refund webhook for %s is the duplicate charge %s — order totals untouched",
            order.order_number,
            event.payment_id,
        )
        return

    # A refund this application issued itself (the admin refund path) is already
    # booked — its slice is on `refunded_amount`, its row exists, and any
    # full-refund status move is done. The webhook that follows it is an
    # acknowledgement, and acting on it again would double-count on Ziina (it
    # reports per-slice and the branch below adds) and re-fire the email. A
    # dashboard refund has no row here and falls through to be recorded.
    if event.refund_id and await _refund_already_recorded(db, order, event.refund_id):
        logger.info(
            "Refund webhook for %s acknowledged — %s already recorded",
            order.order_number,
            event.refund_id,
        )
        return

    # Whatever else this webhook means, it means money went back — and the
    # gateway's figure is the authority on how much, whoever issued it.
    #
    # Written for partials too, which is the case this used to lose entirely: a
    # refund made by hand in a Stripe dashboard moved the status and left
    # `refunded_amount` at zero, so the admin screen and the customer's email
    # both said nothing had been returned while the bank disagreed. It is also
    # what stops `refund_order` sending a second refund on top of a dashboard
    # one — `refundable_amount` subtracts it.
    #: Whether anything had gone back on this order before this webhook. Our own
    #: refunds (the cancellation and admin paths) book the amount *before* the
    #: gateway's webhook arrives, and have already told the customer.
    refunded_before = to_decimal(order.refunded_amount)
    already_refunded = refunded_before > 0

    if event.amount_refunded is not None:
        incoming = money(Decimal(event.amount_refunded) / 100)
        if event.cumulative:
            # Stripe's `charge.amount_refunded` is the running total on their
            # side, so it is what the order should read.
            order.refunded_amount = incoming
        else:
            # Ziina reports each refund's own slice, so the running total is
            # ours to keep — overwriting here lost every refund but the last
            # (F-ORD-13).
            order.refunded_amount = money(to_decimal(order.refunded_amount) + incoming)
        order.refunded_at = order.refunded_at or utcnow()

    is_full = _is_full_refund(order, event)

    if not is_full:
        logger.warning(
            "Partial refund on order %s (gateway=%s payment=%s): %s of %s minor "
            "units refunded. Order status left at %s — adjust by hand if the "
            "whole order is being unwound.",
            order.order_number,
            order.payment_provider,
            event.payment_id,
            event.amount_refunded,
            event.amount_captured,
            order.status,
        )
        # Only money this webhook is the first to report. Our own refunds book
        # the amount and tell the customer before their webhook lands, and
        # `refund_id` does not always arrive to recognise them by (Stripe's
        # newer API versions leave the refund list off the charge) — but the
        # total then has not moved, and that is enough to stay quiet.
        newly_refunded = money(to_decimal(order.refunded_amount) - refunded_before)
        if newly_refunded > 0:
            partial_response = await order_service.to_response(db, order)
            await post_commit.defer(
                db,
                lambda: email_service.send_partial_refund_notification(
                    partial_response, amount=newly_refunded
                ),
                name=f"partial-refund-email:{order.order_number}",
            )
        return

    if order.status == OrderStatusEnum.REFUNDED:
        logger.info(
            "Refund webhook skipped — order %s is already refunded",
            order.order_number,
        )
        return

    # `disputed` is in the widening too: a refund issued to settle a
    # chargeback still means the money went back, and that is the fact the
    # order should end on.
    moved = await order_lifecycle.transition(
        db,
        order,
        OrderStatusEnum.REFUNDED,
        extra_from=_MONEY_FACTS_FROM | {OrderStatusEnum.DISPUTED},
        on_invalid="skip",
    )
    if not moved and already_refunded:
        # The order is somewhere a refund cannot take it — typically `cancelled`
        # by the admin refund that issued this very money, which already told
        # the customer. A second email would be the same refund announced twice.
        # (A refund made by hand in the gateway's dashboard on an order whose
        # automatic refund had failed still mails: nothing had gone back before.)
        logger.info(
            "Refund recorded on %s; status left at %s and no second email sent",
            order.order_number,
            order.status,
        )
        return
    order_response = await order_service.to_response(db, order)

    logger.info(
        "Refund processed: order=%s gateway=%s payment=%s",
        order.order_number,
        order.payment_provider,
        event.payment_id,
    )

    # After the commit: this handler holds the order row `FOR UPDATE` (see
    # `_apply_event`), and an admin refund or cancellation queues on it.
    await post_commit.defer(
        db,
        lambda: email_service.send_refund_notification(order_response),
        name=f"refund-email:{order.order_number}",
    )


def _is_full_refund(order: Order, event: GatewayEvent) -> bool:
    """
    Whether this refund unwound the entire charge.

    The gateway's own "nothing left on this charge" flag is authoritative when
    it sends one — Stripe does. The amounts are the fallback, and the second
    fallback is the order's own total, which is what answers it for Ziina: their
    refund object carries what was refunded and never what was originally
    captured, so the only thing to compare against is what we charged.

    When none of the three is readable the answer is "yes". Treating an unknown
    as full preserves the behaviour every refund had before partials were told
    apart, so an unrecognised payload cannot quietly leave a fully-refunded
    order looking unrefunded.
    """
    if event.fully_refunded is not None:
        return bool(event.fully_refunded)
    if event.amount_refunded is not None and event.amount_captured:
        return event.amount_refunded >= event.amount_captured
    if event.amount_refunded is not None and order.total is not None:
        return event.amount_refunded >= int(Decimal(str(order.total)) * 100)
    return True


async def _handle_dispute(db: AsyncSession, order: Order, event: GatewayEvent) -> None:
    """
    Chargeback filed — mark order as DISPUTED and log CRITICAL so it surfaces
    in monitoring. No customer email — this requires manual admin review.

    A chargeback can arrive after anything, including a refund the map calls
    terminal — the bank does not consult our state machine — so the widening
    covers every status a dispute has ever landed on.
    """
    await order_lifecycle.transition(
        db,
        order,
        OrderStatusEnum.DISPUTED,
        extra_from=_MONEY_FACTS_FROM | {OrderStatusEnum.REFUNDED},
        on_invalid="skip",
    )
    logger.critical(
        "CHARGEBACK FILED: order=%s gateway=%s payment=%s "
        "— immediate manual review required",
        order.order_number,
        order.payment_provider,
        event.payment_id,
    )


def refundable_amount(order: Order) -> Decimal:
    """
    What the customer gets back: what they bought, and none of the fees.

    The shop's rule, and it is a commercial one rather than an arithmetic one.
    The delivery fee bought a van that was booked and — on an undelivered order —
    usually already drove; the low-order fee bought the same thing. Handing
    those back means paying twice for a journey that happened. So the refund is
    the goods at the price actually charged for them: subtotal less whatever
    discount was applied, which is exactly `total` minus the fees.

    Reads `total` rather than recomputing from `subtotal - discount`, because
    `total` is what the card was charged and any drift between the two would
    show up as a refund the customer disputes. Whatever is left after taking the
    fees off it is, by construction, the money that bought cake.

    Never more than is left to refund, so a second call after a partial refund
    made in a dashboard cannot overdraw the charge.

    Subtracts what has already gone back from the *goods*, not from the total:
    `max(goods - already, 0)`. It once subtracted from the total
    (`min(goods, total - already)`), which is the same figure on the first call —
    when `already` is zero, the only way the automatic cancel path ever reaches
    here — but diverges the moment a partial has been made: refunding the whole
    goods amount over several partials would still report the fees as refundable
    and let a later partial hand them back. Taking `already` off the goods keeps
    the fees out of reach on every call, so `refundable_amount(order) == 0` means
    exactly "all refundable goods have been returned". That is the figure the
    admin refund path caps each partial against and the one it reads to decide a
    refund is now full — deliberately less than `order.total` for any order that
    charged delivery or a low-order fee.
    """
    total = Decimal(str(order.total or 0))
    fees = Decimal(str(order.delivery_fee or 0)) + Decimal(
        str(order.low_order_fee or 0)
    )
    goods = max(total - fees, Decimal("0"))
    already = Decimal(str(order.refunded_amount or 0))
    return max(goods - already, Decimal("0"))


def _refund_key(order: Order, amount: Decimal) -> str:
    """
    A stable name for "this refund", so asking twice is asking once.

    Derived from the order and the amount rather than randomly, because the
    whole point is that two independent callers — an admin click and the retry
    behind it, a webhook and a status transition — produce the *same* key and
    therefore the same refund. A random key would make each of them a new one.

    Both gateways accept it: Stripe as its idempotency header, Ziina as the
    refund's own client-generated primary key.
    """
    return f"refund-{order.order_number}-{amount:.2f}"


async def refund_order(
    db: AsyncSession,
    order: Order,
    *,
    amount: Decimal | None = None,
) -> Decimal:
    """
    Send money back for an order that is not going to arrive.

    Returns what was refunded, or zero when there was nothing to do — which is
    the ordinary answer for a cash order, an unpaid one, or one already
    refunded, and is not a failure in any of those cases.

    **Called automatically when an order is cancelled or marked undelivered.**
    That is the shop's decision and it is the right one for a business that
    takes payment up front: the alternative is a second manual step that gets
    forgotten, and the failure mode of forgetting is a customer who paid for a
    cake they never got. The cost of the decision is that money moves on a
    status change, which is why the idempotency below is not optional.

    Deliberately quiet on failure. A gateway that is unreachable must not
    prevent an order being cancelled — the cancellation is a fact about the
    kitchen, the refund is a fact about a bank, and holding the first hostage to
    the second leaves the shop unable to stop making a cake. The failure is
    logged and the order carries `refunded_amount = 0`, which is what the
    admin's refund list reads.
    """
    if order.payment_method != CARD:
        return Decimal("0")

    attempt = await _settled_attempt(db, order)
    if attempt is None or not attempt.payment_id:
        # Nothing was ever charged through a gateway we can call back. A cash
        # order, or a card attempt that never reached a payment handle.
        return Decimal("0")
    if attempt.refund_id:
        # Already refunded through here. The amount is on the order.
        return Decimal("0")

    payable = refundable_amount(order)
    requested = payable if amount is None else min(amount, payable)
    if requested <= 0:
        return Decimal("0")

    gateway = payment_gateway_router.PROVIDERS.get(attempt.gateway)
    if gateway is None:
        logger.error(
            "Order %s was paid on %s, which this build cannot refund",
            order.order_number,
            attempt.gateway,
        )
        return Decimal("0")

    # ── The retry-safety invariant. Read before touching anything above. ──
    #
    # This gateway call happens *inside* the caller's open transaction, and the
    # writes below it (`refunded_amount`, `refund_id`) are only flushed — they
    # commit with the request. So the dangerous window is real: the gateway can
    # move the money and the transaction can then roll back, leaving the
    # database with no record that it did.
    #
    # What makes that window survivable is that a retry reconstructs the *same*
    # request bit-for-bit, so the gateway's idempotency dedupes it:
    #
    #   * `refundable_amount` reads only columns the rollback restored —
    #     `total`, the two fees, `refunded_amount` — so `requested` recomputes
    #     to the identical figure. This is the load-bearing part: the very
    #     rollback that lost our record also rewound every input to the key.
    #   * `_refund_key` derives from order number + that amount and nothing
    #     else. No timestamp, no uuid4, no attempt counter.
    #
    # Recording the attempt durably *before* the call — the properly designed
    # outbox shape — needs somewhere to put it, and neither `order_payments`
    # nor anything else has a pending-refund column today; inventing one is a
    # migration this fix deliberately avoids. Until that exists, the invariant
    # above is the safety. Breaking it looks innocent: seeding the key with
    # anything non-deterministic, mutating `refunded_amount` before this call,
    # or letting `requested` depend on state this same transaction changed
    # would each turn a retried rollback into a second, real refund.
    try:
        result = await gateway.refund(
            payment_id=attempt.payment_id,
            amount=requested,
            idempotency_key=_refund_key(order, requested),
            # Restored by the same rollback that would lose our record of this
            # call, so a retry states the same prior — see the invariant above.
            expected_prior_refunded=money(to_decimal(order.refunded_amount)),
        )
    except Exception:  # noqa: BLE001 — see the docstring
        logger.exception(
            "Could not refund %s for order %s; it needs a person",
            requested,
            order.order_number,
        )
        return Decimal("0")

    order.refunded_amount = Decimal(str(order.refunded_amount or 0)) + result.amount
    order.refunded_at = order.refunded_at or utcnow()
    attempt.refund_id = result.refund_id
    logger.info(
        "Refunded AED %s for %s (%s, %s)",
        result.amount,
        order.order_number,
        result.refund_id,
        result.status,
    )
    return result.amount


async def issue_admin_refund(
    db: AsyncSession,
    order: Order,
    *,
    amount: Decimal,
) -> GatewayRefund:
    """
    A refund a person asked for, on an order that has already been delivered.

    Unlike `refund_order` — fire-and-forget on a cancellation, which swallows a
    gateway failure so the cancellation still stands and refunds only once — this
    is interactive and repeatable:

    * A gateway failure is **raised**, not swallowed. The admin pressed a button
      and is owed the truth; there is no cancellation whose integrity depends on
      this returning quietly.
    * It supports **many** refunds over the life of an order. `refund_order`
      short-circuits on `attempt.refund_id`; this does not, because a refund here
      is recorded as its own row (see `_record_refund_slice`) rather than by
      stamping the settled attempt, so the attempt keeps its `succeeded` status
      and its handle and every partial can find it again.

    The amount is capped at `refundable_amount(order)` — the goods not yet
    returned. When this refund brings that to zero the order is fully refunded,
    and a delivered order is moved to `cancelled` to say so; the move is
    money-only (see the `previous == DELIVERED` guard in
    `order_lifecycle._consequences`), because the goods were handed over and
    there is nothing to restock or call off.
    """
    requested = money(amount)
    if requested <= 0:
        raise BadRequestError("Refund amount must be greater than zero")

    remaining = refundable_amount(order)
    if requested > remaining:
        raise BadRequestError(
            f"Refund of {requested} exceeds the {remaining} still refundable on "
            f"order {order.order_number}"
        )

    attempt = await _settled_attempt(db, order)
    if attempt is None or not attempt.payment_id:
        raise BadRequestError(
            f"Order {order.order_number} has no settled card payment to refund"
        )

    gateway = payment_gateway_router.PROVIDERS.get(attempt.gateway)
    if gateway is None:
        raise BadRequestError(
            f"Order {order.order_number} was paid on {attempt.gateway}, which "
            "this build cannot refund"
        )

    # The idempotency key names the cumulative total this refund brings the order
    # to, not this slice — and that difference is what makes multiple partials
    # safe. `_refund_key` is otherwise the same helper `refund_order` uses.
    #
    # Retry-safety (the invariant `refund_order` documents at length): the key is
    # derived only from the order number and `refunded_amount + requested`. A
    # rollback restores `refunded_amount` and `requested` is the request body, so
    # a retry reconstructs the identical key and the gateway dedupes it. Two
    # partials of the *same* slice amount land on *different* cumulative totals,
    # so they are correctly two refunds rather than one — the collision the
    # slice-keyed `refund-{order}-{amount}` would have had.
    cumulative_target = money(to_decimal(order.refunded_amount) + requested)
    result = await gateway.refund(
        payment_id=attempt.payment_id,
        amount=requested,
        idempotency_key=_refund_key(order, cumulative_target),
        expected_prior_refunded=money(to_decimal(order.refunded_amount)),
    )
    _record_refund_slice(order, attempt, result)
    logger.info(
        "Admin refunded AED %s for %s (%s, %s) — %s still refundable",
        result.amount,
        order.order_number,
        result.refund_id,
        result.status,
        refundable_amount(order),
    )

    if refundable_amount(order) == 0 and order.status == OrderStatusEnum.DELIVERED:
        await order_lifecycle.transition(
            db,
            order,
            OrderStatusEnum.CANCELLED,
            extra_from={OrderStatusEnum.DELIVERED},
        )
    return result


def _record_refund_slice(
    order: Order, attempt: PaymentTransaction, result: GatewayRefund
) -> None:
    """
    Book one gateway refund: onto the order's running total, and as its own row.

    A row per refund rather than stamping `attempt.refund_id`, for three reasons.
    The attempt holds one handle and overwriting it loses every earlier refund's;
    a `refunded` row is not in `SETTLED_STATUSES` (`{succeeded}`) so it stays
    invisible to `_settled_attempt`, leaving the settled attempt — and therefore
    `refund_order`'s short-circuit and Ziina's paid check — untouched; and the
    row's `refund_id` is what the refund webhook matches on to know it is
    acknowledging a refund this path already booked, rather than a dashboard one
    it must still record (see `_refund_already_recorded`). Mirrors the shape of
    `_record_and_refund_duplicate`.

    **No `payment_id` on the row.** It used to copy the attempt's, and
    `uq_payment_transactions_gateway_payment` is unique on `(gateway,
    payment_id)` — so the first admin refund on any order raised at flush,
    *after* the gateway had already sent the money back, and the request rolled
    the record of it away. The row is found by `refund_id` and `order_id`, never
    by payment handle, and leaving the handle on the attempt alone also keeps a
    later webhook quoting it from matching a slice instead of the attempt.
    """
    order.refunded_amount = money(to_decimal(order.refunded_amount) + result.amount)
    order.refunded_at = order.refunded_at or utcnow()
    order.payment_transactions.append(
        PaymentTransaction(
            order_id=order.id,
            gateway=attempt.gateway,
            status=PaymentTransactionStatusEnum.REFUNDED.value,
            refund_id=result.refund_id,
            amount=result.amount,
            currency="AED",
            raw_status="admin.refund",
        )
    )


async def _refund_already_recorded(
    db: AsyncSession, order: Order, refund_id: str
) -> bool:
    """
    Whether a refund with this gateway handle is already booked on the order.

    True for a refund `issue_admin_refund` made: its slice is on
    `refunded_amount`, its row exists, and any full-refund status move is done —
    so the gateway's refund webhook is confirmation, not new work, and adding it
    again would double-count (Ziina reports per-slice and `_handle_refund` adds).
    False for a refund made in a gateway dashboard, which has no row here yet and
    is the webhook's to record.
    """
    row = (
        await db.execute(
            select(PaymentTransaction.id).where(
                PaymentTransaction.order_id == order.id,
                PaymentTransaction.refund_id == refund_id,
            )
        )
    ).first()
    return row is not None


async def _settled_attempt(db: AsyncSession, order: Order) -> PaymentTransaction | None:
    """
    The attempt that actually took the money.

    `payment_transactions` holds one row per try, and a customer who abandoned a
    card screen twice before paying leaves three. Only the settled one has a
    handle worth refunding against.

    **Queried rather than read off the relationship.** This is reached from
    `order_lifecycle._consequences`, which every cancellation goes through —
    the admin console, a courier webhook, a register, the checkout. Only one of
    those could ever be persuaded to eager-load the collection, and under
    asyncpg touching an unloaded one is a `MissingGreenlet` rather than a lazy
    query. So the admin console answered 500 to every attempt to cancel a card
    order, and the traceback named a refund helper rather than the cancellation
    the person had asked for.
    """
    rows = (
        (
            await db.execute(
                select(PaymentTransaction).where(
                    PaymentTransaction.order_id == order.id
                )
            )
        )
        .scalars()
        .all()
    )
    for attempt in rows:
        if attempt.is_settled and attempt.payment_id:
            return attempt
    return None


async def get_status(
    db: AsyncSession,
    order_number: str,
    *,
    user_id: uuid.UUID | None = None,
    admin: bool = False,
) -> dict:
    """Return payment status for an order."""
    order = await _load_order(db, order_number)
    _assert_may_act_on(order, user_id, admin)

    return {
        "order_number": order.order_number,
        "payment_provider": order.payment_provider,
        "payment_method": order.payment_method,
        "payment_id": order.payment_id,
        "paid": _is_paid(order),
        "order_status": order.status,
    }
