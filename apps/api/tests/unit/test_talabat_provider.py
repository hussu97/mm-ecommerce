"""Unit tests for the Talabat provider — pure Python, no DB, no httpx.

Coverage areas:
1. `_split_balanced`            — comma-split that skips commas inside (…).
2. `_extract_item_modifiers`    — parenthetical + plus-addon extraction.
3. `_parse_items_text`          — qty/name parsing with improved splitter.
4. `TalabatClient._items_from_row` — modifier extraction from CSV rows.
5. `TalabatClient._parse_bundle_bytes` — xlsx/zip bundle parsing (in-memory fixture).
"""

from __future__ import annotations

import io
import zipfile
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openpyxl import Workbook

from app.services.providers.talabat_provider import (
    _VENDOR_API_ORIGIN,
    TalabatClient,
    _extract_item_modifiers,
    _parse_items_text,
    _split_balanced,
    _status_events_from_row,
    _status_word,
)

# ── 1. _split_balanced ────────────────────────────────────────────────────────


def test_split_balanced_plain_csv():
    assert _split_balanced("1 Burger, 2 Fries") == ["1 Burger", "2 Fries"]


def test_split_balanced_keeps_paren_commas():
    result = _split_balanced("1 Burger (No pickle, Extra cheese), 2 Fries")
    assert result == ["1 Burger (No pickle, Extra cheese)", "2 Fries"]


def test_split_balanced_no_comma():
    assert _split_balanced("1 Burger") == ["1 Burger"]


def test_split_balanced_empty():
    assert _split_balanced("") == []


def test_split_balanced_multiple_parens():
    result = _split_balanced("1 A (x, y), 2 B (p, q), 3 C")
    assert result == ["1 A (x, y)", "2 B (p, q)", "3 C"]


def test_split_balanced_keeps_square_bracket_commas():
    # A Talabat box lists its picks in [ … ]; those commas must not split the line.
    result = _split_balanced("Mix Brownies Box of 3 [Tiramisu, Raspberry, Brookie]")
    assert result == ["Mix Brownies Box of 3 [Tiramisu, Raspberry, Brookie]"]


def test_split_balanced_box_then_next_item():
    result = _split_balanced("Mix Brownies Box of 3 [Tiramisu, Brookie], 1 Latte")
    assert result == ["Mix Brownies Box of 3 [Tiramisu, Brookie]", "1 Latte"]


# ── 2. _extract_item_modifiers ────────────────────────────────────────────────


def test_extract_item_modifiers_no_modifiers():
    name, mods = _extract_item_modifiers("Chicken Burger")
    assert name == "Chicken Burger"
    assert mods == []


def test_extract_item_modifiers_parenthetical():
    name, mods = _extract_item_modifiers("Chicken Burger (No pickle, Extra cheese)")
    assert name == "Chicken Burger"
    assert mods == ["No pickle", "Extra cheese"]


def test_extract_item_modifiers_plus_addon():
    name, mods = _extract_item_modifiers("Pizza + Extra Cheese + No Olives")
    assert name == "Pizza"
    assert mods == ["Extra Cheese", "No Olives"]


def test_extract_item_modifiers_paren_plus_combo():
    # Parenthetical extracted first, then remaining + chain
    name, mods = _extract_item_modifiers("Burger + Sauce (Special)")
    # "(Special)" is at the end of the whole token
    assert "Burger" in name
    assert len(mods) >= 1


def test_extract_item_modifiers_parenthetical_single():
    name, mods = _extract_item_modifiers("Fries (Large)")
    assert name == "Fries"
    assert mods == ["Large"]


def test_extract_item_modifiers_square_bracket_box():
    # The box's chosen items are in [ … ]; strip them to a clean, mappable name.
    name, mods = _extract_item_modifiers(
        "Mix Brownies Box of 3 [Tiramisu, Raspberry, Brookie]"
    )
    assert name == "Mix Brownies Box of 3"
    assert mods == ["Tiramisu", "Raspberry", "Brookie"]


def test_extract_item_modifiers_keeps_size_suffix():
    # A "(250 grams)" suffix is product identity (Talabat splits Cookie Melt into
    # distinct 250g/500g SKUs), NOT a modifier — keep it so the sized name maps.
    # Regression: stripping it left a bare "Lotus Cookie Melt" that matched no
    # product and consumed no stock.
    for sized in (
        "Lotus Cookie Melt (250 grams)",
        "Nutella Cookie Melt (500 grams)",
        "Brookie Cookie Melt (500 g)",
    ):
        name, mods = _extract_item_modifiers(sized)
        assert name == sized
        assert mods == []
    # A genuine modifier parenthetical is still stripped.
    name, mods = _extract_item_modifiers("Fries (Large)")
    assert name == "Fries"
    assert mods == ["Large"]


def test_extract_item_modifiers_piece_count_stays_a_modifier():
    # A count like "(3 Pieces)" is a genuine quantity MODIFIER that carries its own
    # recipe (Eggless Fudge Brownies 3/6/9 Pieces) — it must be extracted, NOT kept
    # in the name. Only WEIGHT suffixes are product identity. Volume too stays a
    # modifier.
    for name_in, exp_name, exp_mod in (
        ("Eggless Fudge Brownies (3 Pieces)", "Eggless Fudge Brownies", "3 Pieces"),
        ("Brownies (6 pcs)", "Brownies", "6 pcs"),
        ("Soft Drink (500 ml)", "Soft Drink", "500 ml"),
    ):
        name, mods = _extract_item_modifiers(name_in)
        assert name == exp_name
        assert mods == [exp_mod]


def test_extract_item_modifiers_trailing_whitespace():
    name, mods = _extract_item_modifiers("  Burger (No onion)  ")
    assert name == "Burger"
    assert mods == ["No onion"]


# ── 3. _parse_items_text ──────────────────────────────────────────────────────


def test_parse_items_text_none():
    assert _parse_items_text(None) == []


def test_parse_items_text_empty():
    assert _parse_items_text("") == []


def test_parse_items_text_single_item_with_qty():
    result = _parse_items_text("2 Chicken Burger")
    assert result == [(Decimal("2"), "Chicken Burger")]


def test_parse_items_text_no_qty_prefix():
    result = _parse_items_text("Chicken Burger")
    assert result == [(Decimal("1"), "Chicken Burger")]


def test_parse_items_text_comma_separated():
    result = _parse_items_text("1 Burger, 2 Fries")
    assert len(result) == 2
    assert result[0] == (Decimal("1"), "Burger")
    assert result[1] == (Decimal("2"), "Fries")


def test_parse_items_text_newline_separated():
    result = _parse_items_text("1 Burger\n2 Fries\n1 Soda")
    assert len(result) == 3


def test_parse_items_text_parenthetical_not_split():
    """Modifier commas inside (…) must not split the item into multiple tokens."""
    result = _parse_items_text("1 Burger (No pickle, Extra cheese), 2 Fries")
    assert len(result) == 2
    assert result[0][0] == Decimal("1")
    assert "Burger" in result[0][1]
    assert result[1] == (Decimal("2"), "Fries")


def test_parse_items_text_semicolon_separated():
    result = _parse_items_text("1 Burger; 2 Fries")
    assert len(result) == 2


# ── 4. TalabatClient._items_from_row ──────────────────────────────────────────


def test_items_from_row_single_item_no_modifiers():
    row = {"Order Items": "2 Chicken Burger", "Subtotal": "50.00"}
    items = TalabatClient._items_from_row(row, "ORD-001", Decimal("50.00"))
    assert len(items) == 1
    item = items[0]
    assert item.item_name == "Chicken Burger"
    assert item.quantity == Decimal("2")
    assert item.modifiers == []
    assert item.modifiers_text is None
    assert item.amount_is_known is True
    assert item.gross_sales == Decimal("50.00")


def test_items_from_row_single_item_with_parenthetical_modifiers():
    row = {"Order Items": "1 Burger (No pickle, Extra cheese)"}
    items = TalabatClient._items_from_row(row, "ORD-002", Decimal("30.00"))
    assert len(items) == 1
    item = items[0]
    assert item.item_name == "Burger"
    assert len(item.modifiers) == 2
    mod_names = {m.name for m in item.modifiers}
    assert "No pickle" in mod_names
    assert "Extra cheese" in mod_names
    for mod in item.modifiers:
        assert mod.quantity == Decimal("1")
    assert item.modifiers_text == "Burger (No pickle, Extra cheese)"


def test_items_from_row_single_item_with_plus_addon():
    row = {"Order Items": "1 Pizza + Extra Cheese + No Olives"}
    items = TalabatClient._items_from_row(row, "ORD-003", Decimal("45.00"))
    assert len(items) == 1
    item = items[0]
    assert item.item_name == "Pizza"
    assert len(item.modifiers) == 2
    mod_names = {m.name for m in item.modifiers}
    assert "Extra Cheese" in mod_names
    assert "No Olives" in mod_names


def test_items_from_row_multiple_items_no_money():
    row = {"Order Items": "1 Burger, 2 Fries"}
    items = TalabatClient._items_from_row(row, "ORD-004", Decimal("70.00"))
    assert len(items) == 2
    for item in items:
        assert item.amount_is_known is False
        assert item.gross_sales is None


def test_items_from_row_dedicated_modifier_column_single_item():
    """Dedicated modifier column takes priority over free-text extraction."""
    row = {
        "Order Items": "1 Chicken Burger",
        "Modifier names": "No pickle; Extra sauce",
    }
    items = TalabatClient._items_from_row(row, "ORD-005", Decimal("35.00"))
    assert len(items) == 1
    mod_names = {m.name for m in items[0].modifiers}
    assert "No pickle" in mod_names
    assert "Extra sauce" in mod_names


def test_items_from_row_dedicated_column_ignored_for_multiple_items():
    """Modifier column is not assigned when there are multiple items."""
    row = {
        "Order Items": "1 Burger, 1 Fries",
        "Modifier names": "No pickle",
    }
    items = TalabatClient._items_from_row(row, "ORD-006", Decimal("60.00"))
    assert len(items) == 2
    # Column should not be applied when multiple items (ambiguous ownership)
    for item in items:
        assert item.modifiers == []


def test_items_from_row_empty_items_field():
    row = {"Order Items": ""}
    items = TalabatClient._items_from_row(row, "ORD-007", None)
    assert items == []


def test_items_from_row_source_keys_are_sequential():
    row = {"Order Items": "1 Burger\n2 Fries\n1 Soda"}
    items = TalabatClient._items_from_row(row, "ORD-008", None)
    assert [i.source_key for i in items] == ["ORD-008:1", "ORD-008:2", "ORD-008:3"]


# ── 4b. status_events + cancellation_fee (timeline + fee mapping) ─────────────


def _csv_from_rows(rows: list[dict]) -> str:
    """Serialise dict rows to a CSV string, unioning their keys as the header."""
    import csv

    fieldnames: list[str] = []
    for r in rows:
        for k in r:
            if k not in fieldnames:
                fieldnames.append(k)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames)
    writer.writeheader()
    for r in rows:
        writer.writerow(r)
    return buf.getvalue()


def test_status_events_from_row_full_delivered_timeline():
    row = {
        "Order received at": "2026-08-28 18:00",
        "Accepted at": "2026-08-28 18:02",
        "Ready to pick up at": "2026-08-28 18:15",
        "Rider near pickup at": "2026-08-28 18:18",
        "In delivery at": "2026-08-28 18:20",
        "Delivered at": "2026-08-28 18:40",
        "Cancelled at": "",
    }
    events = _status_events_from_row(row)
    # The cancelled cell is empty → six events, in lifecycle order.
    assert [e.status for e in events] == [
        "received",
        "accepted",
        "ready",
        "rider_near_pickup",
        "in_delivery",
        "delivered",
    ]
    # sequence reflects the fixed lifecycle order, not the sparse subset.
    assert [e.sequence for e in events] == [0, 1, 2, 3, 4, 5]
    received = events[0]
    assert received.at == datetime(2026, 8, 28, 18, 0)
    delivered = events[-1]
    assert delivered.at == datetime(2026, 8, 28, 18, 40)


def test_status_events_from_row_partial_and_cancelled():
    # An order that was received, accepted, then cancelled (never delivered).
    row = {
        "Order received at": "2026-08-28 18:00",
        "Accepted at": "2026-08-28 18:02",
        "Ready to pick up at": "",
        "Cancelled at": "2026-08-28 18:05",
    }
    events = _status_events_from_row(row)
    assert [e.status for e in events] == ["received", "accepted", "cancelled"]
    # "cancelled" keeps its lifecycle position (index 6 in the mapping).
    assert [e.sequence for e in events] == [0, 1, 6]
    assert events[-1].at == datetime(2026, 8, 28, 18, 5)


def test_status_events_from_row_absent_columns_emit_nothing():
    assert _status_events_from_row({"Order ID": "X", "Subtotal": "10.00"}) == []


def test_orders_from_csv_delivered_order_has_full_status_events():
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-1001",
                "Payment type": "Online",
                "Store ID": "711571",
                "Order status": "Delivered",
                "Subtotal": "50.00",
                "Order Items": "1 Chicken Burger",
                "Commission": "5.00",
                "Online Payment Fee": "1.00",
                "Avoidable cancellation fee": "0.00",
                "Order received at": "2026-08-28 18:00",
                "Accepted at": "2026-08-28 18:02",
                "Ready to pick up at": "2026-08-28 18:15",
                "Rider near pickup at": "2026-08-28 18:18",
                "In delivery at": "2026-08-28 18:20",
                "Delivered at": "2026-08-28 18:40",
                "Cancelled at": "",
            }
        ]
    )
    orders = client._orders_from_csv(csv_text)
    assert len(orders) == 1
    order = orders[0]
    assert order.external_order_id == "TB-1001"
    assert order.status == "Delivered"
    assert [e.status for e in order.status_events] == [
        "received",
        "accepted",
        "ready",
        "rider_near_pickup",
        "in_delivery",
        "delivered",
    ]
    assert order.status_events[0].at == datetime(2026, 8, 28, 18, 0)
    assert order.status_events[-1].at == datetime(2026, 8, 28, 18, 40)
    assert order.commission_amount == Decimal("5.00")
    assert order.payment_fee == Decimal("1.00")
    # A present "0.00" is a real zero, not unknown.
    assert order.cancellation_fee == Decimal("0.00")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Delivered", "Delivered"),
        ("Picked up", "Picked up"),
        ("  Cancelled ", "Cancelled"),
        ("", None),
        (None, None),
        # Untranslated label key leaked by the Report Builder (prod, 2026-10-09).
        (
            "plugins.reports.order_details_report.displayed_at_vendor",
            "Displayed at vendor",
        ),
    ],
)
def test_status_word_decodes_leaked_i18n_key(raw, expected):
    assert _status_word(raw) == expected


def test_orders_from_csv_i18n_status_key_fits_the_column():
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "3946101752",
                "Store ID": "728173",
                "Order status": "plugins.reports.order_details_report.displayed_at_vendor",
                "Subtotal": "40.00",
                "Order received at": "2026-10-09 15:43",
            }
        ]
    )
    (order,) = client._orders_from_csv(csv_text)
    assert order.status == "Displayed at vendor"
    assert len(order.status) <= 40


def test_orders_from_csv_cancelled_order_sets_cancellation_fee():
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-2002",
                "Payment type": "Online",
                "Store ID": "728173",
                "Order status": "Cancelled",
                "Subtotal": "40.00",
                "Order Items": "1 Fries",
                "Commission": "4.00",
                "Online Payment Fee": "0.80",
                "Avoidable cancellation fee": "12.50",
                "Order received at": "2026-08-28 19:00",
                "Accepted at": "2026-08-28 19:01",
                "Ready to pick up at": "",
                "Rider near pickup at": "",
                "In delivery at": "",
                "Delivered at": "",
                "Cancelled at": "2026-08-28 19:04",
            }
        ]
    )
    orders = client._orders_from_csv(csv_text)
    assert len(orders) == 1
    order = orders[0]
    assert order.status == "Cancelled"
    assert order.cancellation_fee == Decimal("12.50")
    # Timeline stops at accepted, then jumps to cancelled — no delivery steps.
    assert [e.status for e in order.status_events] == [
        "received",
        "accepted",
        "cancelled",
    ]
    assert order.status_events[-1].at == datetime(2026, 8, 28, 19, 4)
    # payment_fee still maps from Online Payment Fee.
    assert order.payment_fee == Decimal("0.80")


def test_orders_from_csv_maps_talabat_pro_fee_to_marketing_fee():
    """The flat AED-4 "Marketing Fees" column is the Talabat Pro fee (a merchant
    cost), carried on marketing_fee and distinct from the percentage payment fee."""
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-3003",
                "Payment type": "Online",
                "Store ID": "728173",
                "Order status": "Delivered",
                "Subtotal": "40.00",
                "Order Items": "1 Cake",
                "Commission": "12.60",
                "Online Payment Fee": "0.84",
                "Marketing Fees Total": "4.00",
                "Order received at": "2026-09-10 19:00",
                "Accepted at": "2026-09-10 19:01",
                "Ready to pick up at": "2026-09-10 19:05",
                "Rider near pickup at": "",
                "In delivery at": "2026-09-10 19:10",
                "Delivered at": "2026-09-10 19:30",
                "Cancelled at": "",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    assert order.marketing_fee == Decimal("4.00")
    assert order.commission_amount == Decimal("12.60")
    assert order.payment_fee == Decimal("0.84")


# A delivered order exported before Talabat bills it (the day after the sale):
# every fee column and the payout ship as 0.00 and "Payment type" is blank. Shape
# from prod rows on 2026-09-24.
_UNBILLED_ROW = {
    "Order ID": "TB-5005",
    "Store ID": "711571",
    "Order status": "Delivered",
    "Payment type": "",
    "Payment method": "",
    "Subtotal": "40.00",
    "Order Items": "1 Cake",
    "Commission": "0.00",
    "Online Payment Fee": "0.00",
    "Marketing Fees Total": "0.00",
    "Avoidable cancellation fee": "0.00",
    "Payout Amount": "0.00",
    "Order received at": "2026-09-24 19:00",
    "Delivered at": "2026-09-24 19:30",
}


def test_orders_from_csv_unbilled_order_has_unknown_fees_not_zero():
    """Before billing, the 0.00s mean "not billed yet", not "free". They parse as
    None, so the order's fees stay pending (the P&L's "*") instead of reading as
    a ~100% margin. None also means ingest keeps any fees already stored, instead
    of a later export zeroing them."""
    client = TalabatClient()
    order = client._orders_from_csv(_csv_from_rows([_UNBILLED_ROW]))[0]
    assert order.gross_sales == Decimal("40.00")  # the sale itself is known
    assert order.commission_amount is None
    assert order.payment_fee is None
    assert order.marketing_fee is None
    assert order.cancellation_fee is None
    assert order.net_payable is None


@pytest.mark.parametrize(
    ("flag", "expected"), [("Y", True), ("N", False), ("", None), (" y ", True)]
)
def test_orders_from_csv_is_subscription_order_is_talabat_pro(flag, expected):
    """ "Is Subscription Order" is Talabat Pro: Y/N map to a member flag, and
    anything else is unknown."""
    client = TalabatClient()
    row = {**_UNBILLED_ROW, "Is Subscription Order": flag}
    order = client._orders_from_csv(_csv_from_rows([row]))[0]
    assert order.customer_is_member is expected


def test_orders_from_csv_billed_zero_fees_stay_zero():
    """Once billed ("Payment type" filled), a 0.00 is a real zero: a cash order
    has no online payment fee, and a non-Pro order has no marketing fee."""
    client = TalabatClient()
    row = {
        **_UNBILLED_ROW,
        "Payment type": "Cash",
        "Payment method": "Cash",
        "Commission": "12.60",
        "Payout Amount": "27.40",
    }
    order = client._orders_from_csv(_csv_from_rows([row]))[0]
    assert order.commission_amount == Decimal("12.60")
    assert order.payment_fee == Decimal("0.00")
    assert order.marketing_fee == Decimal("0.00")
    assert order.net_payable == Decimal("27.40")


def test_orders_from_csv_absent_cancellation_fee_column_is_none():
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-3003",
                "Store ID": "793319",
                "Order status": "Delivered",
                "Subtotal": "20.00",
                "Order Items": "1 Soda",
                "Order received at": "2026-08-28 20:00",
                "Delivered at": "2026-08-28 20:20",
            }
        ]
    )
    orders = client._orders_from_csv(csv_text)
    assert len(orders) == 1
    order = orders[0]
    # No cancellation-fee column at all → unknown (None), never coerced to 0.
    assert order.cancellation_fee is None
    assert [e.status for e in order.status_events] == ["received", "delivered"]


def test_orders_from_csv_missing_item_reversal_sets_refund_amount():
    # A delivered order the customer reported a missing item on: Talabat refunds
    # them and bills it back as an "Operational Charges" line — carried as the
    # order's refund so the promote step lowers net without touching gross.
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-4004",
                "Store ID": "793319",
                "Order status": "Delivered",
                "Subtotal": "140.00",
                "Order Items": "1 Brookie Cookie Melt (500 grams)",
                "Operational Charges": "70.00",
                "Vendor Refunds": "0.00",
                "Order received at": "2026-09-09 15:14",
                "Delivered at": "2026-09-09 15:48",
                "Cancelled at": "",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    assert order.status == "Delivered"
    assert order.gross_sales == Decimal("140.00")  # gross the customer was charged
    assert order.refund_amount == Decimal("70.00")  # missing-item reversal


def test_orders_from_csv_vendor_refund_is_talabat_funded_not_a_refund():
    """Prod 3946944067: Talabat refunded the customer 30 of a 70 sale at its own
    cost. It reports subtotal 40 and "Vendor Refunds" 30, bills commission on 70
    and pays 44.16 = 40 - 21 - 0.84 - 4 + 30. The sale is 70 with nothing off it."""
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-4005",
                "Store ID": "711571",
                "Order status": "Delivered",
                "Subtotal": "40.00",
                "Order Items": "1 Brookie Cookie Melt (250 grams)",
                "Operational Charges": "0.00",
                "Vendor Refunds": "30.00",
                "Order received at": "2026-10-09 21:05",
                "Delivered at": "2026-10-09 22:02",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    assert order.gross_sales == Decimal("70.00")
    assert order.refund_amount is None


def test_orders_from_csv_amount_owed_back_is_not_more_refund():
    """Prod 3959129572: a 45 order with a 40 quality refund (Operational Charges)
    nets -8.79, and Talabat shows that shortfall as "Amount owed back" 8.79. The
    refund is 40; adding the shortfall pushed it to the 45 cap."""
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-4006",
                "Store ID": "711571",
                "Order status": "Delivered",
                "Subtotal": "45.00",
                "Order Items": "1 Cake",
                "Operational Charges": "40.00",
                "Vendor Refunds": "0.00",
                "Amount owed back to Talabat": "8.79",
                "Order received at": "2026-10-15 14:30",
                "Delivered at": "2026-10-15 15:11",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    assert order.gross_sales == Decimal("45.00")
    assert order.refund_amount == Decimal("40.00")


def test_orders_from_csv_reversal_capped_at_subtotal():
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-4006",
                "Store ID": "793319",
                "Order status": "Delivered",
                "Subtotal": "40.00",
                "Order Items": "1 Soda",
                "Operational Charges": "60.00",
                "Order received at": "2026-09-09 10:00",
                "Delivered at": "2026-09-09 10:20",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    # Never book back more than the sale itself.
    assert order.refund_amount == Decimal("40.00")


def test_orders_from_csv_no_reversal_columns_leaves_refund_none():
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-4007",
                "Store ID": "793319",
                "Order status": "Delivered",
                "Subtotal": "70.00",
                "Order Items": "1 Brookie Cookie Melt (500 grams)",
                "Operational Charges": "0.00",
                "Vendor Refunds": "0.00",
                "Order received at": "2026-09-09 16:24",
                "Delivered at": "2026-09-09 17:06",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    assert order.refund_amount is None


def test_orders_from_csv_cancelled_order_reversal_ignored():
    # A cancelled order's whole value is handled by the cancellation path — its
    # "Vendor Refunds" is not a partial reversal to book onto refund_amount.
    client = TalabatClient()
    csv_text = _csv_from_rows(
        [
            {
                "Order ID": "TB-4008",
                "Store ID": "793319",
                "Order status": "Cancelled",
                "Subtotal": "110.00",
                "Order Items": "1 Cake",
                "Vendor Refunds": "33.00",
                "Order received at": "2026-08-30 12:00",
                "Cancelled at": "2026-08-30 12:05",
            }
        ]
    )
    order = client._orders_from_csv(csv_text)[0]
    assert order.status == "Cancelled"
    assert order.refund_amount is None


# ── 5. TalabatClient._parse_bundle_bytes ──────────────────────────────────────


def _make_bundle_bytes(
    *,
    period_title: str = "Brand - 01/08/2026 - 31/08/2026",
    rows: list[dict],
) -> bytes:
    """Build an in-memory zip containing a Detailed_*.xlsx matching the Talabat format."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"

    # A1: period title
    ws["A1"] = period_title

    # Header row at row 2 (within the first 10 that the parser scans)
    headers = [
        "Order Id",
        "Branch Id",
        "Date / Time",
        "SubTotal",
        "Commission VAT Exclu.",
        "Commission VAT",
        "Payment Handling Charges",
        "Payment Handling Charges VAT",
        "Promotional Fees",
        "Sponsored Deal Fees",
        "Avoidable Wait Time Fee",
        "Avoidable Wait Time Fee VAT",
        "Cost Per Order",
        "GEM Fee",
        "Loyalty Charges",
        "Net Payment Per Order",
    ]
    ws.append(headers)

    for r in rows:
        ws.append([r.get(h) for h in headers])

    xlsx_buf = io.BytesIO()
    wb.save(xlsx_buf)
    xlsx_bytes = xlsx_buf.getvalue()

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("Detailed_August_2026.xlsx", xlsx_bytes)
    return zip_buf.getvalue()


def test_parse_bundle_bytes_basic_single_branch():
    bundle = _make_bundle_bytes(
        rows=[
            {
                "Order Id": 100001,
                "Branch Id": "BR001",
                "Date / Time": datetime(2026, 8, 5, 12, 30),
                "SubTotal": 50.0,
                "Commission VAT Exclu.": 5.0,
                "Commission VAT": 0.25,
                "Payment Handling Charges": 2.0,
                "Payment Handling Charges VAT": 0.1,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 42.65,
            }
        ]
    )
    statements = TalabatClient._parse_bundle_bytes(bundle)
    assert len(statements) == 1
    stmt = statements[0]
    assert stmt.statement_id == "detailed-2026-08-01-2026-08-31-BR001"
    assert stmt.period_start == "2026-08-01"
    assert stmt.period_end == "2026-08-31"
    assert stmt.external_outlet_id == "BR001"
    assert stmt.currency == "AED"
    assert stmt.gross_sales == Decimal("50.00")
    # total_fees = commission + payment_handling (all non-zero fee cols)
    assert stmt.total_fees == Decimal("7.00")
    # total_vat = commission_vat + payment_handling_vat
    assert stmt.total_vat == Decimal("0.35")
    assert stmt.net_payable == Decimal("42.65")


def test_parse_bundle_bytes_lines_attached():
    bundle = _make_bundle_bytes(
        rows=[
            {
                "Order Id": 200001,
                "Branch Id": "BR001",
                "Date / Time": datetime(2026, 8, 10),
                "SubTotal": 80.0,
                "Commission VAT Exclu.": 8.0,
                "Commission VAT": 0.4,
                "Payment Handling Charges": 3.0,
                "Payment Handling Charges VAT": 0.15,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 68.45,
            }
        ]
    )
    statements = TalabatClient._parse_bundle_bytes(bundle)
    assert len(statements) == 1
    stmt = statements[0]
    lines = stmt.lines
    # expect lines for: subtotal, commission, commission_vat, payment_handling,
    # payment_handling_vat, net_payable (zeros are skipped)
    fee_categories = {line.fee_category for line in lines}
    assert "subtotal" in fee_categories
    assert "commission" in fee_categories
    assert "commission_vat" in fee_categories
    assert "payment_handling" in fee_categories
    assert "net_payable" in fee_categories

    for line in lines:
        assert line.statement_id == stmt.statement_id
        assert line.external_order_id == "200001"
        assert line.currency == "AED"
        assert line.line_date == "2026-08-10"


def test_parse_bundle_bytes_two_branches():
    bundle = _make_bundle_bytes(
        rows=[
            {
                "Order Id": 1,
                "Branch Id": "BRA",
                "Date / Time": None,
                "SubTotal": 100.0,
                "Commission VAT Exclu.": 10.0,
                "Commission VAT": 0.5,
                "Payment Handling Charges": 0.0,
                "Payment Handling Charges VAT": 0.0,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 89.5,
            },
            {
                "Order Id": 2,
                "Branch Id": "BRB",
                "Date / Time": None,
                "SubTotal": 200.0,
                "Commission VAT Exclu.": 20.0,
                "Commission VAT": 1.0,
                "Payment Handling Charges": 0.0,
                "Payment Handling Charges VAT": 0.0,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 179.0,
            },
        ]
    )
    statements = TalabatClient._parse_bundle_bytes(bundle)
    assert len(statements) == 2
    ids = {s.statement_id for s in statements}
    assert "detailed-2026-08-01-2026-08-31-BRA" in ids
    assert "detailed-2026-08-01-2026-08-31-BRB" in ids
    stmt_a = next(s for s in statements if s.external_outlet_id == "BRA")
    stmt_b = next(s for s in statements if s.external_outlet_id == "BRB")
    assert stmt_a.gross_sales == Decimal("100.00")
    assert stmt_b.gross_sales == Decimal("200.00")


def test_parse_bundle_bytes_skips_zero_rows():
    bundle = _make_bundle_bytes(
        rows=[
            {
                "Order Id": 999,
                "Branch Id": "BR000",
                "Date / Time": None,
                **{
                    col: 0.0
                    for col in [
                        "SubTotal",
                        "Commission VAT Exclu.",
                        "Commission VAT",
                        "Payment Handling Charges",
                        "Payment Handling Charges VAT",
                        "Promotional Fees",
                        "Sponsored Deal Fees",
                        "Avoidable Wait Time Fee",
                        "Avoidable Wait Time Fee VAT",
                        "Cost Per Order",
                        "GEM Fee",
                        "Loyalty Charges",
                        "Net Payment Per Order",
                    ]
                },
            }
        ]
    )
    statements = TalabatClient._parse_bundle_bytes(bundle)
    # Branch with zero gross and zero net is skipped
    assert statements == []


def test_parse_bundle_bytes_non_order_id_row_skipped():
    """Non-numeric rows (header fragments, totals) are skipped."""
    bundle = _make_bundle_bytes(rows=[])
    # No data rows → no statements
    statements = TalabatClient._parse_bundle_bytes(bundle)
    assert statements == []


def test_parse_bundle_bytes_invalid_zip():
    from app.services.providers.aggregator_base import AggregatorUnavailableError

    with pytest.raises(AggregatorUnavailableError, match="valid zip"):
        TalabatClient._parse_bundle_bytes(b"not a zip file")


def test_parse_bundle_bytes_no_detailed_xlsx():
    """A zip with no Detailed_*.xlsx entries returns empty."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Summary.pdf", b"pdf content")
    statements = TalabatClient._parse_bundle_bytes(buf.getvalue())
    assert statements == []


def test_parse_bundle_bytes_line_date_from_date_string():
    """Date / Time as a plain date string (not datetime) is parsed correctly."""
    bundle = _make_bundle_bytes(
        rows=[
            {
                "Order Id": 300001,
                "Branch Id": "BR_X",
                "Date / Time": "2026-08-15 14:00",
                "SubTotal": 60.0,
                "Commission VAT Exclu.": 6.0,
                "Commission VAT": 0.3,
                "Payment Handling Charges": 0.0,
                "Payment Handling Charges VAT": 0.0,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 53.7,
            }
        ]
    )
    statements = TalabatClient._parse_bundle_bytes(bundle)
    assert len(statements) == 1
    stmt = statements[0]
    line = next((item for item in stmt.lines if item.fee_category == "subtotal"), None)
    assert line is not None
    assert line.line_date == "2026-08-15"


# ── 6. Bundle statement parse (archival deferred) ─────────────────────────────


def _make_two_branch_bundle() -> bytes:
    return _make_bundle_bytes(
        rows=[
            {
                "Order Id": 1,
                "Branch Id": "BRA",
                "Date / Time": None,
                "SubTotal": 100.0,
                "Commission VAT Exclu.": 10.0,
                "Commission VAT": 0.5,
                "Payment Handling Charges": 0.0,
                "Payment Handling Charges VAT": 0.0,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 89.5,
            },
            {
                "Order Id": 2,
                "Branch Id": "BRB",
                "Date / Time": None,
                "SubTotal": 200.0,
                "Commission VAT Exclu.": 20.0,
                "Commission VAT": 1.0,
                "Payment Handling Charges": 0.0,
                "Payment Handling Charges VAT": 0.0,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 179.0,
            },
        ]
    )


_BUNDLE_BYTES = _make_two_branch_bundle()


@pytest.mark.asyncio
async def test_fetch_bundle_statements_parses_without_archival():
    """Bundle xlsx parse works; invoice fields unset until PDF discovery."""
    client = TalabatClient()
    session = MagicMock()

    with (
        patch.object(
            client,
            "_graphql",
            side_effect=AsyncMock(
                return_value={
                    "finances": {
                        "getBulkAdditionalStatementDownloadCounts": {
                            "fileCounts": {"totalFilesCount": 1},
                            "fileLimits": {"directDownloadLimit": 100},
                        }
                    }
                }
            ),
        ),
        patch.object(
            client,
            "_bundle_download_url",
            return_value="https://fake-url/bundle.zip",
        ),
        patch.object(
            client,
            "_download_bundle",
            return_value=_BUNDLE_BYTES,
        ),
    ):
        result = await client._fetch_bundle_statements(
            session,
            accounts=[{"grid": "g1"}],
            from_date=date(2026, 8, 1),
            to_date=date(2026, 8, 31),
        )

    assert len(result) == 2
    for stmt in result:
        assert stmt.invoice_object_key is None
        assert stmt.invoice_content_type is None
        assert stmt.invoice_fetched_at is None
    ids = {s.statement_id for s in result}
    assert "detailed-2026-08-01-2026-08-31-BRA" in ids
    assert "detailed-2026-08-01-2026-08-31-BRB" in ids
    assert any(len(s.lines) > 0 for s in result)


# ── 7. Invoice archival, download auth classification, truncation note ─────────


def _counts_graphql_mock() -> AsyncMock:
    """A `_graphql` stand-in returning a within-limits bulk-count response."""
    return AsyncMock(
        return_value={
            "finances": {
                "getBulkAdditionalStatementDownloadCounts": {
                    "fileCounts": {"totalFilesCount": 1},
                    "fileLimits": {"directDownloadLimit": 100},
                }
            }
        }
    )


@pytest.mark.asyncio
async def test_fetch_bundle_statements_archives_and_sets_invoice_key():
    """A successful bundle download archives the zip and stamps invoice fields."""
    from app.services.aggregators.statement_docs import StoredStatementInvoice

    client = TalabatClient()
    session = MagicMock()

    stored = StoredStatementInvoice(
        object_key=(
            "aggregator-statements/talabat/bundle-2026-08-01-2026-08-31/"
            "additionalStatementsArchive_2026-08-01_to_2026-08-31.zip"
        ),
        content_type="application/zip",
        original_filename="additionalStatementsArchive_2026-08-01_to_2026-08-31.zip",
        fetched_at=datetime(2026, 8, 28, 12, 0),
        size_bytes=len(_BUNDLE_BYTES),
        attachments=None,
    )

    with (
        patch.object(client, "_graphql", side_effect=_counts_graphql_mock()),
        patch.object(
            client, "_bundle_download_url", return_value="https://fake-url/bundle.zip"
        ),
        patch.object(client, "_download_bundle", return_value=_BUNDLE_BYTES),
        patch(
            "app.services.aggregators.statement_docs.store_statement_invoice",
            return_value=stored,
        ) as mock_store,
    ):
        result = await client._fetch_bundle_statements(
            session,
            accounts=[{"grid": "g1"}],
            from_date=date(2026, 8, 1),
            to_date=date(2026, 8, 31),
        )

    # store_statement_invoice called exactly once with the zip bytes.
    mock_store.assert_called_once()
    kwargs = mock_store.call_args.kwargs
    assert kwargs["channel"] == "talabat"
    assert kwargs["content_type"] == "application/zip"
    assert kwargs["body"] == _BUNDLE_BYTES
    assert kwargs["filename"].endswith(".zip")

    assert len(result) == 2
    for stmt in result:
        assert stmt.invoice_object_key == stored.object_key
        assert stmt.invoice_content_type == "application/zip"
        assert stmt.invoice_original_filename == stored.original_filename
        assert stmt.invoice_fetched_at == stored.fetched_at


@pytest.mark.asyncio
async def test_fetch_bundle_statements_unconfigured_r2_keeps_statements():
    """When store_statement_invoice returns None (R2 off), statements survive."""
    client = TalabatClient()
    session = MagicMock()

    with (
        patch.object(client, "_graphql", side_effect=_counts_graphql_mock()),
        patch.object(
            client, "_bundle_download_url", return_value="https://fake-url/bundle.zip"
        ),
        patch.object(client, "_download_bundle", return_value=_BUNDLE_BYTES),
        patch(
            "app.services.aggregators.statement_docs.store_statement_invoice",
            return_value=None,
        ),
    ):
        result = await client._fetch_bundle_statements(
            session,
            accounts=[{"grid": "g1"}],
            from_date=date(2026, 8, 1),
            to_date=date(2026, 8, 31),
        )

    assert len(result) == 2
    for stmt in result:
        assert stmt.invoice_object_key is None
        assert len(stmt.lines) >= 0


class _FakeResponse:
    def __init__(self, status_code: int, *, text: str = "", content: bytes = b""):
        self.status_code = status_code
        self.text = text
        self.content = content


@pytest.mark.asyncio
async def test_download_bundle_auth_failure_raises_auth_error():
    """A 403 on the bundle GET is a dead session → AggregatorAuthError."""
    from app.services.providers.aggregator_base import AggregatorAuthError

    client = TalabatClient()
    session = MagicMock()
    session.cookies = {}
    session.tokens = {}

    with patch.object(
        client, "request_raw", new=AsyncMock(return_value=_FakeResponse(403))
    ):
        with pytest.raises(AggregatorAuthError):
            await client._download_bundle(session, "https://fake-url/bundle.zip")


@pytest.mark.asyncio
async def test_download_bundle_perimeterx_body_raises_auth_error():
    """A 200 whose body is a PerimeterX challenge is also a dead session."""
    from app.services.providers.aggregator_base import AggregatorAuthError

    client = TalabatClient()
    session = MagicMock()
    session.cookies = {}
    session.tokens = {}

    challenge = _FakeResponse(
        200, text="Please enable JS and disable any ad blocker — px-captcha"
    )
    with patch.object(client, "request_raw", new=AsyncMock(return_value=challenge)):
        with pytest.raises(AggregatorAuthError):
            await client._download_bundle(session, "https://fake-url/bundle.zip")


@pytest.mark.asyncio
async def test_download_bundle_server_error_stays_unavailable():
    """A genuine 5xx is transient → AggregatorUnavailableError, not auth."""
    from app.services.providers.aggregator_base import AggregatorUnavailableError

    client = TalabatClient()
    session = MagicMock()
    session.cookies = {}
    session.tokens = {}

    with patch.object(
        client, "request_raw", new=AsyncMock(return_value=_FakeResponse(503))
    ):
        with pytest.raises(AggregatorUnavailableError):
            await client._download_bundle(session, "https://fake-url/bundle.zip")


@pytest.mark.asyncio
async def test_download_csv_auth_failure_raises_auth_error():
    """The sales CSV download flips to AggregatorAuthError on a challenge too."""
    from app.services.providers.aggregator_base import AggregatorAuthError

    client = TalabatClient()
    session = MagicMock()
    session.cookies = {}
    session.tokens = {}

    with patch.object(
        client, "request_raw", new=AsyncMock(return_value=_FakeResponse(401))
    ):
        with pytest.raises(AggregatorAuthError):
            await client._download_csv(session, "https://fake-url/report.csv")


@pytest.mark.asyncio
async def test_fetch_statements_sets_truncation_note_on_bundle_failure():
    """A failed xlsx bundle leaves a truncation_note; metadata statements survive."""
    from app.services.providers.aggregator_base import AggregatorUnavailableError

    client = TalabatClient()
    session = MagicMock()

    metadata_rows = [
        {
            "statementId": "TUAE-02049097",
            "statementDate": "2026-07-31",
            "amountGross": "100.00",
            "currency": "AED",
        }
    ]

    with (
        patch.object(client, "_finance_accounts", return_value=[{"grid": "g1"}]),
        patch.object(
            client, "_paginate_finance", new=AsyncMock(return_value=metadata_rows)
        ),
        patch.object(
            client,
            "_fetch_bundle_statements",
            new=AsyncMock(
                side_effect=AggregatorUnavailableError("bundle download HTTP 503")
            ),
        ),
    ):
        result = await client.fetch_statements(
            session, since=datetime(2026, 7, 1), until=datetime(2026, 7, 31)
        )

    assert result.truncation_note is not None
    assert "xlsx" in result.truncation_note.lower()
    # The metadata statement is still returned — the failure did not drop it.
    assert len(result.statements) == 1
    assert result.statements[0].statement_id == "TUAE-02049097"


@pytest.mark.asyncio
async def test_nightly_finance_pass_asks_for_back_dated_statements():
    """The nightly pass hands over a 1-day window (yesterday). Talabat back-dates
    its statements and payout invoices, so asking only about yesterday found
    "No files available" every night from 2026-09-01 to 2026-10-09 and the
    September statement never arrived. Statements, the bundle and payouts must
    all be asked about the last `_FINANCE_LOOKBACK_DAYS`, ending yesterday."""
    from app.services.providers.talabat_provider import _FINANCE_LOOKBACK_DAYS

    client = TalabatClient()
    session = MagicMock()
    since, until = datetime(2026, 10, 9), datetime(2026, 10, 9, 23, 59)
    expected_from = date(2026, 10, 9) - timedelta(days=_FINANCE_LOOKBACK_DAYS)
    assert expected_from <= date(2026, 9, 1)  # a whole prior month is in reach

    paginate = AsyncMock(return_value=[])
    bundle = AsyncMock(return_value=[])
    with (
        patch.object(client, "_finance_accounts", return_value=[{"grid": "g1"}]),
        patch.object(client, "_paginate_finance", new=paginate),
        patch.object(client, "_fetch_bundle_statements", new=bundle),
        patch.object(
            client,
            "_enrich_statements_with_attachment_lines",
            new=AsyncMock(side_effect=lambda _s, stmts: stmts),
        ),
    ):
        await client.fetch_statements(session, since=since, until=until)
        await client.fetch_payouts(session, since=since, until=until)

    windows = [
        (c.kwargs["from_date"], c.kwargs["to_date"]) for c in paginate.call_args_list
    ]
    windows += [
        (c.kwargs["from_date"], c.kwargs["to_date"]) for c in bundle.call_args_list
    ]
    assert len(windows) == 4  # statements, payout invoices, payouts, bundle
    assert set(windows) == {(expected_from, date(2026, 10, 9))}

    # An explicit range that already reaches further back is not narrowed.
    paginate.reset_mock()
    with (
        patch.object(client, "_finance_accounts", return_value=[{"grid": "g1"}]),
        patch.object(client, "_paginate_finance", new=paginate),
    ):
        await client.fetch_payouts(
            session, since=datetime(2026, 6, 1), until=datetime(2026, 10, 9)
        )
    assert paginate.call_args.kwargs["from_date"] == date(2026, 6, 1)


# ── global entity id from account extras (vs the TB_AE fallback) ───────────────
def _session_with_tokens(tokens: dict):
    session = MagicMock()
    session.tokens = tokens
    return session


def test_global_entity_id_falls_back_to_tb_ae_when_extras_absent():
    """An empty session yields the historical constant — behaviour unchanged."""
    from app.services.providers.talabat_provider import _GLOBAL_ENTITY_ID

    client = TalabatClient()
    assert client._global_entity_id(_session_with_tokens({})) == _GLOBAL_ENTITY_ID
    assert _GLOBAL_ENTITY_ID == "TB_AE"


def test_global_entity_id_reads_from_session_tokens():
    """A populated `global_entity_id` (injected from account extras) wins."""
    client = TalabatClient()
    session = _session_with_tokens({"global_entity_id": "TB_KW"})
    assert client._global_entity_id(session) == "TB_KW"


def test_global_entity_id_ignores_blank_token():
    """A blank/whitespace token is treated as absent, not as an empty entity."""
    from app.services.providers.talabat_provider import _GLOBAL_ENTITY_ID

    client = TalabatClient()
    session = _session_with_tokens({"global_entity_id": "   "})
    assert client._global_entity_id(session) == _GLOBAL_ENTITY_ID


# ── GraphQL auth-error classification (session-death vs transient) ─────────────
_AUTH_ERRORS = [
    {
        "message": "HTTP fetch failed from 'vp-report-builder': 401: Unauthorized",
        "path": [],
        "extensions": {
            "code": "SUBREQUEST_HTTP_ERROR",
            "service": "vp-report-builder",
            "reason": "401: Unauthorized",
            "http": {"status": 401},
        },
    },
    {
        "message": (
            "service 'vp-report-builder' response was malformed: "
            '{"code":"TOKEN_EXPIRED","message":"token expired","state":"ERROR"}'
        ),
        "path": [],
        "extensions": {
            "code": "SUBREQUEST_MALFORMED_RESPONSE",
            "service": "vp-report-builder",
        },
    },
]

_VALIDATION_ERRORS = [
    {"message": "from must be before to", "extensions": {"code": "VALIDATION_ERROR"}}
]


def test_graphql_errors_are_auth_flags_token_expiry_and_401():
    from app.services.providers.talabat_provider import _graphql_errors_are_auth

    assert _graphql_errors_are_auth(_AUTH_ERRORS) is True
    # A genuine application error must not be mistaken for a dead session.
    assert _graphql_errors_are_auth(_VALIDATION_ERRORS) is False
    # A store id that merely contains "401" must not trip the classifier.
    assert _graphql_errors_are_auth([{"message": "store 40123 not found"}]) is False


@pytest.mark.asyncio
async def test_graphql_token_expired_raises_auth_error():
    """A 200 whose errors carry an expired token is a dead session, so the sweep
    re-logs in rather than retrying — AggregatorAuthError, not Unavailable."""
    from app.services.providers.aggregator_base import AggregatorAuthError

    client = TalabatClient()
    session = MagicMock()
    with (
        patch.object(client, "_global_entity_id", return_value="TB_AE"),
        patch.object(client, "_access_token", return_value="stale-token"),
        patch.object(
            client,
            "request_json",
            new=AsyncMock(return_value={"errors": _AUTH_ERRORS}),
        ),
    ):
        with pytest.raises(AggregatorAuthError):
            await client._graphql(
                session,
                endpoint="https://fake/graphql",
                query="query EstimateExportSize {}",
                variables={},
                operation_name="EstimateExportSize",
            )


@pytest.mark.asyncio
async def test_graphql_validation_error_stays_unavailable():
    """A real application error is transient/actionable, not a session death."""
    from app.services.providers.aggregator_base import AggregatorUnavailableError

    client = TalabatClient()
    session = MagicMock()
    with (
        patch.object(client, "_global_entity_id", return_value="TB_AE"),
        patch.object(client, "_access_token", return_value="ok-token"),
        patch.object(
            client,
            "request_json",
            new=AsyncMock(return_value={"errors": _VALIDATION_ERRORS}),
        ),
    ):
        with pytest.raises(AggregatorUnavailableError):
            await client._graphql(
                session,
                endpoint="https://fake/graphql",
                query="query EstimateExportSize {}",
                variables={},
                operation_name="EstimateExportSize",
            )


def test_resolve_download_url_relative_hits_vendor_api():
    """A GraphQL-relative attachment path must not be fetched from the GraphQL host."""
    assert (
        TalabatClient._resolve_download_url("/files/a.xlsx")
        == f"{_VENDOR_API_ORIGIN}/files/a.xlsx"
    )
    assert (
        TalabatClient._resolve_download_url("files/a.xlsx")
        == f"{_VENDOR_API_ORIGIN}/files/a.xlsx"
    )
    assert TalabatClient._resolve_download_url("https://cdn.example/a.xlsx") == (
        "https://cdn.example/a.xlsx"
    )


def test_as_bundle_zip_wraps_lone_xlsx():
    wrapped = TalabatClient._as_bundle_zip(b"not-a-zip")
    assert wrapped[:2] == b"PK"
    already = TalabatClient._as_bundle_zip(b"PK\x03\x04rest")
    assert already.startswith(b"PK")


@pytest.mark.asyncio
async def test_enrich_attaches_attachment_lines_to_existing_statement():
    """Per-statement xlsx lines land on the metadata statement_id (noon-like persist)."""
    from app.services.aggregators.normalized import StandardStatement

    client = TalabatClient()
    bundle = _make_bundle_bytes(
        rows=[
            {
                "Order Id": 200001,
                "Branch Id": "BR001",
                "Date / Time": datetime(2026, 8, 10),
                "SubTotal": 80.0,
                "Commission VAT Exclu.": 8.0,
                "Commission VAT": 0.4,
                "Payment Handling Charges": 3.0,
                "Payment Handling Charges VAT": 0.15,
                "Promotional Fees": 0.0,
                "Sponsored Deal Fees": 0.0,
                "Avoidable Wait Time Fee": 0.0,
                "Avoidable Wait Time Fee VAT": 0.0,
                "Cost Per Order": 0.0,
                "GEM Fee": 0.0,
                "Loyalty Charges": 0.0,
                "Net Payment Per Order": 68.45,
            }
        ]
    )
    path = "TB/2026-09-08/TB_AE/files/additional_statements/Detailed_August.xlsx"
    stmt = StandardStatement(
        statement_id="TUAE-EXISTING",
        lines=[],
        raw=_statement_row("TUAE-EXISTING", "2026-08-31", path),
    )
    signed = "https://vos-streaming-proxy.eu.prd.portal.restaurant/v1/download/x.xlsx"

    async def fake_download(self, session, url):
        assert url == signed  # never the bare path: that 404s
        return bundle

    with (
        patch.object(TalabatClient, "_download_bundle", fake_download),
        patch.object(TalabatClient, "_graphql", _signed_url(signed)),
    ):
        out = await client._enrich_statements_with_attachment_lines(MagicMock(), [stmt])
    assert len(out) == 1
    assert out[0].statement_id == "TUAE-EXISTING"
    assert out[0].lines
    assert all(line.statement_id == "TUAE-EXISTING" for line in out[0].lines)


def _statement_row(statement_id: str, day: str, *paths: str) -> dict:
    """A `ListAdditionalStatements` row as Talabat returns it."""
    return {
        "statementId": statement_id,
        "statementType": "COMMISSION_REVENUE",
        "statementDate": day,
        "globalEntityId": "TB_AE",
        "attachments": [{"path": p, "type": "PDF", "__typename": "X"} for p in paths],
    }


def _signed_url(url: str, calls: list | None = None):
    async def fake_graphql(
        self, session, *, endpoint, query, variables, operation_name
    ):
        if calls is not None:
            calls.append((operation_name, variables))
        return {"finances": {"downloadAdditionalStatements": {"downloadUrl": url}}}

    return fake_graphql


@pytest.mark.asyncio
async def test_statement_attachments_are_exchanged_for_a_signed_url_and_archived():
    """Every tax invoice, credit note and statement of account 404'd: the bare
    storage path was GET from the vendor-api host. The portal exchanges it
    through `RequestStatements` first (TUAE-02161086 → its 92 KB PDF, live
    2026-10-10). The PDFs are then archived as the statement's documents."""
    from app.services.aggregators import statement_docs
    from app.services.aggregators.normalized import StandardStatement

    client = TalabatClient()
    invoice = "TB/2026-10-08/TB_AE/files/additional_statements/TUAE-02161086-a.pdf"
    soa = "TB/2026-10-08/TB_AE/files/additional_statements/SOA_4462911_715778.pdf"
    stmt = StandardStatement(
        statement_id="TUAE-02161086",
        lines=[],
        raw=_statement_row("TUAE-02161086", "2026-09-30", invoice, soa),
    )
    calls: list = []
    stored_args: dict = {}

    async def fake_download(self, session, url):
        return b"%PDF-1.4 " + url.encode()

    def fake_store(**kwargs):
        stored_args.update(kwargs)
        return statement_docs.StoredStatementInvoice(
            object_key="talabat/TUAE-02161086/TUAE-02161086-a.pdf",
            content_type="application/pdf",
            original_filename=kwargs["filename"],
            fetched_at=datetime(2026, 10, 10),
            size_bytes=100,
            attachments=[{"filename": "SOA_4462911_715778.pdf"}],
        )

    with (
        patch.object(TalabatClient, "_download_bundle", fake_download),
        patch.object(TalabatClient, "_graphql", _signed_url("https://signed/x", calls)),
        patch.object(statement_docs, "store_statement_invoice", side_effect=fake_store),
    ):
        (out,) = await client._enrich_statements_with_attachment_lines(
            MagicMock(), [stmt]
        )

    assert [name for name, _ in calls] == ["RequestStatements", "RequestStatements"]
    assert calls[0][1]["params"] == {
        "statements": [
            {"statementId": "TUAE-02161086", "statementType": "COMMISSION_REVENUE"}
        ],
        "attachmentPaths": [invoice],
        "globalEntityId": "TB_AE",
        "statementDateFrom": "2026-09-30",
        "statementDateTo": "2026-09-30",
    }
    assert stored_args["filename"] == "TUAE-02161086-a.pdf"
    assert stored_args["content_type"] == "application/pdf"
    assert [name for name, _, _ in stored_args["extra_files"]] == [
        "SOA_4462911_715778.pdf"
    ]
    assert out.invoice_object_key == "talabat/TUAE-02161086/TUAE-02161086-a.pdf"
    assert out.lines == []


@pytest.mark.asyncio
async def test_detailed_xlsx_is_skipped_when_the_bundle_already_carries_the_orders():
    """The Detailed xlsx attached to a statement is the bundle's per-order data
    under another statement id; parsing both would count every order twice."""
    from app.services.aggregators.normalized import (
        StandardStatement,
        StandardStatementLine,
    )

    client = TalabatClient()
    from_bundle = StandardStatement(
        statement_id="detailed-2026-09-01-2026-09-30-711571",
        lines=[StandardStatementLine(source_key="k", amount=Decimal("1"))],
    )
    detailed = StandardStatement(
        statement_id="Detailed_TUAE-02161086",
        lines=[],
        raw=_statement_row(
            "Detailed_TUAE-02161086",
            "2026-09-30",
            "TB/2026-10-08/TB_AE/files/additional_statements/Detailed_x.xlsx",
        ),
    )
    download = AsyncMock()
    with (
        patch.object(TalabatClient, "_download_bundle", download),
        patch.object(TalabatClient, "_graphql", _signed_url("https://signed/x")),
    ):
        out = await client._enrich_statements_with_attachment_lines(
            MagicMock(), [from_bundle, detailed]
        )
    download.assert_not_called()
    assert out[1].lines == []


@pytest.mark.asyncio
async def test_create_menu_item_posts_captured_add_product_path():
    """Add Product drawer (menuManagementV2, Karama 793319): POST catalogs/products."""
    from app.services.aggregators.session_store import LoadedSession
    from app.services.providers.talabat_provider import _MENU_API

    captured: dict = {}

    async def fake_request(_session, method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["json"] = kwargs.get("json_body")
        return {"commandId": "cmd-1"}

    client = TalabatClient()
    session = LoadedSession(channel="talabat", account_ref="")
    with patch.object(client, "request_json", new=AsyncMock(side_effect=fake_request)):
        out = await client.create_menu_item(
            session,
            "793319",
            name="ZZ Test Slice",
            catalog_id="1334277",
            category_id="20241871",
            category_name="Cookie Melt",
            price=Decimal("35"),
        )
    assert out == {"commandId": "cmd-1"}
    assert captured["method"] == "POST"
    assert captured["url"] == f"{_MENU_API}/vendors/793319/catalogs/products"
    # Shape verified live 2026-09-15: `categories` is an array of id STRINGS,
    # `type` is "PRODUCT", and there is NO `active` key (the create rejects it).
    assert captured["json"] == {
        "name": "ZZ Test Slice",
        "description": "",
        "unitPrice": 35.0,
        "catalogIds": ["1334277"],
        "categories": ["20241871"],
        "type": "PRODUCT",
    }


# ── delete endpoints (verified live removing the Ramadan boxes) ────────────────


@pytest.mark.asyncio
async def test_delete_product_and_category_urls(monkeypatch):
    from app.services.providers.talabat_provider import provider

    calls: list[tuple[str, str]] = []

    async def fake_raw(session, method, url, **kwargs):
        calls.append((method, url))
        return None

    monkeypatch.setattr(provider, "request_raw", fake_raw)
    await provider.delete_product(object(), "V1", "P1")
    await provider.delete_category(object(), "V1", "CAT1", "C9")
    assert calls[0][0] == "DELETE" and calls[0][1].endswith(
        "/vendors/V1/catalogs/products/P1"
    )
    assert calls[1][0] == "DELETE"
    assert calls[1][1].endswith("/vendors/V1/catalogs/CAT1/categories/C9")


# ── 6. order-detail per-line price enrichment ─────────────────────────────────
# The Report Builder CSV omits per-line money, so a multi-item Talabat order lands
# unpriced (every line 0). `_enrich_line_prices` overlays the real prices from the
# `ListOrders` + `GetOrderDetails` GraphQL ops, guarded by a reconciliation.

from types import SimpleNamespace  # noqa: E402

from app.services.aggregators.normalized import (  # noqa: E402
    StandardOrder,
    StandardOrderItem,
)
from app.services.providers import talabat_provider as _tp  # noqa: E402


def _unpriced_multi_item_order(order_id="TB-9001", vendor="793319", n=2):
    """A CSV-shaped multi-item order: names + qty, no per-line money."""
    items = [
        StandardOrderItem(
            source_key=f"{order_id}:{i}",
            item_name=f"Item {i}",
            quantity=Decimal("1"),
            unit_price=None,
            gross_sales=None,
            amount_is_known=False,
        )
        for i in range(1, n + 1)
    ]
    return StandardOrder(
        external_order_id=order_id,
        external_outlet_id=vendor,
        gross_sales=Decimal("115.00"),
        items=items,
    )


def _detail_envelope(order_id, order_value, items, billing=None):
    return {
        "orders": {
            "order": {
                "order": {
                    "orderId": order_id,
                    "orderValue": order_value,
                    "items": items,
                },
                "billing": billing,
            }
        }
    }


def _billing(commission=None, payment_fee=None, marketing=None, net=None, wait=None):
    """A GetOrderDetails.billing block with only the fields a test needs."""
    return {
        "billingStatus": "PAID",
        "estimatedVendorNetRevenue": net,
        "payment": {"paymentFee": payment_fee},
        "expense": {
            "commissionAmountGross": commission,
            "waitTimeFee": {"totalCharge": wait},
            "vendorCancellationFee": {"grossAmount": None},
        },
        "revenue": {"marketingFees": {"total": marketing}},
    }


def _list_envelope(rows, next_token=""):
    return {"orders": {"listOrders": {"nextPageToken": next_token, "orders": rows}}}


def _patch_graphql(monkeypatch, client, *, list_rows, details, billings=None):
    """Route _graphql by operation_name to canned ListOrders / GetOrderDetails."""
    billings = billings or {}

    async def fake_graphql(session, *, endpoint, query, variables, operation_name):
        if operation_name == "ListOrders":
            return _list_envelope(list_rows)
        if operation_name == "GetOrderDetails":
            oid = variables["params"]["orderId"]
            return _detail_envelope(oid, *details[oid], billing=billings.get(oid))
        raise AssertionError(f"unexpected op {operation_name}")

    monkeypatch.setattr(client, "_graphql", fake_graphql)


@pytest.mark.asyncio
async def test_enrich_overlays_real_prices_on_multi_item(monkeypatch):
    client = TalabatClient()
    order = _unpriced_multi_item_order("TB-9001", n=3)
    since = datetime(2026, 9, 19)
    until = datetime(2026, 9, 19)
    detail_items = [
        {
            "id": "a",
            "name": "Nutella Cookie Melt (500 grams)",
            "quantity": 1,
            "unitPrice": 70,
            "options": None,
        },
        {
            "id": "b",
            "name": "Gift Note Card",
            "quantity": 1,
            "unitPrice": 5,
            "options": None,
        },
        {
            "id": "c",
            "name": "Brookie Cookie Melt (250 grams)",
            "quantity": 1,
            "unitPrice": 40,
            "options": None,
        },
    ]
    _patch_graphql(
        monkeypatch,
        client,
        list_rows=[
            {
                "orderId": "TB-9001",
                "vendorId": "793319",
                "placedTimestamp": "2026-09-19T09:12:25Z",
                "subtotal": 115,
            }
        ],
        details={"TB-9001": (115, detail_items)},
    )
    out = await client._enrich_orders(
        SimpleNamespace(tokens=None), [order], since=since, until=until
    )
    (o,) = out
    assert [it.item_name for it in o.items] == [
        "Nutella Cookie Melt (500 grams)",
        "Gift Note Card",
        "Brookie Cookie Melt (250 grams)",
    ]
    assert all(it.amount_is_known for it in o.items)
    assert [it.unit_price for it in o.items] == [
        Decimal("70"),
        Decimal("5"),
        Decimal("40"),
    ]
    assert sum((it.gross_sales for it in o.items), Decimal("0")) == Decimal("115")


@pytest.mark.asyncio
async def test_enrich_box_and_quantity_modifier(monkeypatch):
    client = TalabatClient()
    box = _unpriced_multi_item_order("TB-BOX", n=2)  # forced multi so it enriches
    # Box: price on the parent, contents zero-priced options.
    box_items = [
        {
            "id": "p",
            "name": "Mix Brownies and Cookies Box of 3",
            "quantity": 1,
            "unitPrice": 55,
            "options": [
                {"name": "Ferrero Brownie", "quantity": 1, "unitPrice": 0},
                {"name": "Nutella Cookie", "quantity": 1, "unitPrice": 0},
                {"name": "Brookie", "quantity": 1, "unitPrice": 0},
            ],
        },
        {
            "id": "q",
            "name": "Lindor Brownies",
            "quantity": 1,
            "unitPrice": 0,
            "options": [{"name": "3 Pieces", "quantity": 1, "unitPrice": 60}],
        },
    ]
    box = StandardOrder(
        external_order_id="TB-BOX",
        external_outlet_id="793319",
        gross_sales=Decimal("115.00"),
        items=box.items,
    )
    _patch_graphql(
        monkeypatch,
        client,
        list_rows=[
            {
                "orderId": "TB-BOX",
                "vendorId": "793319",
                "placedTimestamp": "2026-09-17T16:51:14Z",
                "subtotal": 115,
            }
        ],
        details={"TB-BOX": (115, box_items)},
    )
    (o,) = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [box],
        since=datetime(2026, 9, 17),
        until=datetime(2026, 9, 17),
    )
    parent, modline = o.items
    # Box parent line total = 55 (base 55 + options 0).
    assert parent.item_name == "Mix Brownies and Cookies Box of 3"
    assert parent.gross_sales == Decimal("55")
    assert [m.name for m in parent.modifiers] == [
        "Ferrero Brownie",
        "Nutella Cookie",
        "Brookie",
    ]
    # Quantity modifier: price sits on the option -> line total 60.
    assert modline.item_name == "Lindor Brownies"
    assert modline.gross_sales == Decimal("60")
    assert modline.modifiers[0].name == "3 Pieces"
    assert modline.modifiers[0].unit_price == Decimal("60")


@pytest.mark.asyncio
async def test_enrich_reconciliation_mismatch_keeps_csv(monkeypatch):
    client = TalabatClient()
    order = _unpriced_multi_item_order("TB-BAD", n=2)
    # Detail sums to 100, but CSV subtotal is 115 -> reject, keep unpriced CSV.
    bad_items = [
        {"id": "a", "name": "A", "quantity": 1, "unitPrice": 60, "options": None},
        {"id": "b", "name": "B", "quantity": 1, "unitPrice": 40, "options": None},
    ]
    _patch_graphql(
        monkeypatch,
        client,
        list_rows=[
            {
                "orderId": "TB-BAD",
                "vendorId": "793319",
                "placedTimestamp": "2026-09-19T10:00:00Z",
                "subtotal": 115,
            }
        ],
        details={"TB-BAD": (100, bad_items)},
    )
    (o,) = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [order],
        since=datetime(2026, 9, 19),
        until=datetime(2026, 9, 19),
    )
    assert all(not it.amount_is_known for it in o.items)  # untouched
    assert all(it.unit_price is None for it in o.items)


def _priced_single_item_order(order_id="TB-SOLO", vendor="793319"):
    return StandardOrder(
        external_order_id=order_id,
        external_outlet_id=vendor,
        gross_sales=Decimal("40.00"),
        items=[
            StandardOrderItem(
                source_key=f"{order_id}:1",
                item_name="Brookie Cookie Melt (250 grams)",
                quantity=Decimal("1"),
                unit_price=Decimal("40"),
                gross_sales=Decimal("40"),
                amount_is_known=True,
            )
        ],
    )


@pytest.mark.asyncio
async def test_enrich_single_item_unbilled_only_lists(monkeypatch):
    client = TalabatClient()
    # A fully-priced, not-yet-billed single-item order: the cheap ListOrders runs
    # (it is how we learn there are no fees yet), but no GetOrderDetail is fetched
    # and the order is returned untouched.
    priced = _priced_single_item_order()
    ops: list[str] = []

    async def fake_graphql(session, *, endpoint, query, variables, operation_name):
        ops.append(operation_name)
        if operation_name == "ListOrders":
            return _list_envelope(
                [
                    {
                        "orderId": "TB-SOLO",
                        "vendorId": "793319",
                        "placedTimestamp": "2026-09-19T09:00:00Z",
                        "subtotal": 40,
                        "billableStatus": "PENDING",
                        "billing": None,
                    }
                ]
            )
        raise AssertionError(f"should not fetch {operation_name} for an unbilled order")

    monkeypatch.setattr(client, "_graphql", fake_graphql)
    out = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [priced],
        since=datetime(2026, 9, 19),
        until=datetime(2026, 9, 19),
    )
    assert out[0] is priced
    assert ops == ["ListOrders"]


@pytest.mark.asyncio
async def test_enrich_single_item_billed_gets_full_fees(monkeypatch):
    client = TalabatClient()
    # A billed single-item order: fees come from the detail (payment fee + Pro
    # loyalty + net), while its one already-priced line is left untouched.
    priced = _priced_single_item_order()
    _patch_graphql(
        monkeypatch,
        client,
        list_rows=[
            {
                "orderId": "TB-SOLO",
                "vendorId": "793319",
                "placedTimestamp": "2026-09-19T09:00:00Z",
                "subtotal": 40,
                "billableStatus": "BILLABLE",
                "billing": {"commissionAmount": 12.6, "netRevenue": 22.56},
            }
        ],
        details={"TB-SOLO": (40, [])},
        billings={
            "TB-SOLO": _billing(
                commission=12.6, payment_fee=0.84, marketing=4, net=22.56
            )
        },
    )
    (o,) = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [priced],
        since=datetime(2026, 9, 19),
        until=datetime(2026, 9, 19),
    )
    assert o.commission_amount == Decimal("12.6")
    assert o.payment_fee == Decimal("0.84")
    assert o.marketing_fee == Decimal("4")
    assert o.net_payable == Decimal("22.56")
    # The single priced line is preserved verbatim.
    assert [it.item_name for it in o.items] == ["Brookie Cookie Melt (250 grams)"]
    assert o.items[0].gross_sales == Decimal("40")


@pytest.mark.asyncio
async def test_enrich_falls_back_to_list_fees_when_detail_capped(monkeypatch):
    client = TalabatClient()
    # If the detail fan-out is capped, a billed order still lands commission + net
    # from the cheap list overlay (payment fee/marketing are left for the bundle).
    priced = _priced_single_item_order()
    monkeypatch.setattr(_tp, "_MAX_DETAIL_FETCHES", 0)

    async def fake_graphql(session, *, endpoint, query, variables, operation_name):
        if operation_name == "ListOrders":
            return _list_envelope(
                [
                    {
                        "orderId": "TB-SOLO",
                        "vendorId": "793319",
                        "placedTimestamp": "2026-09-19T09:00:00Z",
                        "subtotal": 40,
                        "billableStatus": "BILLABLE",
                        "billing": {"commissionAmount": 12.6, "netRevenue": 26.44},
                    }
                ]
            )
        raise AssertionError("detail must not be fetched once capped")

    monkeypatch.setattr(client, "_graphql", fake_graphql)
    (o,) = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [priced],
        since=datetime(2026, 9, 19),
        until=datetime(2026, 9, 19),
    )
    assert o.commission_amount == Decimal("12.6")
    assert o.net_payable == Decimal("26.44")
    assert o.payment_fee is None


@pytest.mark.asyncio
async def test_enrich_disabled_flag_is_noop(monkeypatch):
    client = TalabatClient()
    order = _unpriced_multi_item_order("TB-OFF", n=2)
    monkeypatch.setattr(_tp.settings, "TALABAT_ORDER_DETAIL_ENRICH", False)

    async def boom(*a, **k):
        raise AssertionError("must not touch the portal when disabled")

    monkeypatch.setattr(client, "_graphql", boom)
    out = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [order],
        since=datetime(2026, 9, 19),
        until=datetime(2026, 9, 19),
    )
    assert out[0] is order


# ── a refund after delivery (a customer dispute) ──────────────────────────────


def _dispute_row(**over):
    """The shape of prod's AGG-20260927-016: delivered at 15:10, cancelled at
    16:47 once Talabat refunded the customer, payout 0."""
    row = {
        "Order ID": "3919199257",
        "Store ID": "728173",
        "Order status": "Cancelled",
        "Subtotal": "70.00",
        "Order Items": "1 Nutella Cookie Melt (500 grams)",
        "Operational Charges": "0.00",
        "Vendor Refunds": "0.00",
        "Amount owed back to Talabat": "0.00",
        "Order received at": "2026-09-27 14:38",
        "Accepted at": "2026-09-27 14:39",
        "Delivered at": "2026-09-27 15:10",
        "Cancelled at": "2026-09-27 16:47",
    }
    row.update(over)
    return row


def test_orders_from_csv_sets_the_event_timestamps():
    """Talabat never set these (0 of 361 orders), so its rungs were dated at the
    placed time and a cancellation after delivery could not be told apart."""
    order = TalabatClient()._orders_from_csv(_csv_from_rows([_dispute_row()]))[0]
    assert order.accepted_at == datetime(2026, 9, 27, 14, 39)
    assert order.delivered_at == datetime(2026, 9, 27, 15, 10)
    assert order.cancelled_at == datetime(2026, 9, 27, 16, 47)


def test_a_full_refund_after_delivery_carries_no_partial_refund():
    # Commission clawed back ("Amount owed back") is not a refund to the customer.
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows([_dispute_row(**{"Amount owed back to Talabat": "22.05"})])
    )[0]
    assert order.refund_amount is None  # full: promote cancels the order


def test_a_partial_refund_after_delivery_is_the_operational_charge():
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows([_dispute_row(**{"Operational Charges": "30.00"})])
    )[0]
    assert order.refund_amount == Decimal("30.00")


def test_a_cancellation_before_delivery_books_no_refund_from_compensation():
    """Cancelled in transit, Talabat paid us 30% as "Vendor Refunds" (payout 33
    on 110). That is money in, not a refund out."""
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows(
            [
                _dispute_row(
                    **{
                        "Subtotal": "110.00",
                        "Vendor Refunds": "33.00",
                        "Delivered at": "",
                    }
                )
            ]
        )
    )[0]
    assert order.refund_amount is None
    assert order.delivered_at is None


def test_net_payable_is_the_signed_estimated_earnings():
    """A refund where the shop still owes the commission: payout 0.00, earnings
    -33.08. The P&L counts a charged cancellation by `net_payable < 0`, so taking
    the payout dropped the commission (AGG-20260913-034)."""
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows(
            [
                _dispute_row(
                    **{
                        "Payment type": "Online",
                        "Commission": "33.08",
                        "Payout Amount": "0.00",
                        "Estimated earnings": "-33.08",
                    }
                )
            ]
        )
    )[0]
    assert order.net_payable == Decimal("-33.08")


def test_net_payable_on_a_cash_order_is_what_the_shop_earned():
    # Cash collected by the rider: Talabat pays nothing out, the shop still earned it.
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows(
            [
                _dispute_row(
                    **{
                        "Order status": "Delivered",
                        "Cancelled at": "",
                        "Payment type": "Cash",
                        "Payout Amount": "0.00",
                        "Estimated earnings": "86.18",
                    }
                )
            ]
        )
    )[0]
    assert order.net_payable == Decimal("86.18")


def _rider_no_pay_row(**over):
    """Prod's 4720839603: cancelled by the rider ("Courier unreachable") before
    pickup, "Is Payable: no", earnings 0.00, payout = vendor refunds = 24.00 (30%
    of 80). Talabat's invoice for that period paid it."""
    row = _dispute_row(
        **{
            "Order ID": "4720839603",
            "Subtotal": "80.00",
            "Delivered at": "",
            "Payment type": "Online",
            "Commission": "0.00",
            "Is Payable": "no",
            "Cancellation owner": "Rider",
            "Vendor refunds": "24.00",
            "Payout amount": "24.00",
            "Estimated earnings": "0.00",
        }
    )
    row.update(over)
    return row


def test_a_rider_cancellation_marked_not_payable_books_the_compensation():
    order = TalabatClient()._orders_from_csv(_csv_from_rows([_rider_no_pay_row()]))[0]
    assert order.net_payable == Decimal("24.00")
    assert order.refund_amount is None


def test_a_vendor_cancellation_keeps_its_signed_clawback_over_the_floored_payout():
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows(
            [
                _rider_no_pay_row(
                    **{
                        "Cancellation owner": "Vendor",
                        "Is Payable": "yes",
                        "Vendor refunds": "0.00",
                        "Payout amount": "0.00",
                        "Estimated earnings": "-24.00",
                    }
                )
            ]
        )
    )[0]
    assert order.net_payable == Decimal("-24.00")


def test_a_delivered_order_never_takes_the_payout_over_zero_earnings():
    # Only a cancellation's compensation is read off the payout.
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows(
            [_rider_no_pay_row(**{"Order status": "Delivered", "Cancelled at": ""})]
        )
    )[0]
    assert order.net_payable == Decimal("0.00")


@pytest.mark.asyncio
async def test_enrich_does_not_zero_a_rider_cancellation_compensation(monkeypatch):
    client = TalabatClient()
    monkeypatch.setattr(_tp, "_MAX_DETAIL_FETCHES", 0)
    (csv_order,) = client._orders_from_csv(_csv_from_rows([_rider_no_pay_row()]))

    async def fake_graphql(session, *, endpoint, query, variables, operation_name):
        if operation_name == "ListOrders":
            return _list_envelope(
                [
                    {
                        "orderId": "4720839603",
                        "vendorId": csv_order.external_outlet_id,
                        "placedTimestamp": "2026-09-27T10:38:00Z",
                        "subtotal": 80,
                        "billableStatus": "BILLABLE",
                        "billing": {"commissionAmount": 0, "netRevenue": 0},
                    }
                ]
            )
        raise AssertionError("detail must not be fetched once capped")

    monkeypatch.setattr(client, "_graphql", fake_graphql)
    (o,) = await client._enrich_orders(
        SimpleNamespace(tokens=None),
        [csv_order],
        since=datetime(2026, 9, 27),
        until=datetime(2026, 9, 27),
    )
    assert o.net_payable == Decimal("24.00")


def test_net_payable_is_unknown_until_billed():
    order = TalabatClient()._orders_from_csv(
        _csv_from_rows([_dispute_row(**{"Estimated earnings": "0.00"})])
    )[0]
    assert order.net_payable is None  # blank "Payment type" = not billed yet


# ── fees reconciled to Talabat's own net ─────────────────────────────────────


def _billed(**overrides):
    from app.services.aggregators.normalized import StandardOrder

    base = dict(
        external_order_id="TB-9001",
        status="Delivered",
        gross_sales=Decimal("70.00"),
        commission_amount=Decimal("22.05"),
        payment_fee=Decimal("1.40"),
        marketing_fee=Decimal("4.00"),
        cancellation_fee=Decimal("0.00"),
        net_payable=Decimal("42.48"),
        raw={},
    )
    base.update(overrides)
    return StandardOrder(**base)


def test_fees_reconciled_to_net_books_the_payment_fee_vat():
    """Prod AGG-20260925-024: 70 − 22.05 − 4 − 1.40 = 42.55, Talabat's net 42.48.
    The 0.07 is the VAT on the 1.40 payment fee."""
    order = TalabatClient._fees_reconciled_to_net(_billed())
    assert order.payment_fee == Decimal("1.47")
    assert order.cancellation_fee == Decimal("0.00")


def test_fees_reconciled_to_net_books_the_wait_time_fee_as_a_penalty():
    """Prod AGG-20260909-050: the 6.30 avoidable wait-time fee has no column."""
    order = TalabatClient._fees_reconciled_to_net(
        _billed(
            gross_sales=Decimal("55.00"),
            commission_amount=Decimal("17.33"),
            payment_fee=Decimal("1.28"),
            marketing_fee=Decimal("0.00"),
            net_payable=Decimal("30.096"),
            raw={"Wait time fee": "6.30"},
        )
    )
    assert order.cancellation_fee == Decimal("6.29")
    assert order.payment_fee == Decimal("1.28")


def test_fees_reconciled_to_net_cash_order_gets_its_handling_fee():
    """Prod AGG-20260910-009: a cash order reports no payment fee, yet its net is
    2.18 short — the invoice's "Cash Handling Charges"."""
    order = TalabatClient._fees_reconciled_to_net(
        _billed(
            gross_sales=Decimal("95.00"),
            commission_amount=Decimal("29.93"),
            payment_fee=Decimal("0.00"),
            marketing_fee=Decimal("0.00"),
            net_payable=Decimal("62.89"),
        )
    )
    assert order.payment_fee == Decimal("2.18")


def test_fees_reconciled_to_net_leaves_rounding_unbilled_and_cancelled_alone():
    rounding = _billed(net_payable=Decimal("42.54"))  # 0.01 gap
    assert TalabatClient._fees_reconciled_to_net(rounding) is rounding
    over = _billed(net_payable=Decimal("43.00"))  # fees above the net
    assert TalabatClient._fees_reconciled_to_net(over) is over
    unbilled = _billed(net_payable=None)
    assert TalabatClient._fees_reconciled_to_net(unbilled) is unbilled
    cancelled = _billed(status="Cancelled", net_payable=Decimal("-22.05"))
    assert TalabatClient._fees_reconciled_to_net(cancelled) is cancelled


def test_fees_reconciled_to_net_nets_a_partial_refund_first():
    """Prod AGG-20260909-017: 140 with 70 refunded ties exactly — nothing booked."""
    order = _billed(
        gross_sales=Decimal("140.00"),
        refund_amount=Decimal("70.00"),
        commission_amount=Decimal("44.10"),
        payment_fee=Decimal("1.47"),
        net_payable=Decimal("20.43"),
    )
    assert TalabatClient._fees_reconciled_to_net(order) is order


@pytest.mark.asyncio
async def test_payout_invoice_carries_its_order_compensation_as_refund_lines():
    """Talabat deducted "Order Compensation" −15.00 from the 12–14 Sep payout
    (invoice 15328592) without naming the order. The invoice breakdown is the
    only place it shows per payout, so it becomes an order-less refund line
    dated at the end of the payout period (live response, 2026-10-10)."""
    from app.models.aggregator import STATEMENT_GRAIN_SUMMARY
    from app.services.aggregators.normalized import StandardStatement

    client = TalabatClient()
    invoice = StandardStatement(
        statement_id="15328592",
        period_start="2026-09-12",
        period_end="2026-09-14",
        net_payable=Decimal("4279.50"),
        currency="AED",
        raw={
            "invoiceId": "15328592",
            "processedDate": "2026-09-17",
            "invoiceAccount": {
                "grid": "",
                "chainId": "666733",
                "billingParentId": "",
                "__typename": "FinanceAccount",
            },
        },
    )
    calls: list = []

    async def fake_graphql(
        self, session, *, endpoint, query, variables, operation_name
    ):
        calls.append((operation_name, variables))
        return {
            "finances": {
                "getInvoiceDetails": {
                    "breakdown": {
                        "customerRefundCharges": {
                            "total": -15,
                            "charges": [
                                {"reason": "Order Compensation", "amount": -15}
                            ],
                        }
                    }
                }
            }
        }

    session = MagicMock()
    with patch.object(TalabatClient, "_graphql", fake_graphql):
        out = await client._with_refund_charges(session, invoice)

    assert calls[0][0] == "getInvoiceDetails"
    params = calls[0][1]["params"]
    assert params["invoiceId"] == "15328592"
    assert params["processedDate"] == "2026-09-17"
    assert params["accounts"] == [
        {"grid": "", "chainId": "666733", "billingParentId": ""}
    ]
    (line,) = out.lines
    assert line.fee_category == "customer_refund"
    assert line.amount == Decimal("-15.00")
    assert line.external_order_id is None
    assert line.grain == STATEMENT_GRAIN_SUMMARY
    assert line.line_date == "2026-09-14"
    assert line.description == "Order Compensation"

    # A payout with no compensation is left as it was.
    async def none_graphql(self, session, **kwargs):
        return {"finances": {"getInvoiceDetails": {"breakdown": {}}}}

    with patch.object(TalabatClient, "_graphql", none_graphql):
        assert (await client._with_refund_charges(session, invoice)).lines == []


def test_orders_from_csv_reads_the_sentence_case_headers_of_october_2026():
    """Talabat re-cased its export on 2026-10-05 ("Order Items" became "Order
    items", "Online Payment Fee" became "Online payment fee", "Is Subscription
    Order" became "Is Pro order"). Read by exact key, Karama's delivered
    AGG-20261007-052 landed with no line and drew no stock. The row below is
    that order's export as stored in prod."""
    client = TalabatClient()
    row = {
        "Order ID": "3942107524",
        "Store ID": "793319",
        "Order status": "Delivered",
        "Subtotal": "100.00",
        "Order items": "1 Brookie Cookie Melt (500 grams)",
        "Payment type": "Online",
        "Commission": "30.00",
        "Online payment fee": "1.47",
        "Marketing fees total": "4.00",
        "Tax amount": "3.57",
        "Tax charge": "0.00",
        "Operational charges": "30.00",
        "Vendor refunds": "0.00",
        "Amount owed back to Talabat": "0.00",
        "Avoidable cancellation fee": "0.00",
        "Estimated earnings": "34.53",
        "Payout amount": "34.53",
        "Is Pro order": "Y",
        "Order received at": "2026-10-07 19:44",
        "Delivered at": "2026-10-07 20:44",
    }
    order = client._orders_from_csv(_csv_from_rows([row]))[0]

    assert [(i.item_name, i.quantity) for i in order.items] == [
        ("Brookie Cookie Melt (500 grams)", Decimal("1"))
    ]
    assert order.payment_fee == Decimal("1.47")
    assert order.marketing_fee == Decimal("4.00")
    assert order.vat_amount == Decimal("3.57")
    assert order.refund_amount == Decimal("30.00")
    assert order.customer_is_member is True
    # The order keeps the export exactly as Talabat headed it.
    assert "Order items" in order.raw and "Order Items" not in order.raw
