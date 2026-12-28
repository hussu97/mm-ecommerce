"""
Which email an order earns, and what is in it.

Three places move an order — the admin's status endpoint, Stripe's webhooks and
the couriers' — and each of them used to decide independently which emails
existed. That is why a courier marking an order delivered notified nobody. The
decision lives in `email_service.notify_status_change` now, so it is testable
once rather than in three shapes.
"""

from __future__ import annotations

import html as html_lib
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.order import DeliveryMethodEnum, OrderStatusEnum
from app.schemas.fulfilment import FulfilmentResponse, PickupBranchResponse
from app.schemas.order import OrderItemResponse, OrderResponse
from app.services import email_service

NOW = datetime(2026, 8, 4, 12, 0, tzinfo=timezone.utc)

BRANCH = PickupBranchResponse(
    id=uuid.uuid4(),
    reference="K001",
    name="Melting Moments Cakes",
    name_ar="ملتينج مومنتس كيكس",
    address="Garden Tower 1 Shop no 1, Al Majaz 3, Sharjah",
    address_ar="جاردن تاور 1 محل رقم 1، المجاز 3، الشارقة",
    city="Sharjah",
    city_ar="الشارقة",
    phone="06 552 1234",
    latitude=25.3304139,
    longitude=55.3736131,
    maps_url="https://www.google.com/maps/search/?api=1&query=25.3304139,55.3736131",
    opening_from="09:00",
    opening_to="23:00",
)


# Distinguishes "caller said nothing" (use the default delivery snapshot) from
# "caller passed None" (a pickup order, which genuinely has no snapshot).
_UNSET: dict = {}


def _order(
    *,
    status: OrderStatusEnum = OrderStatusEnum.CONFIRMED,
    method: DeliveryMethodEnum = DeliveryMethodEnum.DELIVERY,
    stage: str = "preparing",
    estimated_at: datetime | None = None,
    precision: str | None = "time",
    tracking_url: str | None = None,
    tracking_by_sms: bool = False,
    courier_managed: bool = False,
    branch: PickupBranchResponse | None = None,
    payment_id: str | None = "pi_test",
    payment_method: str | None = "stripe",
    source: str | None = "online",
    refunded_amount: float = 0.0,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    shipping_address_snapshot: dict | None = _UNSET,
    **stamps,
) -> OrderResponse:
    return OrderResponse(
        id=uuid.uuid4(),
        order_number="MM-20260804-014",
        user_id=None,
        email="customer@example.com",
        customer_name=customer_name,
        customer_phone=customer_phone,
        delivery_method=method,
        delivery_fee=15.0,
        subtotal=250.0,
        discount_amount=25.0,
        total=240.0,
        status=status,
        promo_code_used="WELCOME10",
        shipping_address_snapshot=(
            {
                "first_name": "Layla",
                "last_name": "Al Nuaimi",
                "address_line_1": "Villa 14, Al Majaz 3",
                "city": "Sharjah",
                "phone": "+971501234567",
            }
            if shipping_address_snapshot is _UNSET
            else shipping_address_snapshot
        ),
        payment_method=payment_method,
        payment_provider="stripe",
        payment_id=payment_id,
        refunded_amount=refunded_amount,
        vat_rate=0.05,
        vat_amount=11.43,
        total_excl_vat=228.57,
        notes="Happy Birthday Sara",
        admin_notes=None,
        created_at=NOW - timedelta(hours=1),
        updated_at=NOW,
        source=source,
        items=[
            OrderItemResponse(
                id=uuid.uuid4(),
                product_id=uuid.uuid4(),
                product_name="Belgian Chocolate Brownie Box",
                product_sku="BRW-12",
                quantity=2,
                base_price=110.0,
                options_price=15.0,
                unit_price=125.0,
                total_price=250.0,
                selected_options_snapshot=[{"option_name": "12 pieces"}],
            )
        ],
        fulfilment=FulfilmentResponse(
            method=method.value,
            stage=stage,
            estimated_at=estimated_at,
            precision=precision,
            tracking_url=tracking_url,
            tracking_by_sms=tracking_by_sms,
            courier_managed=courier_managed,
            branch=branch,
            **stamps,
        ),
    )


def body(message: dict) -> str:
    """
    The message as a reader sees it.

    Two things stand between the source and the copy. Jinja autoescapes, so
    every apostrophe and ampersand that arrived through a variable is `&#39;`
    and `&amp;`; and a sentence in a template is wrapped across lines with
    indentation, so it contains whitespace a reader never sees. Asserting
    against the raw HTML means asserting against both of those rather than
    against the copy, and the copy is the thing under test.
    """
    return re.sub(r"\s+", " ", html_lib.unescape(message["html"]))


@pytest.fixture
def sent(monkeypatch):
    """Capture what would have gone to Resend, and never touch the database."""
    outbox: list[dict] = []

    def _fake_send(to, subject, html):
        outbox.append({"to": to, "subject": subject, "html": html})
        return {"status": "sent", "resend_id": "re_test", "error": None}

    async def _no_log(*_args, **_kwargs):
        return None

    monkeypatch.setattr(email_service, "_send", _fake_send)
    monkeypatch.setattr(email_service, "_log", _no_log)
    return outbox


# ── which email ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected",
    [
        (OrderStatusEnum.CONFIRMED, "confirmed"),
        (OrderStatusEnum.OUT_FOR_DELIVERY, "out_for_delivery"),
        (OrderStatusEnum.DELIVERED, "delivered"),
        (OrderStatusEnum.CANCELLED, "cancelled"),
        (OrderStatusEnum.PAYMENT_FAILED, "payment_failed"),
        # Deliberately silent: the checkout page itself answers `created`, and a
        # dispute is a conversation with a bank rather than with a customer.
        (OrderStatusEnum.CREATED, None),
        (OrderStatusEnum.DISPUTED, None),
        # And `refunded` is silent now too. The refund is announced inside the
        # cancellation or the undelivered notice — the moment the customer
        # actually wants to know — so a second email when the status later
        # settles would be the same news twice, arriving after they have already
        # written in to ask where their money is.
        (OrderStatusEnum.REFUNDED, None),
    ],
)
async def test_every_status_sends_exactly_the_email_it_earns(status, expected, sent):
    acted = await email_service.notify_status_change(_order(status=status))
    assert acted == expected
    assert len(sent) == (1 if expected else 0)


@pytest.mark.asyncio
async def test_packed_is_the_come_and_get_it_email_for_a_collection_order(sent):
    order = _order(
        status=OrderStatusEnum.PACKED,
        method=DeliveryMethodEnum.PICKUP,
        stage="ready",
        estimated_at=NOW,
        precision="exact",
        branch=BRANCH,
    )
    assert await email_service.should_send_packed(order) is True
    assert await email_service.notify_status_change(order) == "packed"
    assert "Ready to collect" in sent[0]["subject"]


@pytest.mark.asyncio
async def test_packed_is_the_last_word_for_a_third_party_delivery(sent):
    """
    Nobody will tell us anything after this, so it is the last email the
    customer would ever get — which is exactly why it has to be sent.
    """
    order = _order(status=OrderStatusEnum.PACKED, stage="ready", courier_managed=False)
    assert await email_service.should_send_packed(order) is True
    assert await email_service.notify_status_change(order) == "packed"
    assert "On its way" in sent[0]["subject"]


@pytest.mark.asyncio
async def test_packed_says_nothing_when_a_rider_will_be_the_news(sent):
    """
    For a courier we book, "packed" means the box is on a shelf. The email worth
    having is the next one, when somebody is actually carrying it — and sending
    both turns the useful one into the second of two.
    """
    order = _order(status=OrderStatusEnum.PACKED, stage="ready", courier_managed=True)
    assert await email_service.should_send_packed(order) is False
    assert await email_service.notify_status_change(order) is None
    assert sent == []


@pytest.mark.asyncio
async def test_a_failed_handover_is_its_own_status(sent):
    """
    A rider who could not hand the parcel over used to leave the order reading
    `out_for_delivery`, so the mailer had to check the courier record ahead of
    the status map to avoid telling somebody their cake was on its way minutes
    after they watched a driver leave. It is a status now, so it is in the map
    with everything else and there is one path rather than two.
    """
    order = _order(
        status=OrderStatusEnum.UNDELIVERED,
        stage="undelivered",
        estimated_at=None,
        precision=None,
        courier_managed=True,
    )
    assert await email_service.notify_status_change(order) == "undelivered"
    assert "couldn't deliver" in sent[0]["subject"]
    assert "wasn't able to complete the delivery" in body(sent[0])
    assert len(sent) == 1, "one status, one email"


# ── what is in it ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_collection_email_carries_the_branch_and_its_map_link(sent):
    await email_service.send_order_packed(
        _order(
            status=OrderStatusEnum.PACKED,
            method=DeliveryMethodEnum.PICKUP,
            stage="ready",
            estimated_at=NOW,
            precision="exact",
            branch=BRANCH,
        )
    )
    html = body(sent[0])
    assert "Melting Moments Cakes" in html
    assert "Garden Tower 1 Shop no 1, Al Majaz 3, Sharjah" in html
    assert "Sharjah" in html
    assert BRANCH.maps_url in html
    assert "09:00" in html and "23:00" in html
    # One language, not both. This email is English because the order was placed
    # in English; the Arabic card is asserted in `test_email_locales`. It used to
    # stack the two, because an order recorded no locale and the email had to
    # hedge — `orders.locale` is what removed the need to.
    assert "ملتينج مومنتس كيكس" not in html


@pytest.mark.asyncio
async def test_the_out_for_delivery_email_leads_with_the_live_link(sent):
    await email_service.send_order_out_for_delivery(
        _order(
            status=OrderStatusEnum.OUT_FOR_DELIVERY,
            stage="on_the_way",
            estimated_at=NOW + timedelta(minutes=45),
            tracking_url="https://share.lalamove.com/?SG100250001",
            courier_managed=True,
            picked_up_at=NOW,
        )
    )
    html = body(sent[0])
    assert "https://share.lalamove.com/?SG100250001" in html
    assert "Track live" in html
    # "Arriving" became "Estimated delivery" — the same panel, worded as an
    # estimate rather than as an appointment.
    assert "Estimated delivery" in html


@pytest.mark.asyncio
async def test_an_order_email_never_names_the_courier(sent):
    """
    The storefront rule, enforced at the last place it could leak. The link says
    "track live", not "track your Lalamove booking".
    """
    await email_service.send_order_out_for_delivery(
        _order(
            status=OrderStatusEnum.OUT_FOR_DELIVERY,
            stage="on_the_way",
            estimated_at=NOW + timedelta(minutes=45),
            courier_managed=True,
            picked_up_at=NOW,
        )
    )
    text = body(sent[0]).lower()
    for word in ("lalamove", "noon send", "noon_send", "courier", "rider on demand"):
        assert word not in text


@pytest.mark.asyncio
async def test_a_delivery_with_no_estimate_shows_no_panel_rather_than_a_guess(sent):
    """
    Nothing to promise is a real answer, and an empty panel beats a made-up
    time on an email somebody is planning their afternoon around.
    """
    await email_service.send_order_cancelled(
        _order(
            status=OrderStatusEnum.CANCELLED,
            stage="settled",
            estimated_at=None,
            precision=None,
        )
    )
    html = body(sent[0])
    assert "Estimated delivery" not in html
    assert "Order cancelled" in html


@pytest.mark.asyncio
async def test_a_cancellation_only_mentions_a_refund_when_money_was_taken(sent):
    """Promising a refund on an unpaid order generates a support email a week later."""
    await email_service.send_order_cancelled(
        _order(status=OrderStatusEnum.CANCELLED, stage="settled", estimated_at=None)
    )
    assert "Your refund" in body(sent[0])

    sent.clear()
    await email_service.send_order_cancelled(
        _order(
            status=OrderStatusEnum.CANCELLED,
            stage="settled",
            estimated_at=None,
            payment_id=None,
        )
    )
    assert "Your refund" not in body(sent[0])


@pytest.mark.asyncio
async def test_a_cash_collection_order_is_not_promised_a_card_refund(sent):
    await email_service.send_order_cancelled(
        _order(
            status=OrderStatusEnum.CANCELLED,
            method=DeliveryMethodEnum.PICKUP,
            stage="settled",
            estimated_at=None,
            payment_method="cod",
        )
    )
    assert "Your refund" not in body(sent[0])


@pytest.mark.asyncio
async def test_a_collection_timeline_has_no_delivery_step(sent):
    """
    Greying out a stage nobody is waiting for reads as a stage that was skipped.
    """
    await email_service.send_order_packed(
        _order(
            status=OrderStatusEnum.PACKED,
            method=DeliveryMethodEnum.PICKUP,
            stage="ready",
            estimated_at=NOW,
            precision="exact",
            branch=BRANCH,
        )
    )
    html = body(sent[0])
    assert "Ready to collect" in html
    assert "Out for delivery" not in html


@pytest.mark.asyncio
async def test_a_render_failure_is_logged_against_the_order_not_raised(monkeypatch):
    """
    A cake that is baked and boxed must not be blocked by a typo in a Jinja
    file — and a courier webhook must not be rejected because we could not write
    about it. Lalamove would retry the whole event for a day.
    """
    logged: list[tuple] = []

    async def _capture(template, recipient, subject, result, order_number=None):
        logged.append((template, result["status"], order_number))

    monkeypatch.setattr(email_service, "_log", _capture)
    monkeypatch.setattr(
        email_service,
        "_render",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bad template")),
    )

    await email_service.send_order_confirmation(_order())

    assert logged == [("order_confirmation", "failed", "MM-20260804-014")]


@pytest.mark.asyncio
async def test_every_template_renders_for_the_status_that_uses_it(sent):
    """
    A smoke test across the whole matrix. Each of these is one production email
    nobody would see fail until it did not arrive.
    """
    cases = [
        (email_service.send_order_confirmation, OrderStatusEnum.CONFIRMED, {}),
        (
            email_service.send_order_packed,
            OrderStatusEnum.PACKED,
            {"stage": "ready", "method": DeliveryMethodEnum.PICKUP, "branch": BRANCH},
        ),
        (
            email_service.send_order_out_for_delivery,
            OrderStatusEnum.OUT_FOR_DELIVERY,
            {"stage": "on_the_way", "courier_managed": True, "picked_up_at": NOW},
        ),
        (
            email_service.send_order_delivered,
            OrderStatusEnum.DELIVERED,
            {"stage": "delivered", "precision": "exact", "delivered_at": NOW},
        ),
        (
            email_service.send_order_undelivered,
            OrderStatusEnum.OUT_FOR_DELIVERY,
            {"stage": "undelivered", "estimated_at": None, "precision": None},
        ),
        (
            email_service.send_order_cancelled,
            OrderStatusEnum.CANCELLED,
            {"stage": "settled", "estimated_at": None, "precision": None},
        ),
        (
            email_service.send_refund_notification,
            OrderStatusEnum.REFUNDED,
            {"stage": "settled", "estimated_at": None, "precision": None},
        ),
        (
            email_service.send_payment_failed,
            OrderStatusEnum.PAYMENT_FAILED,
            {"stage": "settled", "estimated_at": None, "precision": None},
        ),
        (email_service.send_owner_order_notification, OrderStatusEnum.CONFIRMED, {}),
    ]
    for send, status, extra in cases:
        extra.setdefault("estimated_at", NOW + timedelta(hours=2))
        await send(_order(status=status, **extra))

    # The owner notification goes to both owners, so one more than the calls.
    assert len(sent) == len(cases) + 1
    for message in sent:
        assert "<!DOCTYPE html>" in message["html"]
        assert "MELTING MOMENTS" in message["html"].upper()
        assert message["subject"].endswith("Melting Moments")


# ── counter sales ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        OrderStatusEnum.CONFIRMED,
        OrderStatusEnum.PACKED,
        OrderStatusEnum.OUT_FOR_DELIVERY,
        OrderStatusEnum.DELIVERED,
        OrderStatusEnum.CANCELLED,
        OrderStatusEnum.PAYMENT_FAILED,
        OrderStatusEnum.REFUNDED,
    ],
)
async def test_a_counter_sale_sends_nothing_whatever_its_status(status, sent):
    """
    The customer is at the counter holding the box and a printed receipt.
    "Your order is confirmed" tells them something they watched happen.
    """
    order = _order(status=status, source="cashier")
    assert await email_service.notify_status_change(order) is None
    assert sent == []


@pytest.mark.asyncio
async def test_a_counter_sale_is_turned_away_at_the_mailer_not_at_its_callers(sent):
    """
    Called directly, past `notify_status_change`, because `payment_service` does
    exactly that. The rule has to live where every caller passes.
    """
    counter = _order(source="cashier")
    await email_service.send_order_confirmation(counter)
    await email_service.send_order_packed(counter)
    await email_service.send_order_delivered(counter)
    await email_service.send_order_cancelled(counter)
    await email_service.send_payment_failed(counter)
    await email_service.send_refund_notification(counter)
    await email_service.send_partial_refund_notification(counter, amount=Decimal("5"))
    await email_service.send_owner_order_notification(counter)
    assert sent == []


@pytest.mark.asyncio
async def test_the_counter_does_not_need_telling_about_the_counter(sent):
    """The owner notification is for website orders, not for every till sale."""
    await email_service.send_owner_order_notification(_order(source="cashier"))
    assert sent == []

    await email_service.send_owner_order_notification(_order(source="online"))
    # One per owner.
    assert len(sent) == len(email_service.OWNER_ORDER_RECIPIENTS)


@pytest.mark.asyncio
async def test_the_owner_email_names_the_kitchen_for_a_delivery_order(
    sent, monkeypatch
):
    """The two owners are told which branch bakes a *delivery* order — the fact
    the customer-facing `fulfilment` block deliberately withholds (its `branch`
    is pickup-only). It is resolved from `branch_id` on email_service's own
    session, so patch that session to a branch and assert it reaches the copy."""

    class _FakeBranch:
        name = "Melting Moments · Barsha"
        city = "Dubai"

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, _model, _id, **_kw):
            return _FakeBranch()

    monkeypatch.setattr(email_service, "AsyncSessionFactory", lambda: _FakeSession())

    order = _order(method=DeliveryMethodEnum.DELIVERY, branch=None)
    order.branch_id = uuid.uuid4()
    await email_service.send_owner_order_notification(order)

    assert sent, "owner notification should send for an online delivery order"
    text = body(sent[0])
    assert "Melting Moments · Barsha" in text, "the fulfilling branch must be named"
    assert "Dubai" in text, "the branch city should follow the name"


@pytest.mark.asyncio
async def test_the_owner_email_gives_the_counter_the_pickup_customer_to_call(sent):
    """
    A store-pickup order has no address snapshot — its name and number live on
    the order itself (`customer_name`/`customer_phone`, from `pickup_contact`).
    The owners' "new order" email read only the snapshot, so every collection
    order reached the two people who run the shop as customer "—" with no
    number: the one email whose job is to say who to call, unable to.
    """
    order = _order(
        method=DeliveryMethodEnum.PICKUP,
        branch=BRANCH,
        shipping_address_snapshot=None,
        customer_name="Aisha Khan",
        customer_phone="+971509998877",
    )
    await email_service.send_owner_order_notification(order)

    assert sent, "owner notification should send for an online pickup order"
    text = body(sent[0])
    assert "Aisha Khan" in text, "the collector's name must reach the owners"
    assert "+971509998877" in text, "the number to call must reach the owners"


@pytest.mark.asyncio
async def test_a_collection_order_greets_the_customer_by_name(sent):
    """The greeting read the snapshot's first name, so a pickup customer — who
    has no snapshot — was greeted "Hi there". It now reads the order's own
    name."""
    order = _order(
        status=OrderStatusEnum.CONFIRMED,
        method=DeliveryMethodEnum.PICKUP,
        branch=BRANCH,
        shipping_address_snapshot=None,
        customer_name="Aisha Khan",
        customer_phone="+971509998877",
    )
    await email_service.send_order_confirmation(order)

    assert sent, "a confirmed collection order sends a confirmation"
    text = body(sent[0])
    assert "Aisha" in text and "Hi there" not in text


@pytest.mark.asyncio
async def test_the_owner_email_survives_a_branch_lookup_that_fails(sent, monkeypatch):
    """The branch lookup is a courtesy, not the point: a session failure must not
    stop the owner notification (email_service never raises). The email still
    goes, just without the branch row."""

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(email_service, "AsyncSessionFactory", _boom)

    order = _order(method=DeliveryMethodEnum.DELIVERY, branch=None)
    order.branch_id = uuid.uuid4()
    await email_service.send_owner_order_notification(order)

    assert len(sent) == len(email_service.OWNER_ORDER_RECIPIENTS)


def test_the_gate_reads_the_channel_and_not_whether_it_reached_a_register():
    """
    The regression this whole rule is one edit away from.

    `is_pos` is **true for a website order** — a storefront order is attached to
    a branch's register and is a POS order in every operational sense. Gating on
    it instead of on `source` would silence every customer email the shop sends,
    and nothing else in the suite would fail. `source` is the column that exists
    for this distinction, and the one the admin's channel tab already filters on.
    """
    assert email_service.is_counter_sale(_order(source="cashier")) is True
    assert email_service.is_counter_sale(_order(source="online")) is False
    # A response built by hand carries no channel. It fails open on purpose: a
    # stray email to a counter customer is a small cost, and silencing the
    # storefront is not.
    assert email_service.is_counter_sale(_order(source=None)) is False


# ── custom orders: courier news only ──────────────────────────────────────────


@pytest.mark.parametrize(
    "template",
    ["order_out_for_delivery.html", "order_delivered.html", "order_undelivered.html"],
)
def test_a_custom_order_hears_courier_news_while_a_booked_courier_has_it(template):
    order = _order(source="custom", courier_managed=True)
    assert email_service.customer_email_allowed(order, template) is True


@pytest.mark.parametrize(
    "template",
    [
        "order_confirmation.html",
        "order_packed.html",
        "order_cancelled.html",
        "payment_failed.html",
    ],
)
def test_a_custom_order_hears_nothing_before_the_courier(template):
    """The shop took the order itself; confirmation or packing is not news."""
    order = _order(source="custom", courier_managed=True)
    assert email_service.customer_email_allowed(order, template) is False


def test_a_custom_order_on_a_third_party_or_collected_is_silent():
    """No booked courier: a third-party driver or a collection earns no email,
    even for `delivered`."""
    order = _order(source="custom", courier_managed=False)
    assert email_service.customer_email_allowed(order, "order_delivered.html") is False


def test_the_storefront_and_the_counter_keep_their_rules():
    online = _order(source="online")
    counter = _order(source="cashier")
    for template in ("order_confirmation.html", "order_delivered.html"):
        assert email_service.customer_email_allowed(online, template) is True
        assert email_service.customer_email_allowed(counter, template) is False


@pytest.mark.asyncio
async def test_a_custom_order_confirmation_is_never_sent(sent):
    await email_service.send_order_confirmation(
        _order(source="custom", courier_managed=True)
    )
    assert sent == []


@pytest.mark.asyncio
async def test_a_custom_order_out_for_delivery_is_sent(sent):
    await email_service.notify_status_change(
        _order(
            source="custom",
            courier_managed=True,
            status=OrderStatusEnum.OUT_FOR_DELIVERY,
            stage="on_the_way",
        )
    )
    assert len(sent) == 1


# ── tracking that arrives somewhere else ──────────────────────────────────────


@pytest.mark.asyncio
async def test_a_courier_that_texts_the_link_says_so(sent):
    """
    noon Send message the customer their own tracking link once a rider has the
    box, and give us nothing to link to. Before this the email simply showed no
    live tracking and offered no explanation, which reads as something broken
    rather than something arriving by another route.
    """
    order = _order(
        status=OrderStatusEnum.OUT_FOR_DELIVERY,
        stage="on_the_way",
        courier_managed=True,
        tracking_by_sms=True,
    )
    assert await email_service.notify_status_change(order) == "out_for_delivery"
    assert "text you a live tracking link" in body(sent[0])
    assert "check your messages" in body(sent[0])


@pytest.mark.asyncio
async def test_a_courier_that_gives_us_a_map_does_not_send_them_to_their_texts(sent):
    """A live link and a "look at your phone" note would be two answers."""
    order = _order(
        status=OrderStatusEnum.OUT_FOR_DELIVERY,
        stage="on_the_way",
        courier_managed=True,
        tracking_url="https://track.example/abc",
        tracking_by_sms=True,
    )
    await email_service.notify_status_change(order)
    assert "Track live" in body(sent[0])
    assert "check your messages" not in body(sent[0])


@pytest.mark.asyncio
async def test_nothing_is_promised_when_no_message_is_coming(sent):
    order = _order(
        status=OrderStatusEnum.OUT_FOR_DELIVERY,
        stage="on_the_way",
        courier_managed=True,
    )
    await email_service.notify_status_change(order)
    assert "check your messages" not in body(sent[0])


@pytest.mark.asyncio
async def test_the_note_is_written_in_arabic_for_an_arabic_order(sent):
    order = _order(
        status=OrderStatusEnum.OUT_FOR_DELIVERY,
        stage="on_the_way",
        courier_managed=True,
        tracking_by_sms=True,
    )
    order.locale = "ar"
    await email_service.notify_status_change(order)
    assert "رابط تتبع مباشر" in body(sent[0])
    assert "text you a live tracking link" not in body(sent[0])


# ── the refund, inside the email that carries the bad news ────────────────────
#
# A cancellation has no separate "refund processed" email. These assert the three states
# the merged block has, because the difference between them is what a customer
# checks against a bank statement.


async def test_a_partial_refund_names_the_slice_and_what_was_paid(sent):
    """A figure to look for on the statement, and never the total as if it all
    came back."""
    order = _order(status=OrderStatusEnum.DELIVERED, refunded_amount=40.0)
    await email_service.send_partial_refund_notification(order, amount=Decimal("26.00"))
    html = body(sent[0])
    assert sent[0]["subject"].startswith("Partial refund processed")
    assert f"AED 26.00 of the AED {order.total:.2f} you paid" in html
    assert f"refunded AED {order.total:.2f}" not in html


async def test_a_full_refund_names_what_was_sent_not_the_order_total(sent):
    """An admin's full refund keeps the delivery fee, so the two can differ."""
    order = _order(status=OrderStatusEnum.CANCELLED, refunded_amount=199.0)
    assert order.total != 199.0
    await email_service.send_refund_notification(order)
    assert "refunded AED 199.00 for order" in body(sent[0])


async def test_a_cancelled_order_names_the_refund_it_actually_sent(sent):
    await email_service.notify_status_change(
        _order(status=OrderStatusEnum.CANCELLED, refunded_amount=225.0)
    )
    html = body(sent[0])
    assert "225" in html, "the figure has to be checkable against a statement"
    assert "delivery charge isn't included" in html, "why it is not the total"


async def test_an_undelivered_order_refunded_under_the_old_rule_still_says_so(sent):
    """
    A failed handover does not pay anybody back any more. But the orders written
    while it did really were refunded, automatically, and this email is the only
    place that tells that customer where their money went.
    """
    await email_service.notify_status_change(
        _order(status=OrderStatusEnum.UNDELIVERED, refunded_amount=225.0)
    )
    html = body(sent[0])
    assert "225" in html
    assert "delivery charge isn't included" in html


async def test_an_undelivered_order_never_promises_a_refund_nobody_will_send(sent):
    """
    The bug that removing the automatic refund would otherwise have introduced,
    pinned.

    The template used to fall through to "we're returning your payment" whenever
    a paid order carried no recorded refund — which, now that reaching
    `undelivered` refunds nothing, is *every* one of them. It would have printed
    that promise directly beneath the line saying somebody will ring to arrange
    another attempt: two sentences, in one email, contradicting each other, and
    only one of them true.
    """
    await email_service.notify_status_change(
        _order(status=OrderStatusEnum.UNDELIVERED, refunded_amount=0.0)
    )
    html = body(sent[0])
    assert "returning your payment" not in html
    assert "arrange another" in html, "what actually happens next"


async def test_a_paid_order_we_could_not_refund_promises_without_a_figure(sent):
    """
    The gateway would not take it. Saying "we've sent AED 0 back" would be
    worse than useless, and saying nothing leaves them wondering.
    """
    await email_service.notify_status_change(
        _order(status=OrderStatusEnum.CANCELLED, refunded_amount=0.0)
    )
    html = body(sent[0])
    assert "returning your payment" in html
    assert "delivery charge isn't included" not in html


async def test_an_unpaid_cancellation_promises_nothing_at_all(sent):
    """
    Cancelled out of `created` — no money was ever taken. Telling somebody a
    refund is coming generates a support email a week later.
    """
    await email_service.notify_status_change(
        _order(status=OrderStatusEnum.CANCELLED, payment_id=None, refunded_amount=0.0)
    )
    html = body(sent[0])
    assert "returning your payment" not in html
