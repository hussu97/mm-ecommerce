"""The order-ingest decisions, tested where they can be tested without a DB.

The create path itself writes rows and is exercised against a real Postgres in
development; what lives here is the logic that decides *what* to write and *when*
to call GrubOps — the status mapping, the positional line grouping, the
lifecycle ladder, the write-back gate, and the loop's change detector.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager, nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.grubops_order import DETAIL_UNAVAILABLE, GrubOpsOrderMap
from app.models.order import OrderStatusEnum
from app.services.grubops import grubops_orders as loop
from app.services.grubops import grubops_orders_service as g


@pytest.fixture(autouse=True)
def _default_entity():
    """Stub the (branch, channel) legal-entity resolver on the scripted mock
    session. Resolving for real would run a query the mock does not script; every
    branch is the registered entity (Fatema) today, which the stub represents.
    Its real resolution is covered in `test_tax_identity_service`."""
    default = SimpleNamespace(id=uuid.uuid4(), vat_registered=True)
    with patch.object(
        g.tax_identity_service, "resolve", AsyncMock(return_value=default)
    ):
        yield


def test_every_live_status_maps_to_a_lifecycle_state_except_on_hold():
    # The loop asks GrubOps for these; each must resolve to an MM status, or an
    # order sits in a state the ingest silently cannot represent. On-hold is the
    # one deliberate omission — a hold is not a move of ours.
    for status in loop.grubops_orders_service.LIVE_STATUSES:
        assert status in g._STATUS_TO_MM
    assert "OrderOnHold" not in g._STATUS_TO_MM


def test_a_completed_order_means_the_parcel_left_not_that_it_arrived():
    """GrubTech has no doorstep event. `OrderCompleted` is its terminal word for its
    OWN side of the job, and reading it as DELIVERED is how a Talabat order the
    marketplace later cancelled — no driver ever collected it — sat `delivered` in
    MM. The real delivered arrives with the channel's status through the ingest."""
    assert g._STATUS_TO_MM["OrderCompleted"] == OrderStatusEnum.OUT_FOR_DELIVERY
    assert g._STATUS_TO_MM["OrderRejected"] == OrderStatusEnum.CANCELLED
    assert OrderStatusEnum.DELIVERED not in g._STATUS_TO_MM.values()


def test_the_foodics_order_id_is_parsed_from_the_publish_history():
    # GrubOps has no Foodics-id field; it only records the publish in the history.
    # The write-back needs that uuid, so ingest parses it and caches it.
    info = {
        "orderHistories": [
            {"code": 1000, "status": "OrderCreated", "description": ""},
            {
                "code": 20000,
                "status": "PUBLISHING_ORDER_CREATED_TO_POS_SUCCEEDED",
                "description": (
                    "Order External Id - 4961 Foodics Order Id: "
                    "f172c019-ba85-46c4-88d7-cb85f728696f"
                ),
            },
        ]
    }
    assert g._foodics_order_id(info) == "f172c019-ba85-46c4-88d7-cb85f728696f"


def test_a_payload_without_the_publish_event_has_no_foodics_id():
    assert g._foodics_order_id({"orderHistories": []}) is None
    assert g._foodics_order_id({}) is None


@pytest.mark.asyncio
async def test_a_line_priced_only_on_a_modifier_gets_a_nonzero_total():
    # The Ferrero brownie whose whole price is the "3 Pieces" modifier: base 0,
    # and GrubOps sent no line `totalPrice`. The ingest used to fall back to
    # `base_price` and wrote 0.00, so the line read free on the order summary and
    # understated every report that sums the line totals. The line total is
    # (base + options) * quantity — the same figure the register and the website
    # write — so a modifier-only line is never zero, and quantity is not dropped.
    import uuid

    info = {
        "orderHeader": {"taxAmount": 0},
        "orderLines": [
            {
                "type": "ITEM",
                "name": "Ferrero Brownies",
                "recipeId": "R1",
                "unitPrice": 0,
                "quantity": 2,
            },
            {
                "type": "MODIFIER",
                "name": "3 Pieces",
                "modifierId": "M1",
                "unitPrice": 55,
                "quantity": 1,
            },
            {
                "type": "ITEM",
                "name": "Plain Box",
                "recipeId": "R2",
                "unitPrice": 100,
                "quantity": 1,
            },
        ],
    }
    order_map = SimpleNamespace(
        location_id="L1",
        grubops_order_id="G1",
        external_id="1445",
        source_channel="Talabat",
        last_push_error=None,
    )

    added: list = []
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)  # no branch object → skip attach/push
    db.add = added.append
    db.flush = AsyncMock()
    db.execute = AsyncMock()
    db.begin_nested = nullcontext
    # No promotion gap-fill to adopt — this is a fresh create.
    db.scalar = AsyncMock(return_value=None)

    with (
        patch.object(g, "_resolve_branch", AsyncMock(return_value=uuid.uuid4())),
        patch.object(
            g,
            "_reverse_maps",
            AsyncMock(
                return_value=(
                    {"R1": uuid.uuid4(), "R2": uuid.uuid4()},
                    {"M1": {"modifier_option_id": uuid.uuid4()}},
                )
            ),
        ),
        patch.object(g, "_generate_order_number", AsyncMock(return_value="AGG-X-1")),
        patch.object(g, "_decrement_stock", AsyncMock()),
        patch.object(g.order_fees, "stamp", AsyncMock()),
    ):
        await g._create_order(db, info, order_map)

    items = {i.product_name: i for i in added if isinstance(i, g.OrderItem)}
    ferrero = items["Ferrero Brownies"]
    assert ferrero.base_price == Decimal("0.00")
    assert ferrero.options_price == Decimal("55.00")
    assert ferrero.unit_price == Decimal("55.00")
    # base 0 + 55 in options, times two — not 0, and not 55.
    assert ferrero.total_price == Decimal("110.00")
    # A plainly-priced line is unaffected.
    assert items["Plain Box"].total_price == Decimal("100.00")


def test_a_line_whose_grubops_id_maps_to_nothing_resolves_by_its_external_id():
    # 2026-10-12: GrubTech began sending each modifier's menu-entry id in
    # `modifierId`, which no map row knows, so every box pick consumed no stock.
    # The line's `externalId` is still our own option uuid; it is the fallback,
    # and an approved map row still wins when both resolve.
    import uuid

    box, nutella, brookie, mapped = (uuid.uuid4() for _ in range(4))
    groups = g._group_lines(
        [
            {
                "type": "ITEM",
                "name": "Mix Cookies Box of 3",
                "recipeId": "R-new",
                "externalId": str(box),
                "unitPrice": 45,
                "quantity": 1,
            },
            {
                "type": "MODIFIER",
                "name": "Nutella Cookie",
                "modifierId": "MENU-1",
                "externalId": str(nutella),
                "unitPrice": 0,
                "quantity": 1,
            },
            {
                "type": "MODIFIER",
                "name": "Brookie",
                "modifierId": "M-old",
                "externalId": str(brookie),
                "unitPrice": 0,
                "quantity": 1,
            },
        ]
    )
    products = {str(box): box}
    options = {
        str(nutella): {"modifier_option_id": nutella},
        str(brookie): {"modifier_option_id": brookie},
        "M-old": {"modifier_option_id": mapped},
    }
    added: list = []
    db = SimpleNamespace(add=added.append)
    fields = g.money_fields_from_info({"orderHeader": {"totalPrice": 45}})

    unmapped = g._write_order_lines(
        db, SimpleNamespace(id=uuid.uuid4()), groups, products, options, fields
    )

    assert unmapped == 0
    (item,) = [a for a in added if isinstance(a, g.OrderItem)]
    assert item.product_id == box
    picks = {o["option_name"]: o["option_id"] for o in item.selected_options_snapshot}
    assert picks == {"Nutella Cookie": str(nutella), "Brookie": str(mapped)}


def test_money_fields_derive_vat_when_the_payload_omits_it():
    # GrubTech often sends no taxAmount. A UAE storefront price is VAT-inclusive
    # and standard-rated, so the shop owes 5% on the gross regardless — derive it
    # (40.00 → 38.10 + 1.90) rather than booking the sale VAT-free.
    fields = g.money_fields_from_info({"orderHeader": {"totalPrice": 40}})
    assert fields["total"] == Decimal("40.00")
    assert fields["total_excl_vat"] == Decimal("38.10")
    assert fields["vat_amount"] == Decimal("1.90")
    assert fields["vat_rate"] == Decimal("0.0500")


def test_money_fields_keep_the_payloads_own_tax_when_it_reports_one():
    # When GrubTech DID itemise the tax, its figure is kept verbatim.
    fields = g.money_fields_from_info(
        {"orderHeader": {"totalPrice": 42, "taxAmount": 2, "netPrice": 40}}
    )
    assert fields["total"] == Decimal("42.00")
    assert fields["vat_amount"] == Decimal("2.00")
    assert fields["total_excl_vat"] == Decimal("40.00")


def test_a_prepared_order_stops_at_the_shop_not_packed():
    # The shop, not the poll loop, owns `packed`: it is the Packed button that
    # fires the Foodics dispatch and calls the rider. So the prepared/dispatched
    # family maps to `arrived_at_pos` and waits there — mirroring it straight to
    # `packed` would jump past the shop and skip the Foodics dispatch we now owe.
    assert g._STATUS_TO_MM["OrderAccepted"] == OrderStatusEnum.ARRIVED_AT_POS
    assert g._STATUS_TO_MM["OrderPrepared"] == OrderStatusEnum.ARRIVED_AT_POS
    assert g._STATUS_TO_MM["OrderDispatched"] == OrderStatusEnum.ARRIVED_AT_POS


def test_modifiers_attach_to_the_item_above_them():
    lines = [
        {"type": "ITEM", "name": "Box A"},
        {"type": "MODIFIER", "name": "a1"},
        {"type": "MODIFIER", "name": "a2"},
        {"type": "ITEM", "name": "Box B"},
        {"type": "MODIFIER", "name": "b1"},
    ]
    groups = g._group_lines(lines)
    assert [gp["item"]["name"] for gp in groups] == ["Box A", "Box B"]
    assert [m["name"] for m in groups[0]["modifiers"]] == ["a1", "a2"]
    assert [m["name"] for m in groups[1]["modifiers"]] == ["b1"]


def test_a_leading_modifier_with_no_item_is_dropped_not_crashed():
    # A malformed payload must not take the whole order down.
    assert g._group_lines([{"type": "MODIFIER", "name": "orphan"}]) == []


def test_a_null_subtotal_is_read_as_zero_not_a_crash():
    # Cash and some prepaid orders send `subtotal: null`; the ingest leans on
    # unitPrice instead, and `_num` must never raise on the null.
    assert g._num(None) == Decimal("0")
    assert g._num("40.0") == Decimal("40.0")
    assert g._num("not a number") == Decimal("0")


@pytest.mark.asyncio
async def test_the_ladder_climbs_created_to_delivered_one_rung_at_a_time():
    order = SimpleNamespace(
        status=OrderStatusEnum.CREATED, pos_status="pending", closed_at=None
    )
    moved: list[OrderStatusEnum] = []

    async def fake_transition(db, o, new_status, *, extra_from=(), on_invalid="raise"):
        moved.append(new_status)
        o.status = new_status
        return True

    # A first-seen already-completed order still backfills honestly, one rung at
    # a time, through `arrived_at_pos`, `packed` and now `out_for_delivery` — the
    # rung the ladder was missing, which is why it used to jump straight from a
    # packed box to a delivered one.
    with patch.object(g.order_lifecycle, "transition", new=fake_transition):
        await g._apply_status(None, order, OrderStatusEnum.DELIVERED, [])

    assert moved == [
        OrderStatusEnum.CONFIRMED,
        OrderStatusEnum.ARRIVED_AT_POS,
        OrderStatusEnum.PACKED,
        OrderStatusEnum.OUT_FOR_DELIVERY,
        OrderStatusEnum.DELIVERED,
    ]
    # Delivered closes the check on the board.
    assert order.pos_status == g.PosOrderStatusEnum.CLOSED.value
    # ...and stamps when it closed, because no cashier is here to. A closed
    # check with a null closed_at is what left the reports blank and is what the
    # constraint added alongside this now forbids.
    assert order.closed_at is not None


@pytest.mark.asyncio
async def test_a_live_order_climbs_only_to_the_shop_and_waits():
    # The ordinary live case: GrubOps reports the order prepared, which now
    # targets `arrived_at_pos`. The ladder stops there — it must not walk on to
    # `packed`, which is the shop's to press.
    order = SimpleNamespace(status=OrderStatusEnum.CREATED, pos_status="pending")
    moved: list[OrderStatusEnum] = []

    async def fake_transition(db, o, new_status, *, extra_from=(), on_invalid="raise"):
        moved.append(new_status)
        o.status = new_status
        return True

    with patch.object(g.order_lifecycle, "transition", new=fake_transition):
        await g._apply_status(None, order, OrderStatusEnum.ARRIVED_AT_POS, [])

    assert moved == [OrderStatusEnum.CONFIRMED, OrderStatusEnum.ARRIVED_AT_POS]
    assert OrderStatusEnum.PACKED not in moved


@pytest.mark.asyncio
async def test_a_cancel_is_attempted_directly_rather_than_climbed():
    order = SimpleNamespace(
        status=OrderStatusEnum.CONFIRMED, pos_status="active", closed_at=None
    )
    seen: list[OrderStatusEnum] = []

    async def fake_transition(db, o, new_status, *, extra_from=(), on_invalid="raise"):
        seen.append(new_status)
        o.status = new_status
        return True

    with patch.object(g.order_lifecycle, "transition", new=fake_transition):
        await g._apply_status(None, order, OrderStatusEnum.CANCELLED, [])

    assert seen == [OrderStatusEnum.CANCELLED]
    assert order.pos_status == g.PosOrderStatusEnum.VOID.value


def test_a_known_order_at_the_same_status_needs_no_ingest():
    # The change detector runs before any savepoint, commit or getOrderInfo call
    # on the busy-board common case.
    existing = SimpleNamespace(mm_order_id="mm1", last_grubops_status="OrderStarted")
    summary = {
        "orderId": "123",
        "status": "OrderStarted",
        "source": {"channel": "Talabat"},
        "externalId": "e1",
        "locationId": "L",
    }
    assert loop._summary_needs_ingest(existing, summary) is False

    existing.last_grubops_status = "OrderAccepted"
    assert loop._summary_needs_ingest(existing, summary) is True


# ── a minimal fake async session ────────────────────────────────────────────


def _fake_db(scalar_one_or_none=None, execute_result=None):
    class _Result:
        def scalar_one_or_none(self):
            return scalar_one_or_none

        def scalar_one(self):
            return execute_result

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Result())
    db.flush = AsyncMock()
    return db


#: Where `order_lifecycle` now mirrors an aggregator move out to — the Foodics
#: write-back, not GrubOps' removed force-* one.
_PUSH = "app.services.foodics.foodics_orders_service.push_status_out_in_background"
_ENABLED = "app.services.foodics.foodics_orders_service.is_enabled"


@pytest.mark.asyncio
async def test_the_ingest_loops_own_cancel_is_not_mirrored_back_out():
    # The order_lifecycle write-back trigger must tell its own mirroring apart
    # from a person's. A move attributed `aggregator` (the ingest) is GrubOps's
    # own state coming in — echoing it straight back would be a feedback loop.
    from app.models.order_status_event import StatusSourceEnum, acting_as
    from app.services.orders import order_lifecycle

    order = _aggregator_order()
    with patch(_PUSH) as push:
        db = _stock_db()
        with acting_as(StatusSourceEnum.AGGREGATOR):
            await order_lifecycle.transition(
                db, order, OrderStatusEnum.CANCELLED, on_invalid="skip"
            )
    push.assert_not_called()


@pytest.mark.asyncio
async def test_an_admin_cancel_of_an_aggregator_order_is_mirrored_out():
    from app.models.order_status_event import StatusSourceEnum, acting_as
    from app.services.orders import order_lifecycle

    order = _aggregator_order()
    with patch(_PUSH) as push, patch(_ENABLED, return_value=True):
        db = _stock_db()
        with acting_as(StatusSourceEnum.ADMIN):
            await order_lifecycle.transition(
                db, order, OrderStatusEnum.CANCELLED, on_invalid="skip"
            )
    push.assert_called_once()
    assert push.call_args.kwargs["new_status"] == OrderStatusEnum.CANCELLED


@pytest.mark.asyncio
async def test_the_shop_marking_an_aggregator_order_packed_dispatches_it():
    # The shop's Packed press (source `pos`) is what mirrors out to the Foodics
    # dispatch — the ready-to-deliver that calls the rider.
    from app.models.order_status_event import StatusSourceEnum, acting_as
    from app.services.orders import order_lifecycle

    order = _aggregator_order()  # confirmed
    with patch(_PUSH) as push, patch(_ENABLED, return_value=True):
        db = _stock_db()
        with acting_as(StatusSourceEnum.POS):
            await order_lifecycle.transition(
                db, order, OrderStatusEnum.PACKED, on_invalid="skip"
            )
    push.assert_called_once()
    assert push.call_args.kwargs["new_status"] == OrderStatusEnum.PACKED


@pytest.mark.asyncio
async def test_the_five_minute_auto_close_finalises_on_foodics():
    # `packed → delivered` from the auto-close is source `system`, not aggregator,
    # so it clears the actor gate — and delivered now *is* a mirrored status: it
    # finalises the Foodics order (delivery_status=5). This is the "close after 5
    # min" step. (Under the old GrubOps write-back this pushed nothing.)
    from app.models.order_status_event import StatusSourceEnum, acting_as
    from app.services.orders import order_lifecycle

    order = _aggregator_order()
    order.status = OrderStatusEnum.PACKED
    with patch(_PUSH) as push, patch(_ENABLED, return_value=True):
        db = _stock_db()
        with acting_as(StatusSourceEnum.SYSTEM):
            await order_lifecycle.transition(
                db, order, OrderStatusEnum.DELIVERED, on_invalid="skip"
            )
    push.assert_called_once()
    assert push.call_args.kwargs["new_status"] == OrderStatusEnum.DELIVERED


def _aggregator_order():
    import uuid

    from app.models.pos_order import OrderSourceEnum

    return SimpleNamespace(
        id=uuid.uuid4(),
        status=OrderStatusEnum.CONFIRMED,
        source=OrderSourceEnum.AGGREGATOR.value,
        pos_status="active",
        items=[],
        refunded_amount=0,
        order_number="AGG-1",
        # This order drew its stock at ingest, so a cancellation's `_move_stock(+1)`
        # is allowed to return it (gated on `stock_drawn` since F-AGG-4).
        stock_drawn=True,
    )


def _stock_db():
    db = AsyncMock()
    db.execute = AsyncMock()
    db.flush = AsyncMock()
    return db


# ── the driver-facing pickup code (audit: store both ids, print the short one) ──


def test_talabat_short_code_is_pulled_from_the_instructions():
    header = {"instructions": "No cutlery.  | Talabat-short code: 1445"}
    assert g._driver_code(header, "3841201369", {}) == "1445"


def test_a_short_numeric_external_id_is_the_code_itself():
    # Noon and Deliveroo: the "external id" already is the four-digit number the
    # customer and rider see.
    assert g._driver_code({}, "5717", {}) == "5717"
    assert g._driver_code({}, "0037", {}) == "0037"


def test_a_long_external_id_falls_back_to_the_grubops_sequence():
    # Keeta/Careem carry a long machine id and no short code; the GrubOps
    # sequence is what the console shows the counter.
    info = {"orderSequenceNumber": {"createdSequence": "15020"}}
    assert g._driver_code({}, "4997841098410262", info) == "15020"


def test_talabat_without_a_short_code_prints_the_last_four_not_the_sequence():
    # 2026-10-12: GrubTech stopped passing Talabat's short code. The rider app
    # shows the order id's last four ("6020"); the GrubOps sequence ("18820")
    # appears nowhere the rider can see, so it must never print for Talabat,
    # however soon after the order GrubTech assigns it.
    info = {"orderSequenceNumber": {"createdSequence": "18820"}}
    assert g._driver_code({}, "3953416020", info, channel="Talabat") == "6020"
    assert g._driver_code({}, "3953416020", {}, channel="Talabat") == "6020"


def test_the_driver_code_is_never_the_long_id_when_a_short_one_exists():
    # The whole point of the audit: the long external id is stored on
    # external_reference, but the *printed* code is short.
    header = {"instructions": "x | short code: 1477"}
    assert g._driver_code(header, "3843227968", {}) == "1477"


# ── the courier badge (audit: aggregators are couriers, with logos) ────────────


def test_channel_names_normalise_to_courier_codes():
    from app.services.couriers import courier_catalog as cc

    assert cc.code_for_channel("Talabat") == "talabat"
    assert cc.code_for_channel("Keeta 2.0") == "keeta"
    assert cc.code_for_channel("Noon") == "noon_food"
    assert cc.code_for_channel("Deliveroo") == "deliveroo"
    assert cc.code_for_channel("Careem") == "careem"
    assert cc.code_for_channel("Something else") is None


def test_noon_food_and_noon_send_are_different_badges():
    # The marketplace and the courier are two different "noon" businesses and
    # must never share a logo.
    from app.services.couriers import courier_catalog as cc

    food = cc.badge_for_order(source="aggregator", aggregator_channel="Noon")
    send = cc.badge_for_order(source="online", delivery_provider="noon_send")
    assert food["code"] == "noon_food"
    assert send["code"] == "noon_send"
    assert food["logo_url"] != send["logo_url"]
    assert food["is_aggregator"] is True
    assert send["is_aggregator"] is False


def test_a_counter_sale_has_no_courier_badge():
    from app.services.couriers import courier_catalog as cc

    assert cc.badge_for_order(source="cashier") is None
    assert cc.badge_for_order(source="online", delivery_provider=None) is None


# ── what the customer actually asked for ──────────────────────────────────────


def test_the_note_loses_the_short_code_the_box_already_carries():
    """
    `instructions` is two things joined by a pipe, and only one of them is a note.

    The docket used to read `No cutlery.  | Talabat-short code: 1452` — with
    1452 already printed in the box at the top of the same ticket, four times
    the size. A note is the one line on a docket somebody has to act on, and
    padding it with a duplicate of the largest number on the page is how it
    stops being read.
    """
    from app.services.grubops.grubops_orders_service import _customer_note

    assert (
        _customer_note({"instructions": "No cutlery.  | Talabat-short code: 1452"})
        == "No cutlery."
    )
    assert _customer_note({"instructions": "x | short code: 1477"}) == "x"


def test_an_order_whose_note_was_only_metadata_has_no_note():
    """
    None, not an empty string.

    An empty note still prints a rule and a heading on the docket — a labelled
    blank, which reads as "something was said and we lost it".
    """
    from app.services.grubops.grubops_orders_service import _customer_note

    assert _customer_note({"instructions": "Talabat-short code: 1452"}) is None
    assert _customer_note({"instructions": ""}) is None
    assert _customer_note({}) is None


def test_a_real_note_survives_untouched():
    from app.services.grubops.grubops_orders_service import _customer_note

    assert (
        _customer_note({"instructions": "Please add candles"}) == "Please add candles"
    )


def test_the_short_code_is_still_read_from_the_raw_instructions():
    """
    Cleaning the note must not cost us the code.

    `_driver_code` reads the *raw* header, so the number still reaches the box
    where it is useful — the two functions read the same field for different
    purposes and neither may break the other.
    """
    from app.services.grubops.grubops_orders_service import _driver_code

    header = {"instructions": "No cutlery.  | Talabat-short code: 1452"}
    assert _driver_code(header, None, {}) == "1452"


# ── the aggregator rider (name / phone / status, off orderDelivery) ──────────


def test_driver_info_is_read_from_order_delivery():
    order = SimpleNamespace(
        aggregator_driver_name=None,
        aggregator_driver_phone=None,
        aggregator_driver_status=None,
    )
    info = {
        "orderDelivery": {
            "deliveryOrderDriverName": "Mohamed Sayed",
            "deliveryOrderDriverMobile": "971566189038",
            "deliveryOrderStatus": "DRIVER_ASSIGNED",
        }
    }
    g._apply_driver_info(order, info)
    assert order.aggregator_driver_name == "Mohamed Sayed"
    assert order.aggregator_driver_phone == "971566189038"
    assert order.aggregator_driver_status == "DRIVER_ASSIGNED"


def test_driver_placeholders_are_dropped_and_a_real_value_is_not_wiped():
    # GrubOps fills the fields with "UNKNOWN"/"0"/"" before a rider is assigned.
    # Those are dropped, and a real value already held is never nulled by a later
    # tick that happens to carry a placeholder.
    order = SimpleNamespace(
        aggregator_driver_name="Ali",
        aggregator_driver_phone=None,
        aggregator_driver_status=None,
    )
    info = {
        "orderDelivery": {
            "deliveryOrderDriverName": "UNKNOWN",
            "deliveryOrderDriverMobile": "0",
        }
    }
    g._apply_driver_info(order, info)
    assert order.aggregator_driver_name == "Ali"
    assert order.aggregator_driver_phone is None


# ── the customer: name / phone (+access code) / email, untangled per channel ──


def test_a_deliveroo_relay_email_is_not_shown_as_a_name():
    # Deliveroo sends the Apple private-relay address as customerName with a null
    # customerEmail. It is filed as the email and the name left blank — the row
    # must not read "5sg2…@privaterelay.appleid.com" as a name.
    name, phone, country, ptype, code, email = g._customer_fields(
        {
            "customerName": "5sg2vwy4jb@privaterelay.appleid.com",
            "customerEmail": None,
            "customerMobile": "+9718000320499",
            "customerPhoneCode": "630118286",
        }
    )
    assert name is None
    assert email == "5sg2vwy4jb@privaterelay.appleid.com"
    # The number is normalised and its access code kept apart — not joined onto it.
    assert phone == "+9718000320499"
    assert code == "630118286"
    assert (country, ptype) == ("AE", "toll_free")


def test_a_real_name_and_plain_number_pass_through():
    name, phone, country, ptype, code, email = g._customer_fields(
        {
            "customerName": "Heba Zaky",
            "customerEmail": "",
            "customerMobile": "+97144451555",
            "customerPhoneCode": None,
        }
    )
    assert name == "Heba Zaky"
    assert phone == "+97144451555"  # Talabat's masked landline, normalised
    assert (country, ptype, code, email) == ("AE", "landline", None, None)


def test_customer_placeholders_all_become_null():
    fields = g._customer_fields(
        {
            "customerName": "UNKNOWN",
            "customerEmail": None,
            "customerMobile": "UNKNOWN",
            "customerId": "UNKNOWN",
            "customerPhoneCode": None,
        }
    )
    assert fields == (None, None, None, None, None, None)


def test_customer_id_is_the_phone_fallback():
    # Some channels leave customerMobile null and carry the number on customerId.
    name, phone, country, ptype, _code, _email = g._customer_fields(
        {"customerName": "Farhat Sultana", "customerId": "+971566369787"}
    )
    assert name == "Farhat Sultana"
    assert phone == "+971566369787"
    assert (country, ptype) == ("AE", "mobile")


# ── GrubOps-side cancellation: reason capture and aged-out re-poll ─────────────


def test_cancel_reason_prefers_the_header_code_then_the_history():
    # The clean machine code on the header wins.
    info = {
        "orderHeader": {"cancelReason": "TOO_BUSY"},
        "orderHistories": [{"status": "OrderCanceled", "description": "TOOBusy"}],
    }
    assert g._cancel_reason(info) == "TOO_BUSY"

    # With no header reason, the cancel event's own description is the fallback.
    info = {
        "orderHeader": {"cancelReason": None},
        "orderHistories": [
            {"status": "OrderCreated", "description": "made"},
            {"status": "OrderRejected", "description": "Store closed"},
        ],
    }
    assert g._cancel_reason(info) == "Store closed"

    # Nothing to say → None, not an empty string.
    assert g._cancel_reason({"orderHeader": {}, "orderHistories": []}) is None


@pytest.mark.asyncio
async def test_a_cancel_records_its_reason_on_the_order_and_the_event():
    # The reason is stamped on the order for display *and* threaded through
    # `acting_as`, so the status-event row records why as well as when.
    from app.models.order_status_event import current_actor

    order = SimpleNamespace(
        status=OrderStatusEnum.ARRIVED_AT_POS,
        pos_status="active",
        closed_at=None,
        aggregator_cancel_reason=None,
    )
    notes: list[str | None] = []

    async def fake_transition(db, o, new_status, *, extra_from=(), on_invalid="raise"):
        notes.append(current_actor().note)
        o.status = new_status
        return True

    with patch.object(g.order_lifecycle, "transition", new=fake_transition):
        await g._apply_status(
            None, order, OrderStatusEnum.CANCELLED, [], reason="TOO_BUSY"
        )

    assert order.aggregator_cancel_reason == "TOO_BUSY"
    assert notes == ["TOO_BUSY"]


class _ScalarsResult:
    """A minimal stand-in for `db.execute(...).scalars().all()`."""

    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


@pytest.mark.asyncio
async def test_sweep_open_orders_repolls_an_aged_out_order_and_reconciles_it():
    # An order that left the summary window and was cancelled aggregator-side: the
    # sweep fetches it, sees the status moved, and reconciles through `ingest`.
    order_map = SimpleNamespace(
        grubops_order_id="agg-1", last_grubops_status="OrderStarted"
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarsResult([order_map]))
    db.flush = AsyncMock()

    info = {"orderHeader": {"orderStatus": "OrderCanceled"}}
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=info))
    ingested: list = []

    async def fake_ingest(db_, info_, om_):
        ingested.append((info_, om_))

    with (
        patch.object(g, "provider", fake_provider),
        patch.object(g, "ingest", new=fake_ingest),
    ):
        touched = await g.sweep_open_orders(db, seen_ids=set())

    assert touched == 1
    fake_provider.get_order.assert_awaited_once_with("agg-1")
    assert ingested and ingested[0][1] is order_map


@pytest.mark.asyncio
async def test_sweep_open_orders_skips_an_order_already_seen_this_tick():
    # An order the summary already returned this tick is refreshed by the loop;
    # the sweep must not spend a second getOrderInfo on it.
    order_map = SimpleNamespace(
        grubops_order_id="agg-1", last_grubops_status="OrderStarted"
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarsResult([order_map]))
    db.flush = AsyncMock()
    fake_provider = SimpleNamespace(get_order=AsyncMock())

    with patch.object(g, "provider", fake_provider):
        touched = await g.sweep_open_orders(db, seen_ids={"agg-1"})

    assert touched == 0
    fake_provider.get_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_sweep_open_orders_ignores_an_order_that_has_not_moved():
    # Fetched, but GrubOps still reports the same status we last recorded — no
    # reconcile, no wasted lifecycle work.
    order_map = SimpleNamespace(
        grubops_order_id="agg-1", last_grubops_status="OrderStarted"
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarsResult([order_map]))
    db.flush = AsyncMock()

    info = {"orderHeader": {"orderStatus": "OrderStarted"}}
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=info))
    ingested: list = []

    async def fake_ingest(db_, info_, om_):
        ingested.append(om_)

    with (
        patch.object(g, "provider", fake_provider),
        patch.object(g, "ingest", new=fake_ingest),
    ):
        touched = await g.sweep_open_orders(db, seen_ids=set())

    assert touched == 0
    assert ingested == []


# ── no invented doorstep: the 2026-09-06 status audit ─────────────────────────


def test_the_ladder_has_the_rung_between_a_packed_box_and_a_doorstep():
    """`out_for_delivery` existed in the enum ("the parcel has left the kitchen")
    and was missing from this ladder, so every aggregator order jumped it."""
    i = g._LADDER.index
    assert i(OrderStatusEnum.PACKED) < i(OrderStatusEnum.OUT_FOR_DELIVERY)
    assert i(OrderStatusEnum.OUT_FOR_DELIVERY) < i(OrderStatusEnum.DELIVERED)


def test_the_board_still_clears_when_the_parcel_leaves():
    """The check closing is a fact about our counter; `delivered` is a fact about a
    doorstep. Dropping the second must not stop the first — otherwise every
    aggregator check stays open on the register."""
    assert g._POS_STATUS[OrderStatusEnum.OUT_FOR_DELIVERY] == "closed"
    assert g._POS_STATUS[OrderStatusEnum.CANCELLED] == "void"


def test_no_grubtech_event_is_read_as_a_doorstep():
    """`_history_at` stamps a rung from GrubTech's own event. There is no doorstep
    event, so DELIVERED must have nothing to stamp from here."""
    at = g._history_at(
        [{"status": "OrderCompleted", "timeStamp": "2026-09-05T19:10:58Z"}],
        OrderStatusEnum.OUT_FOR_DELIVERY,
    )
    assert at is not None
    assert (
        g._history_at(
            [{"status": "OrderCompleted", "timeStamp": "2026-09-05T19:10:58Z"}],
            OrderStatusEnum.DELIVERED,
        )
        is None
    )


@pytest.mark.asyncio
async def test_a_marketplace_cancel_lands_on_a_packed_or_dispatched_order():
    """The map refuses `packed → cancelled` because OUR rider failing does not
    cancel a paid, boxed order. A marketplace cancelling is the opposite case — it
    owns the customer and has already refunded them — so it is named in
    `extra_from`. Talabat 3872488968 was lost for want of this."""
    seen: list[tuple] = []

    async def fake_transition(db, o, new_status, *, extra_from=(), on_invalid="raise"):
        seen.append((new_status, tuple(extra_from)))
        o.status = new_status
        return True

    for start in (OrderStatusEnum.PACKED, OrderStatusEnum.OUT_FOR_DELIVERY):
        seen.clear()
        order = SimpleNamespace(
            status=start,
            pos_status="active",
            closed_at=None,
            aggregator_cancel_reason=None,
        )
        with patch.object(g.order_lifecycle, "transition", new=fake_transition):
            await g._apply_status(None, order, OrderStatusEnum.CANCELLED, [])
        assert seen[0][0] == OrderStatusEnum.CANCELLED
        assert start in seen[0][1]


def test_delivered_is_never_widened_into_a_cancellation():
    """Once we have real evidence the customer received it, a later cancellation is
    a refund or dispute question — not a status to quietly rewind."""
    assert OrderStatusEnum.DELIVERED not in g._CANCEL_EXTRA_FROM


@pytest.mark.asyncio
async def test_adopting_a_promotion_gapfill_applies_the_push_money():
    """A Barsha/Sharjah order that promotion gap-filled from the low Careem scrape
    (total 40 for a real 70 sale), or a Noon order missing its loyalty discount,
    must take the GrubTech push money the moment GrubOps adopts it — the adopt used
    to keep the scrape figures and the sale read low forever."""
    import uuid

    adopted = SimpleNamespace(
        id=uuid.uuid4(),
        order_number="AGG-1",
        total=Decimal("40.00"),
        subtotal=Decimal("40.00"),
        discount_amount=Decimal("0.00"),
        total_excl_vat=Decimal("40.00"),
        vat_amount=Decimal("0.00"),
        vat_rate=Decimal("0.00"),
        delivery_fee=Decimal("0.00"),
        aggregator_delivery_fee=Decimal("0.00"),
        low_order_fee=Decimal("0.00"),
        items=[],
    )
    info = {
        "orderHeader": {"totalPrice": 70, "discountAmount": 20, "externalId": "15815"},
        "orderLines": [],
        "customer": {},
    }
    order_map = SimpleNamespace(
        location_id="L1",
        external_id="15815",
        grubops_order_id="G1",
        source_channel="Careem",
        last_push_error=None,
    )
    db = AsyncMock()
    db.add = MagicMock()  # add() is synchronous on a session — not a coroutine
    db.scalar = AsyncMock(return_value=adopted)  # the adopt lookup finds the gap-fill

    with (
        patch.object(g, "_resolve_branch", AsyncMock(return_value=uuid.uuid4())),
        patch.object(g, "_reverse_maps", AsyncMock(return_value=({}, {}))),
    ):
        result = await g._create_order(db, info, order_map)

    assert result is adopted
    # The POS push total wins over the scrape's low 40, and the loyalty discount the
    # scrape dropped is restored, so gross (subtotal) − discount = net (total).
    assert adopted.total == Decimal("70.00")
    assert adopted.discount_amount == Decimal("20.00")
    assert adopted.subtotal == Decimal("90.00")


@pytest.mark.asyncio
async def test_adopting_a_promotion_gapfill_rebuilds_the_lines_from_the_push():
    """F-AGG-19: the adopt must REBUILD the order's lines from the authoritative
    GrubTech push. The gap-fill's lines are the marketplace scrape's — for Talabat
    that means no per-line price and a box split into mangled fragments — so a stale
    line is deleted and the push's real named/priced line replaces it."""
    import uuid

    from app.models.order import OrderItem
    from app.models.pos_order import OrderTax

    stale_line = SimpleNamespace(id=uuid.uuid4(), product_name="…Box of 3 [Tiramisu")
    adopted = SimpleNamespace(
        id=uuid.uuid4(),
        order_number="AGG-2",
        total=Decimal("40.00"),
        subtotal=Decimal("40.00"),
        discount_amount=Decimal("0.00"),
        total_excl_vat=Decimal("40.00"),
        vat_amount=Decimal("0.00"),
        vat_rate=Decimal("0.00"),
        delivery_fee=Decimal("0.00"),
        aggregator_delivery_fee=Decimal("0.00"),
        low_order_fee=Decimal("0.00"),
        items=[stale_line],
    )
    info = {
        "orderHeader": {"totalPrice": 70, "externalId": "15816"},
        "orderLines": [
            {
                "type": "ITEM",
                "name": "Box of 3 Brookies",
                "recipeId": "R1",
                "unitPrice": 70,
                "quantity": 1,
            }
        ],
        "customer": {},
    }
    order_map = SimpleNamespace(
        location_id="L1",
        external_id="15816",
        grubops_order_id="G2",
        source_channel="Talabat",
        last_push_error=None,
    )
    db = AsyncMock()
    db.add = MagicMock()  # _write_order_lines adds synchronously
    db.delete = AsyncMock()
    db.scalar = AsyncMock(return_value=adopted)

    with (
        patch.object(g, "_resolve_branch", AsyncMock(return_value=uuid.uuid4())),
        patch.object(g, "_reverse_maps", AsyncMock(return_value=({}, {}))),
    ):
        result = await g._create_order(db, info, order_map)

    assert result is adopted
    # The stale scrape line was deleted…
    db.delete.assert_awaited_once_with(stale_line)
    # …and the push's authoritative line was written in its place.
    added_items = [
        c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], OrderItem)
    ]
    assert [it.product_name for it in added_items] == ["Box of 3 Brookies"]
    # The VAT row is rebuilt too (derived from the 70 inclusive push total).
    added_taxes = [
        c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], OrderTax)
    ]
    assert len(added_taxes) == 1


# ── sweep_once: a savepoint + commit per order, per-sweep durability (F-AGG-18) ─


class _RecordingSession:
    """A stand-in for the lock's session that records the transaction calls the
    sweep makes, and gives `begin_nested()` a real savepoint context that does
    NOT swallow the exception it wraps."""

    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.savepoints = 0

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    def begin_nested(self):
        outer = self

        class _Savepoint:
            async def __aenter__(self_inner):
                outer.savepoints += 1
                return self_inner

            async def __aexit__(self_inner, *_exc):
                return False  # never suppress — a bad order must reach the try

        return _Savepoint()


def _wire_sweep(monkeypatch, db, *, summaries, ingest, order_maps=None):
    @asynccontextmanager
    async def fake_held(*_a, **_k):
        yield db

    monkeypatch.setattr(loop.grubops_orders_service, "is_enabled", lambda: True)
    monkeypatch.setattr(loop.advisory_lock, "held_session", fake_held)
    monkeypatch.setattr(loop.provider, "list_orders", AsyncMock(return_value=summaries))
    if order_maps is None:
        order_maps = {
            str(summary.get("orderId")): SimpleNamespace(
                grubops_order_id=str(summary.get("orderId")),
                mm_order_id=uuid.uuid4(),
                last_grubops_status="previous-status",
            )
            for summary in summaries
        }
    monkeypatch.setattr(loop, "_load_order_maps", AsyncMock(return_value=order_maps))
    monkeypatch.setattr(loop, "_ingest_one", ingest)
    # Housekeeping sweeps are covered on their own; here they are quiet no-ops.
    monkeypatch.setattr(
        loop.grubops_orders_service, "sweep_open_orders", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        loop.foodics_orders_service, "sweep_pending_pushouts", AsyncMock(return_value=0)
    )
    monkeypatch.setattr(
        loop.grubops_orders_service, "sweep_auto_close", AsyncMock(return_value=0)
    )


@pytest.mark.asyncio
async def test_sweep_commits_each_order_in_its_own_savepoint(monkeypatch):
    db = _RecordingSession()
    summaries = [{"orderId": "o1"}, {"orderId": "o2"}, {"orderId": "o3"}]
    _wire_sweep(
        monkeypatch, db, summaries=summaries, ingest=AsyncMock(return_value=True)
    )

    touched = await loop.sweep_once()

    assert touched == 3
    assert db.savepoints == 3, "one savepoint per order"
    assert db.commits == 3 + 3, "a commit per order plus one per housekeeping sweep"
    assert db.rollbacks == 0


@pytest.mark.asyncio
async def test_sweep_isolates_a_poison_order_and_finishes_the_rest(monkeypatch):
    db = _RecordingSession()
    summaries = [{"orderId": "o1"}, {"orderId": "o2"}, {"orderId": "o3"}]

    async def ingest(_db, summary, _order_map):
        if summary["orderId"] == "o2":
            raise RuntimeError("aborted the transaction")
        return True

    _wire_sweep(monkeypatch, db, summaries=summaries, ingest=ingest)

    touched = await loop.sweep_once()

    # o1 and o3 still ingested and committed; o2 rolled back to its savepoint and
    # did not poison them, and never counted.
    assert touched == 2
    assert db.savepoints == 3
    assert db.commits == 2 + 3, (
        "o1 and o3 committed, plus the three housekeeping sweeps"
    )
    assert db.rollbacks == 1, "only the poison order rolled back"


@pytest.mark.asyncio
async def test_sweep_skips_transactions_for_unchanged_summaries(monkeypatch):
    db = _RecordingSession()
    summaries = [
        {"orderId": "o1", "status": "ACCEPTED"},
        {"orderId": "o2", "status": "ACCEPTED"},
    ]
    order_maps = {
        order_id: SimpleNamespace(
            grubops_order_id=order_id,
            mm_order_id=uuid.uuid4(),
            last_grubops_status="ACCEPTED",
        )
        for order_id in ("o1", "o2")
    }
    ingest = AsyncMock(return_value=True)
    _wire_sweep(
        monkeypatch,
        db,
        summaries=summaries,
        ingest=ingest,
        order_maps=order_maps,
    )

    touched = await loop.sweep_once()

    assert touched == 0
    assert db.savepoints == 0
    assert db.commits == 3, "only the three housekeeping sweeps commit"
    ingest.assert_not_awaited()


# ── a listed order whose detail GrubOps has not served yet ────────────────────


_SUMMARY = {
    "orderId": "1423998966577422336",
    "externalId": "3935163482",
    "source": {"channel": "Talabat"},
    "createdAt": "2026-10-04T11:43:30Z",
}


@pytest.mark.asyncio
async def test_a_missing_detail_is_not_counted_handled_and_is_flagged_once(caplog):
    """AGG-20261004-027: `getOrderInfo` 404'd for 11 minutes and every tick was
    logged as a handled order. It is now a not-handled tick, flagged on the
    ledger row and warned about once rather than every 30 seconds."""
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=None))
    ingest = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
        caplog.at_level("WARNING", logger=loop.__name__),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is False
        assert await loop._ingest_one(None, _SUMMARY, order_map) is False

    assert order_map.last_push_error == DETAIL_UNAVAILABLE
    ingest.assert_not_awaited()
    warnings = [r for r in caplog.records if "detail is not available" in r.message]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_the_flag_clears_when_the_detail_finally_arrives():
    order_map = GrubOpsOrderMap(
        grubops_order_id=_SUMMARY["orderId"], last_push_error=DETAIL_UNAVAILABLE
    )
    info = {"orderHeader": {"orderStatus": "OrderStarted"}, "orderLines": [_ITEM]}
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=info))
    ingest = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is True

    assert order_map.last_push_error is None
    ingest.assert_awaited_once_with(None, info, order_map)


_ITEM = {"type": "ITEM", "name": "Nutella Cookie Melt (250 grams)", "unitPrice": 40}


@pytest.mark.asyncio
async def test_a_detail_served_before_its_lines_waits_instead_of_creating(monkeypatch):
    """AGG-20261107-086: GrubOps served the detail a second after placement with
    no lines, and the order was filed empty forever. An unmade order now waits
    for its lines as for a missing detail, then ingests once they arrive."""
    monkeypatch.setattr(
        loop.grubops_foodics_fallback,
        "build_from_foodics",
        AsyncMock(return_value=None),
    )
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    empty = {"orderHeader": {"orderStatus": "OrderStarted"}, "orderLines": []}
    full = {**empty, "orderLines": [_ITEM]}
    fake_provider = SimpleNamespace(get_order=AsyncMock(side_effect=[empty, full]))
    ingest = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is False
        assert order_map.last_push_error == DETAIL_UNAVAILABLE
        ingest.assert_not_awaited()

        assert await loop._ingest_one(None, _SUMMARY, order_map) is True

    assert order_map.last_push_error is None
    ingest.assert_awaited_once_with(None, full, order_map)


@pytest.mark.asyncio
async def test_a_made_order_with_a_lineless_detail_still_mirrors_its_status():
    order_map = GrubOpsOrderMap(
        grubops_order_id=_SUMMARY["orderId"], mm_order_id=uuid.uuid4()
    )
    info = {"orderHeader": {"orderStatus": "OrderCompleted"}, "orderLines": []}
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=info))
    ingest = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is True
    ingest.assert_awaited_once_with(None, info, order_map)


def test_only_an_item_row_counts_as_a_line():
    has = loop.grubops_orders_service.has_item_lines
    assert has({"orderLines": [_ITEM]})
    assert not has({"orderLines": [{"type": "MODIFIER", "name": "3 Pieces"}]})
    assert not has({"orderLines": None})
    assert not has({})


@pytest.mark.asyncio
async def test_a_missing_detail_on_a_made_order_leaves_its_error_alone():
    # An order already made (a re-poll of its status) is not "waiting for detail";
    # a 404 there must not overwrite a write-back error recorded on the row.
    order_map = GrubOpsOrderMap(
        grubops_order_id=_SUMMARY["orderId"],
        mm_order_id=uuid.uuid4(),
        last_push_error="foodics dispatch failed",
    )
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=None))
    with patch.object(loop, "provider", fake_provider):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is False
    assert order_map.last_push_error == "foodics dispatch failed"


# ── the Foodics fallback for a detail GrubOps withholds ──────────────────────


@pytest.mark.asyncio
async def test_a_withheld_detail_is_built_from_foodics_and_ingested():
    """Talabat 3937792428 (Barsha, 2026-10-05) was listed and never served. Past
    the grace, the same order is read from Foodics and goes through the
    unchanged ingest, so it reaches the register with its Foodics id."""
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    built = {"orderHeader": {"orderStatus": "OrderStarted"}, "_fallback": {}}
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=None))
    ingest = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
        patch.object(
            loop.grubops_foodics_fallback,
            "build_from_foodics",
            AsyncMock(return_value=built),
        ),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is True

    ingest.assert_awaited_once_with(None, built, order_map)
    assert order_map.last_push_error is None


@pytest.mark.asyncio
async def test_without_a_foodics_match_the_order_keeps_waiting_flagged():
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=None))
    ingest = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
        patch.object(
            loop.grubops_foodics_fallback,
            "build_from_foodics",
            AsyncMock(return_value=None),
        ),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is False

    ingest.assert_not_awaited()
    assert order_map.last_push_error == DETAIL_UNAVAILABLE


@pytest.mark.asyncio
async def test_a_foodics_built_order_follows_its_listing_while_detail_is_withheld():
    # A marketplace cancel reaches the listing; the detail still 404s.
    raw = {
        "orderHeader": {"orderStatus": "OrderStarted", "totalPrice": 55.0},
        "orderLines": [],
        "_fallback": {"source": "foodics"},
    }
    order_map = GrubOpsOrderMap(
        grubops_order_id=_SUMMARY["orderId"], mm_order_id=uuid.uuid4(), raw=raw
    )
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=None))
    ingest = AsyncMock()
    build = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", ingest),
        patch.object(loop.grubops_foodics_fallback, "build_from_foodics", build),
    ):
        summary = {**_SUMMARY, "status": "OrderCanceled"}
        assert await loop._ingest_one(None, summary, order_map) is True

    build.assert_not_awaited()
    (_db, info, _map), _ = ingest.await_args
    assert info["orderHeader"]["orderStatus"] == "OrderCanceled"
    assert info["orderHeader"]["totalPrice"] == 55.0


@pytest.mark.asyncio
async def test_a_served_order_never_touches_foodics():
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    info = {"orderHeader": {"orderStatus": "OrderStarted"}, "orderLines": [_ITEM]}
    fake_provider = SimpleNamespace(get_order=AsyncMock(return_value=info))
    build = AsyncMock()
    with (
        patch.object(loop, "provider", fake_provider),
        patch.object(loop.grubops_orders_service, "ingest", AsyncMock()),
        patch.object(loop.grubops_foodics_fallback, "build_from_foodics", build),
    ):
        assert await loop._ingest_one(None, _SUMMARY, order_map) is True
    build.assert_not_awaited()


def _made_order(**kwargs):
    defaults = dict(
        customer_name="Hana Unknown",
        customer_phone="+97144451555",
        customer_phone_country="AE",
        customer_phone_type="landline",
        customer_phone_access_code=None,
        email="",
        total=Decimal("55.00"),
        order_number="AGG-20261005-070",
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_the_served_detail_fills_only_what_the_listing_lacked(caplog):
    order = _made_order()
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    info = {
        "orderHeader": {"totalPrice": 55.0},
        "customer": {
            "customerName": "Someone Else",
            "customerMobile": "+971501234567",
            "customerEmail": "hana@example.com",
        },
    }
    with caplog.at_level("WARNING", logger=g.__name__):
        g._upgrade_from_detail(order, info, order_map)

    assert order.customer_name == "Hana Unknown"
    assert order.customer_phone == "+97144451555"
    assert order.email == "hana@example.com"
    assert not [r for r in caplog.records if "keeps its total" in r.message]


def test_a_served_total_that_disagrees_is_reported_not_rewritten(caplog):
    order = _made_order()
    order_map = GrubOpsOrderMap(grubops_order_id=_SUMMARY["orderId"])
    info = {"orderHeader": {"totalPrice": 60.0}, "customer": {}}
    with caplog.at_level("WARNING", logger=g.__name__):
        g._upgrade_from_detail(order, info, order_map)

    assert order.total == Decimal("55.00")
    assert [r for r in caplog.records if "keeps its total" in r.message]


def test_only_a_foodics_payload_reads_as_built_from_foodics():
    assert g._built_from_foodics({"_fallback": {"source": "foodics"}})
    assert not g._built_from_foodics({"orderHeader": {}})
    assert not g._built_from_foodics(None)


async def test_reverse_maps_resolves_foodics_minted_external_id():
    """A size created in MM first carries a Foodics-minted `externalId`
    (AGG-20261130-032): it must resolve through the approved Foodics map."""
    import uuid as _uuid
    from unittest.mock import AsyncMock, MagicMock

    from app.services.grubops import grubops_orders_service as g

    foodics_option = "A3592141-BF8F-47E9-A346-24793E83650B"
    mm_option = _uuid.uuid4()
    results = [
        [],  # MM products by uuid
        [],  # MM options by uuid
        [(foodics_option.lower(), "option", None, mm_option)],  # foodics map
    ]

    def _res(rows):
        r = MagicMock()
        r.__iter__ = lambda self: iter(rows)
        return r

    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_res(x) for x in results])
    products, options = await g._reverse_maps(
        db, set(), set(), external_ids={foodics_option}
    )
    assert products == {}
    assert options == {foodics_option: {"modifier_option_id": mm_option}}


# ── 2026-12-09: orders GrubTech rejects on arrival ───────────────────────────


def test_the_sweep_polls_rejections_as_well_as_live_orders():
    """Barsha Keeta 6087843699464432 was rejected on arrival (an option held out
    of stock) and never reached MM: the mixed listing asked for its status but
    GrubOps does not return ended orders there. The endings are polled in their
    own listing, and each still maps to an MM status."""
    ended = loop.grubops_orders_service.ENDED_STATUSES
    assert set(ended) == {"OrderRejected", "OrderCanceled", "OrderFailed"}
    for status in [*g.LIVE_STATUSES, *ended]:
        assert status in g._STATUS_TO_MM


@pytest.mark.asyncio
async def test_ended_orders_come_from_their_own_listing_without_duplicates():
    """GrubOps drops ended statuses from a mixed-status listing, so they are a
    second call; an order both listings return is kept once."""
    calls = []

    async def fake_list(*, statuses):
        calls.append(list(statuses))
        return [{"orderId": 1}, {"orderId": 2}]

    with patch.object(loop.provider, "list_orders", fake_list):
        got = await loop._ended_summaries({"1"})
    assert calls == [loop.grubops_orders_service.ENDED_STATUSES]
    assert got == [{"orderId": 2}]


@pytest.mark.asyncio
async def test_an_ended_listing_failure_costs_nothing_else():
    async def boom(*, statuses):
        raise loop.GrubOpsError("down")

    with patch.object(loop.provider, "list_orders", boom):
        assert await loop._ended_summaries(set()) == []


def _rejected_info(created_at=None):
    from datetime import datetime, timezone

    created = created_at or datetime.now(timezone.utc).isoformat()
    return {
        "orderHeader": {
            "orderStatus": "OrderRejected",
            "totalPrice": 45,
            "createdAt": created,
        },
        "orderLines": [
            {
                "type": "ITEM",
                "name": "Nutella Cookie Melt",
                "recipeId": "R1",
                "unitPrice": 0,
                "quantity": 1,
            },
            {
                "type": "MODIFIER",
                "name": "250 grams",
                "modifierId": "M1",
                "unitPrice": 45,
                "quantity": 1,
            },
        ],
        "orderHistories": [
            {
                "status": "OrderRejected",
                "description": "[250 grams, 250 grams] are not available in this location",
            }
        ],
    }


async def _create(quiet: bool):
    order_map = SimpleNamespace(
        location_id="L1",
        grubops_order_id="G1",
        external_id="6087843699464432",
        source_channel="Keeta 2.0",
        last_push_error=None,
    )
    added: list = []
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))  # a branch
    db.add = added.append
    db.flush = AsyncMock()
    db.execute = AsyncMock()
    db.begin_nested = nullcontext
    db.scalar = AsyncMock(return_value=None)
    attach, notify, decrement = AsyncMock(), AsyncMock(), AsyncMock()
    from app.services import push_service
    from app.services.pos import pos_order_service

    with (
        patch.object(g, "_resolve_branch", AsyncMock(return_value=uuid.uuid4())),
        patch.object(
            g,
            "_reverse_maps",
            AsyncMock(
                return_value=(
                    {"R1": uuid.uuid4()},
                    {"M1": {"modifier_option_id": uuid.uuid4()}},
                )
            ),
        ),
        patch.object(g, "_generate_order_number", AsyncMock(return_value="AGG-X-1")),
        patch.object(g, "_decrement_stock", decrement),
        patch.object(g.order_fees, "stamp", AsyncMock()),
        patch.object(pos_order_service, "attach_aggregator_order", attach),
        patch.object(push_service, "notify_order_placed", notify),
    ):
        order = await g._create_order(db, _rejected_info(), order_map, quiet=quiet)
    return order, attach, notify, decrement, added


@pytest.mark.asyncio
async def test_a_quiet_create_files_the_record_but_never_reaches_the_shop():
    order, attach, notify, decrement, added = await _create(quiet=True)
    assert order is not None
    assert any(isinstance(a, g.OrderItem) for a in added)  # the lines are kept
    attach.assert_not_awaited()
    notify.assert_not_awaited()
    decrement.assert_not_awaited()
    assert not getattr(order, "stock_drawn", False)


@pytest.mark.asyncio
async def test_a_normal_create_still_rings_the_register_and_draws_stock():
    order, attach, notify, decrement, _ = await _create(quiet=False)
    attach.assert_awaited_once()
    notify.assert_awaited_once()
    decrement.assert_awaited_once()
    assert order.stock_drawn is True


def _ingest_map(mm_order_id=None):
    return SimpleNamespace(
        mm_order_id=mm_order_id,
        grubops_order_id="G1",
        external_id="6087843699464432",
        raw=None,
        foodics_order_id=None,
        last_grubops_status=None,
    )


@pytest.mark.asyncio
async def test_an_order_first_seen_rejected_is_filed_cancelled_with_a_notice():
    order = SimpleNamespace(
        id=uuid.uuid4(),
        order_number="AGG-X-1",
        aggregator_channel="keeta",
        status=OrderStatusEnum.CREATED,
    )
    create = AsyncMock(return_value=order)
    apply = AsyncMock()
    notice = AsyncMock()
    from app.services import push_service

    db = AsyncMock()
    with (
        patch.object(g, "_create_order", create),
        patch.object(g, "_apply_status", apply),
        patch.object(push_service, "notify_order_rejected", notice),
    ):
        await g.ingest(db, _rejected_info(), _ingest_map())

    assert create.await_args.kwargs == {"quiet": True}
    target = apply.await_args.args[2]
    assert target == OrderStatusEnum.CANCELLED
    assert apply.await_args.kwargs["reason"].startswith("[250 grams, 250 grams]")
    notice.assert_awaited_once()
    assert notice.await_args.kwargs["reason"].startswith("[250 grams")


@pytest.mark.asyncio
async def test_a_live_order_that_is_later_cancelled_gets_no_rejection_notice():
    order = SimpleNamespace(
        id=uuid.uuid4(),
        order_number="AGG-X-2",
        aggregator_channel="keeta",
        status=OrderStatusEnum.ARRIVED_AT_POS,
        items=[],
    )
    result = MagicMock()
    result.scalar_one_or_none.return_value = order
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    notice = AsyncMock()
    from app.services import push_service

    with (
        patch.object(g, "_apply_status", AsyncMock()),
        patch.object(push_service, "notify_order_rejected", notice),
    ):
        await g.ingest(db, _rejected_info(), _ingest_map(mm_order_id=order.id))
    notice.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_stale_rejection_is_filed_without_ringing_the_counter():
    """The first sweep after this shipped files rejections up to a day old; those
    are recorded but must not send the counter a burst of stale notices."""
    order = SimpleNamespace(
        id=uuid.uuid4(),
        order_number="AGG-X-3",
        aggregator_channel="keeta",
        status=OrderStatusEnum.CREATED,
    )
    notice = AsyncMock()
    from app.services import push_service

    with (
        patch.object(g, "_create_order", AsyncMock(return_value=order)),
        patch.object(g, "_apply_status", AsyncMock()),
        patch.object(push_service, "notify_order_rejected", notice),
    ):
        await g.ingest(
            AsyncMock(), _rejected_info("2026-12-08T08:02:42.419Z"), _ingest_map()
        )
    notice.assert_not_awaited()


def test_a_rejected_order_is_dated_by_the_header_when_it_has_no_created_event():
    info = {
        "orderHeader": {"createdAt": "2026-12-09T09:40:44Z"},
        "orderLines": [{"createdAt": None}],
        "orderHistories": [
            {"status": "OrderRejected", "timeStamp": "2026-12-09T09:40:44Z"}
        ],
    }
    placed = g._placed_at(info)
    assert placed is not None and placed.isoformat().startswith("2026-12-09T09:40:44")


def test_cancelling_an_order_that_never_reached_the_register_does_not_void_a_check():
    order = SimpleNamespace(pos_status=None, closed_at=None)
    g._sync_pos_status(order, OrderStatusEnum.CANCELLED)
    assert order.pos_status is None
    on_register = SimpleNamespace(pos_status="active", closed_at=None)
    g._sync_pos_status(on_register, OrderStatusEnum.CANCELLED)
    assert on_register.pos_status == "void"
