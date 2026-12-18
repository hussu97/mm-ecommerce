"""Unit tests for the Deliveroo provider — pure Python, no DB, no httpx.

Coverage areas:
1. `DeliverooClient._invoice_csv`  — returns (text, bytes) or (None, None).
2. `DeliverooClient._statement_lines` — CSV parse produces correct lines.
3. `fetch_statements` — parses lines; invoice archival deferred until PDF discovery.
"""

from __future__ import annotations

import base64
import textwrap
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.aggregators.normalized import StandardOrder
from app.services.aggregators.session_store import LoadedSession
from app.services.aggregators.statement_docs import StoredStatementInvoice
from app.services.providers.deliveroo_provider import (
    DeliverooClient,
    _num,
    _parse_date,
    _remint_attempted,
    _restaurant_records_from_login,
)

# ── helpers ───────────────────────────────────────────────────────────────────


def _org_session() -> LoadedSession:
    """A resolved session carrying org_id — what `_augment_from_db` guarantees
    before any finance call, so the org-scoped URLs resolve without the removed
    hard-coded default."""
    return LoadedSession(
        channel="deliveroo",
        account_ref="",
        cookies={"token": "jwt"},
        tokens={"access_token": "jwt", "org_id": "497912"},
    )


_SAMPLE_CSV = textwrap.dedent("""\
    Invoice Reference,12345
    Period,Aug 2026

    Restaurant Name,Order ID,Delivery Date & Time (UTC),Activity,Note,Order Value (د.إ),Adjustment Net (د.إ),Deliveroo Commission (د.إ),Commission / Adjustment VAT (د.إ),Total Payable
    My Restaurant,ORD-001,2026-08-10 10:00:00,,, 50.00,,  -5.00,  -0.25,  44.75
    My Restaurant,ORD-002,2026-08-11 12:30:00,,, 80.00,,  -8.00,  -0.40,  71.60
""")

_SAMPLE_CSV_BYTES = _SAMPLE_CSV.encode()


def test_build_headers_overwrites_stale_authorization() -> None:
    """A captured Bearer in header_profile must never shadow the fresh session
    token. Regression for the 2026-09-20 outage: a headed relogin snapshotted an
    `authorization` header into the profile; ~47 min later that JWT expired and
    every httpx re-mint kept replaying it, so the data endpoints 401'd for hours
    while `_login` was minting perfectly good tokens."""
    client = DeliverooClient()
    session = LoadedSession(
        channel="deliveroo",
        account_ref="",
        cookies={"token": "FRESH"},
        tokens={"access_token": "FRESH", "org_id": "497912"},
        header_profile={"authorization": "Bearer STALE", "user-agent": "x"},
    )
    headers = client.build_headers(session)
    auth = [v for k, v in headers.items() if k.lower() == "authorization"]
    assert auth == ["Bearer FRESH"]


# ── 1. _num and _parse_date (utilities) ───────────────────────────────────────


def test_num_plain_decimal():
    assert _num("50.00") == Decimal("50.00")


def test_num_negative_parentheses():
    assert _num("(1.23)") == Decimal("-1.23")


def test_num_none():
    assert _num(None) is None


def test_num_blank():
    assert _num("") is None


def test_parse_date_iso():
    assert _parse_date("2026-08-01") is not None


def test_parse_date_deliveroo_label():
    assert _parse_date("Wed 3 Sep 2025") is not None


# ── 2. _statement_lines ───────────────────────────────────────────────────────


def test_statement_lines_basic():
    client = DeliverooClient()
    lines = client._statement_lines("stmt-1", _SAMPLE_CSV)
    fee_categories = {line.fee_category for line in lines}
    assert "gross_sales" in fee_categories
    assert "commission" in fee_categories
    assert "commission_vat" in fee_categories
    assert "net_payable" in fee_categories


def test_statement_lines_order_ids_parsed():
    client = DeliverooClient()
    lines = client._statement_lines("stmt-1", _SAMPLE_CSV)
    order_ids = {line.external_order_id for line in lines if line.external_order_id}
    assert "ORD-001" in order_ids
    assert "ORD-002" in order_ids


def test_statement_lines_amounts_are_decimal():
    client = DeliverooClient()
    lines = client._statement_lines("stmt-1", _SAMPLE_CSV)
    for line in lines:
        assert isinstance(line.amount, Decimal)


def test_statement_lines_sum_an_orders_rows_per_category():
    """7ebbf9a3 on 16 Sep: a cancelled order Deliveroo still paid for is two
    rows — the order value credit and the commission on it. Keying lines per
    row let the second row's payable (−13.02) overwrite the first's (+40.00),
    and the P&L booked a charge on an order that netted +26.98."""
    csv_text = textwrap.dedent("""\
        Orders and related adjustments
        Restaurant Name,Order Number,Delivery Date & Time (UTC),Activity,Order Value (د.إ),Adjustment Net (د.إ),Deliveroo Commission Rate,Deliveroo Commission (د.إ),Commission / Adjustment VAT Rate,Commission / Adjustment VAT (د.إ),Total Payable,Note,Order ID
        MM-Barsha,1,2026-09-16 10:00:00,Cancelled order value,,40.00,,,,,40.00,"",7ebbf9a3
        MM-Barsha,1,2026-09-16 10:00:00,Deliveroo commission on cancelled order,,-12.40,,,5.00,-0.62,-13.02,"",7ebbf9a3
    """)
    lines = DeliverooClient()._statement_lines("80904499", csv_text)
    by_category = {line.fee_category: line.amount for line in lines}
    assert by_category["net_payable"] == Decimal("26.98")
    assert by_category["cancelled_order_value"] == Decimal("40.00")
    assert by_category["deliveroo_commission_on_cancelled_order"] == Decimal("-12.40")
    assert by_category["commission_vat"] == Decimal("-0.62")
    # Still one line per order and category.
    assert len({line.source_key for line in lines}) == len(lines)


# Live Partner Hub invoice shape (prod `79872485.csv`): Order Number is the long
# numeric, Order ID is the last column and equals sales detail `drn_id`.
_LIVE_CSV = textwrap.dedent("""\
    Orders and related adjustments
    Restaurant Name,Order Number,Delivery Date & Time (UTC),Activity,Order Value (د.إ),Adjustment Net (د.إ),Deliveroo Commission Rate,Deliveroo Commission (د.إ),Commission / Adjustment VAT Rate,Commission / Adjustment VAT (د.إ),Total Payable,Note,Order ID
    Melting Moments Cakes-Barsha,51135384652,2026-08-24 10:32:59,Delivery,90.00,,31.00% + 0.00,-27.90,5.00,-1.40,60.70,"",b9fa898d-83f7-44a6-a10a-71fe9f2cdbc5
""")

_SALES_ORDER_ID = "bd627d5f-d304-3a4f-92e4-34f92fbd4304"
_DRN_ID = "b9fa898d-83f7-44a6-a10a-71fe9f2cdbc5"
_SHORT_TICKET = "9170"
_CSV_ORDER_NUMBER = "51135384652"


def test_statement_lines_key_on_csv_order_id_not_order_number():
    """CSV `Order ID` (drn_id) is the line key; the long Order Number, the short
    ticket, and the sales `order_id` UUID are different identifiers."""
    client = DeliverooClient()
    lines = client._statement_lines("79872485", _LIVE_CSV)
    ids = {ln.external_order_id for ln in lines if ln.external_order_id}
    assert ids == {_DRN_ID}
    assert _CSV_ORDER_NUMBER not in ids
    assert _SHORT_TICKET not in ids
    assert _SALES_ORDER_ID not in ids


def test_parse_list_order_does_not_use_drn_id_as_external_id():
    """Sales `order_id` stays the aggregator_order key; drn_id lives on detail."""
    client = DeliverooClient()
    order = client._parse_list_order(
        {
            "order_id": _SALES_ORDER_ID,
            "order_number": _SHORT_TICKET,
            "amount": {"fractional": 7000},
            "status": "cancelled",
        },
        "693360",
    )
    assert order is not None
    assert order.external_order_id == _SALES_ORDER_ID
    assert order.display_ref == _SHORT_TICKET
    merged = client._merge_order_detail(
        order,
        {"id": _SALES_ORDER_ID, "drn_id": _DRN_ID, "order_number": _SHORT_TICKET},
        "693360",
    )
    assert merged.external_order_id == _SALES_ORDER_ID
    assert merged.display_ref == _SHORT_TICKET
    assert (merged.raw or {}).get("detail", {}).get("drn_id") == _DRN_ID


def test_statement_lines_no_header_returns_empty():
    client = DeliverooClient()
    lines = client._statement_lines("stmt-1", "no,header,here\n1,2,3\n")
    assert lines == []


# ── 3. Invoice archival ───────────────────────────────────────────────────────

_MOCK_RESPONSE_OK = MagicMock(
    status_code=200,
    content=_SAMPLE_CSV_BYTES,
    text=_SAMPLE_CSV,
    headers={"content-type": "text/csv"},
)

_MOCK_RESPONSE_403 = MagicMock(
    status_code=403,
    content=b"Forbidden",
    text="Forbidden",
    headers={"content-type": "text/html"},
)


@pytest.mark.asyncio
async def test_invoice_csv_returns_text_and_bytes_on_success():
    """_invoice_csv returns (text, bytes) when the download succeeds."""
    client = DeliverooClient()
    session = MagicMock()

    with patch.object(client, "request_raw", return_value=_MOCK_RESPONSE_OK):
        text, raw = await client._invoice_csv(session, "org1", "inv-1")

    assert text is not None
    assert raw is not None
    assert isinstance(raw, bytes)
    assert "Restaurant Name" in text


@pytest.mark.asyncio
async def test_invoice_csv_returns_none_on_403():
    """_invoice_csv returns (None, None) when the server returns a 403."""
    client = DeliverooClient()
    session = MagicMock()

    with patch.object(client, "request_raw", return_value=_MOCK_RESPONSE_403):
        text, raw = await client._invoice_csv(session, "org1", "inv-err")

    assert text is None
    assert raw is None


@pytest.mark.asyncio
async def test_fetch_statements_parses_lines_without_archival():
    """CSV parse populates statement lines; invoice fields stay unset until PDF wiring."""
    client = DeliverooClient()
    session = _org_session()

    _invoice_meta = {
        "id": "INV-99",
        "period_start": "2026-08-01",
        "period_end": "2026-08-31",
        "payment_due_date": "2026-09-07",
        "total": {"fractional": 4000},
        "currency": "AED",
    }

    with (
        patch.object(client, "_list_invoices", return_value=[_invoice_meta]),
        patch.object(client, "request_raw", return_value=_MOCK_RESPONSE_OK),
    ):
        result = await client.fetch_statements(
            session,
            since=datetime(2026, 8, 1, tzinfo=timezone.utc),
            until=datetime(2026, 8, 31, tzinfo=timezone.utc),
        )

    assert len(result.statements) == 1
    stmt = result.statements[0]
    assert stmt.invoice_object_key is None
    assert stmt.invoice_content_type is None
    assert stmt.invoice_fetched_at is None
    assert len(stmt.lines) > 0


@pytest.mark.asyncio
async def test_fetch_statements_empty_lines_when_csv_unavailable():
    """When the CSV download fails (403), lines stay empty and no archive is attempted."""
    client = DeliverooClient()
    session = _org_session()

    _invoice_meta = {
        "id": "INV-77",
        "period_start": "2026-08-01",
        "period_end": "2026-08-31",
        "total": {"fractional": 0},
        "currency": "AED",
    }

    with (
        patch.object(client, "_list_invoices", return_value=[_invoice_meta]),
        patch.object(client, "request_raw", return_value=_MOCK_RESPONSE_403),
    ):
        result = await client.fetch_statements(
            session,
            since=datetime(2026, 8, 1, tzinfo=timezone.utc),
            until=datetime(2026, 8, 31, tzinfo=timezone.utc),
        )

    assert len(result.statements) == 1
    assert result.statements[0].lines == []
    assert "INV-77" in (result.truncation_note or "")
    assert result.statements[0].invoice_object_key is None


@pytest.mark.asyncio
async def test_fetch_payouts_derives_one_per_invoice():
    """Deliveroo settles each invoice 1:1, so a payout is derived per invoice —
    keyed on the statement id so the statement↔payout back-link can close."""
    client = DeliverooClient()
    session = _org_session()
    _invoice_meta = {
        "id": "INV-99",
        "period_start": "2026-08-01",
        "period_end": "2026-08-31",
        "due_at": "2026-09-07",
        "total": {"fractional": 4000},
        "currency": "AED",
        "reference": "REF-99",
    }
    with patch.object(client, "_list_invoices", return_value=[_invoice_meta]):
        result = await client.fetch_payouts(
            session,
            since=datetime(2026, 8, 1, tzinfo=timezone.utc),
            until=datetime(2026, 8, 31, tzinfo=timezone.utc),
        )
    assert len(result.payouts) == 1
    p = result.payouts[0]
    assert p.transfer_id == "INV-99"  # same id as the statement → links directly
    assert p.statement_id == "INV-99"
    assert p.transfer_amount == Decimal("40.00")
    assert p.transfer_date == "2026-09-07"
    assert p.transfer_status == "derived"
    assert p.payment_reference == "REF-99"


# ── 4. parse_pushed_finance (in-page worker payload) ──────────────────────────

_PUSHED_PAYLOAD = {
    "invoice": {
        "id": "INV-42",
        "period_start": "2026-08-01",
        "period_end": "2026-08-31",
        "payment_due_date": "2026-09-07",
        "total": {"fractional": 4000},
        "currency": "AED",
    },
    "statement_csv": _SAMPLE_CSV,
    "statement_pdf_b64": base64.b64encode(b"%PDF-1.4 fake pdf bytes").decode("ascii"),
}

_STORED = StoredStatementInvoice(
    object_key="invoices/deliveroo/INV-42/INV-42.pdf",
    content_type="application/pdf",
    original_filename="INV-42.pdf",
    fetched_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    size_bytes=23,
    attachments=[{"object_key": "invoices/deliveroo/INV-42/INV-42.csv"}],
)


def test_parse_pushed_finance_builds_statement_with_lines():
    """A pushed invoice payload yields a statement whose CSV lines are parsed."""
    client = DeliverooClient()
    with patch(
        "app.services.providers.deliveroo_provider.store_statement_invoice",
        return_value=_STORED,
    ) as mock_store:
        stmt = client.parse_pushed_finance(_PUSHED_PAYLOAD)

    assert stmt is not None
    assert stmt.statement_id == "INV-42"
    assert stmt.period_start == "2026-08-01"
    assert stmt.period_end == "2026-08-31"
    assert stmt.payment_due_date == "2026-09-07"
    assert stmt.net_payable == Decimal("40.00")  # 4000 fils
    # Lines came off the shared CSV parser.
    fee_categories = {line.fee_category for line in stmt.lines}
    assert {"gross_sales", "commission", "commission_vat", "net_payable"} <= (
        fee_categories
    )
    # PDF archived as primary, CSV alongside as an extra file.
    mock_store.assert_called_once()
    kwargs = mock_store.call_args.kwargs
    assert kwargs["channel"] == "deliveroo"
    assert kwargs["content_type"] == "application/pdf"
    assert kwargs["extra_files"] and kwargs["extra_files"][0][2] == "text/csv"
    assert stmt.invoice_object_key == _STORED.object_key
    assert stmt.invoice_content_type == "application/pdf"
    assert stmt.invoice_fetched_at == _STORED.fetched_at


def test_parse_pushed_finance_without_pdf_archives_csv():
    """When Cloudflare blocked the PDF (null b64), the CSV is archived instead."""
    client = DeliverooClient()
    payload = {**_PUSHED_PAYLOAD, "statement_pdf_b64": None}
    with patch(
        "app.services.providers.deliveroo_provider.store_statement_invoice",
        return_value=_STORED,
    ) as mock_store:
        stmt = client.parse_pushed_finance(payload)

    assert stmt is not None
    assert mock_store.call_args.kwargs["content_type"] == "text/csv"


def test_parse_pushed_finance_no_csv_no_lines():
    """A payload whose CSV was gated (None) parses to a statement with no lines."""
    client = DeliverooClient()
    payload = {
        "invoice": {"id": "INV-9", "total": {"fractional": 0}, "currency": "AED"},
        "statement_csv": None,
        "statement_pdf_b64": None,
    }
    with patch(
        "app.services.providers.deliveroo_provider.store_statement_invoice",
        return_value=None,
    ):
        stmt = client.parse_pushed_finance(payload)

    assert stmt is not None
    assert stmt.statement_id == "INV-9"
    assert stmt.lines == []
    assert stmt.invoice_object_key is None


def test_parse_pushed_finance_no_invoice_returns_none():
    client = DeliverooClient()
    assert client.parse_pushed_finance({"statement_csv": _SAMPLE_CSV}) is None


# ── 5. customer id → pseudonymous name (repeat-customer key) ───────────────────


def _base_order() -> StandardOrder:
    return StandardOrder(external_order_id="ORD-1", external_outlet_id="rest-1")


def test_customer_id_becomes_pseudonymous_name_when_no_real_name():
    """Deliveroo exposes only a numeric consumer id — store it as the name so the
    shop can spot repeat customers even though it can never see who they are."""
    client = DeliverooClient()
    merged = client._merge_order_detail(
        _base_order(), {"customer": {"id": 8760020}}, "rest-1"
    )
    assert merged.customer_name == "Deliveroo customer 8760020"


def test_real_customer_name_wins_over_id():
    client = DeliverooClient()
    merged = client._merge_order_detail(
        _base_order(),
        {"customer": {"id": 8760020, "name": "Aisha"}},
        "rest-1",
    )
    assert merged.customer_name == "Aisha"


def test_no_customer_id_leaves_name_none():
    client = DeliverooClient()
    merged = client._merge_order_detail(_base_order(), {"customer": {}}, "rest-1")
    assert merged.customer_name is None


# ── 6. realistic order detail: items + status history + customer ──────────────

# The per-order detail shape confirmed on prod: `items` with fractional money and
# nested modifier groups, a full `timeline`, a terminal `status`, and a customer
# that is only a numeric consumer id.
_REALISTIC_DETAIL = {
    "order_number": "MM-8842",
    "status": "delivered",
    "short_drn": "DRN-77",
    "rejection_reason": None,
    "customer": {"id": 32419558},
    "timeline": {
        "placed_at": "2026-08-28T08:38:23+04:00",
        "accepted_at": "2026-08-28T08:39:10+04:00",
        "prepare_for": "2026-08-28T09:05:00+04:00",
        "confirmed_at": "2026-08-28T08:40:02+04:00",
        "delivery_picked_up_at": "2026-08-28T08:58:44+04:00",
        "delivered_at": "2026-08-28T09:12:30+04:00",
    },
    "items": [
        {
            "name": "Pistachio Croissant",
            "quantity": 2,
            "category_name": "Viennoiserie",
            "unit_price": {"fractional": 1800},
            "total_price": {"fractional": 3600},
            "modifiers": [
                {
                    "name": "Add-ons",
                    "options": [
                        {"name": "Extra pistachio", "quantity": 1, "price": "5.00"}
                    ],
                }
            ],
        },
        {
            "name": "Flat White",
            "quantity": 1,
            "category_name": "Coffee",
            "unit_price": {"fractional": 2200},
            "total_price": {"fractional": 2200},
        },
    ],
}


def test_merge_detail_parses_item_lines():
    """Items parse: name, quantity, fractional/100 unit + total, and modifiers."""
    client = DeliverooClient()
    merged = client._merge_order_detail(_base_order(), _REALISTIC_DETAIL, "rest-1")

    assert len(merged.items) == 2
    croissant, coffee = merged.items

    assert croissant.item_name == "Pistachio Croissant"
    assert croissant.category_name == "Viennoiserie"
    assert croissant.quantity == Decimal("2")
    assert croissant.unit_price == Decimal("18.00")  # 1800 fils
    assert croissant.gross_sales == Decimal("36.00")  # 3600 fils
    assert croissant.net_sales == Decimal("36.00")
    assert croissant.amount_is_known is True
    # Nested modifier group flattened to its option.
    assert [m.name for m in croissant.modifiers] == ["Extra pistachio"]
    assert croissant.modifiers[0].quantity == Decimal("1")
    assert croissant.modifiers_text  # raw dump retained

    assert coffee.item_name == "Flat White"
    assert coffee.quantity == Decimal("1")
    assert coffee.unit_price == Decimal("22.00")
    assert coffee.modifiers == []


def test_merge_detail_builds_status_events_tz_aware():
    """The timeline becomes an ordered, tz-aware status trace plus the terminal."""
    client = DeliverooClient()
    merged = client._merge_order_detail(_base_order(), _REALISTIC_DETAIL, "rest-1")

    events = merged.status_events
    # placed, accepted, confirmed, prepare_for, picked_up, delivered
    assert [e.status for e in events] == [
        "placed",
        "accepted",
        "confirmed",
        "prepare_for",
        "picked_up",
        "delivered",
    ]
    # Sequence reflects lifecycle order (not chronology of the sparse subset).
    assert [e.sequence for e in events] == [0, 1, 2, 3, 4, 5]
    # Every event is tz-aware (Deliveroo returns +04:00 ISO; kept as-is).
    for event in events:
        assert event.at is not None
        assert event.at.tzinfo is not None
    placed = events[0]
    assert placed.at == datetime(
        2026, 8, 28, 8, 38, 23, tzinfo=timezone(timedelta(hours=4))
    )


def test_merge_detail_omits_absent_timeline_steps():
    """A still-open order emits only the steps it has reached; no terminal event."""
    client = DeliverooClient()
    detail = {
        "status": "confirmed",
        "customer": {"id": 32419558},
        "timeline": {
            "placed_at": "2026-08-28T08:38:23+04:00",
            "accepted_at": "2026-08-28T08:39:10+04:00",
            "confirmed_at": "2026-08-28T08:40:02+04:00",
            # no prepare_for / picked_up / delivered yet
        },
    }
    merged = client._merge_order_detail(_base_order(), detail, "rest-1")
    assert [e.status for e in merged.status_events] == [
        "placed",
        "accepted",
        "confirmed",
    ]


def test_merge_detail_cancelled_terminal_event():
    """A cancelled order still lists items and gets a `cancelled` terminal event."""
    client = DeliverooClient()
    detail = {
        "status": "cancelled",
        "customer": {"id": 999},
        "timeline": {
            "placed_at": "2026-08-28T08:38:23+04:00",
            "cancelled_at": "2026-08-28T08:45:00+04:00",
        },
        "items": [
            {
                "name": "Cancelled Cake",
                "quantity": 1,
                "total_price": {"fractional": 5000},
            }
        ],
    }
    merged = client._merge_order_detail(_base_order(), detail, "rest-1")
    assert len(merged.items) == 1  # items present even on a cancelled order
    assert [e.status for e in merged.status_events] == ["placed", "cancelled"]
    terminal = merged.status_events[-1]
    assert terminal.at == datetime(
        2026, 8, 28, 8, 45, 0, tzinfo=timezone(timedelta(hours=4))
    )


def test_merge_detail_realistic_customer_is_pseudonymous_id():
    """The realistic detail keeps the pseudonymous consumer-id name."""
    client = DeliverooClient()
    merged = client._merge_order_detail(_base_order(), _REALISTIC_DETAIL, "rest-1")
    assert merged.customer_name == "Deliveroo customer 32419558"
    assert merged.customer_phone is None


# ── 7. display_ref = the short order number (GrubOps convergence key) ──────────
def test_parse_list_order_sets_display_ref_to_short_order_number():
    """On a GrubOps branch (Barsha/Sharjah) the Foodics order stores Deliveroo's
    SHORT order number as its external_id; our external_order_id is Deliveroo's
    UUID, which Foodics never sees. Mapping order_number -> display_ref is what
    lets promotion converge onto the GrubOps order instead of filing a standalone
    duplicate (the 29-Aug Barsha +55 discrepancy)."""
    client = DeliverooClient()
    order = client._parse_list_order(
        {
            "order_id": "b6b2c42e-1a1e-317d-b444-cdf70bc5f7f3",
            "order_number": "5254",
            "amount": {"fractional": 5500},
            "status": "delivered",
        },
        "rest-1",
    )
    assert order is not None
    assert order.external_order_id == "b6b2c42e-1a1e-317d-b444-cdf70bc5f7f3"
    assert (
        order.display_ref == "5254"
    )  # the shared key with grubops_order_map.external_id


def test_merge_order_detail_preserves_display_ref():
    """The detail merge rebuilds the order; it must not drop the short-number key."""
    client = DeliverooClient()
    base = StandardOrder(
        external_order_id="uuid-1", external_outlet_id="rest-1", display_ref="5254"
    )
    merged = client._merge_order_detail(base, {"status": "delivered"}, "rest-1")
    assert merged.display_ref == "5254"


@pytest.mark.asyncio
async def test_request_json_remints_once_on_401_then_retries():
    """A marketplace-invalidated JWT still has a future exp, so `_token_is_fresh`
    lets it through and the first data call 401s. Remint via `_login` once (never
    `/api/session/refresh`) and retry; a second 401 must not loop."""
    from app.services.providers.aggregator_base import (
        AggregatorAuthError,
        BaseAggregatorClient,
    )

    client = DeliverooClient()
    session = _org_session()
    client._db = object()
    _remint_attempted.set(False)
    calls = {"n": 0}

    async def fake_super(self, sess, method, url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise AggregatorAuthError("401")
        return {"ok": True}

    async def fake_remint(self, sess):
        sess.tokens = {**dict(sess.tokens or {}), "access_token": "fresh"}
        return sess

    async def boom_refresh(*_a, **_k):
        raise AssertionError("must not call /api/session/refresh")

    with (
        patch.object(BaseAggregatorClient, "request_json", fake_super),
        patch.object(DeliverooClient, "_remint_after_stale_token", fake_remint),
        patch.object(client, "_refresh", boom_refresh),
    ):
        out = await client.request_json(session, "GET", "https://hub/api/orders")
    assert out == {"ok": True}
    assert calls["n"] == 2
    assert session.tokens["access_token"] == "fresh"


@pytest.mark.asyncio
async def test_request_json_does_not_remint_twice():
    from app.services.providers.aggregator_base import (
        AggregatorAuthError,
        BaseAggregatorClient,
    )

    client = DeliverooClient()
    session = _org_session()
    client._db = object()
    _remint_attempted.set(False)
    remints = {"n": 0}

    async def always_401(self, sess, method, url, **kwargs):
        raise AggregatorAuthError("401")

    async def fake_remint(self, sess):
        remints["n"] += 1
        return sess

    with (
        patch.object(BaseAggregatorClient, "request_json", always_401),
        patch.object(DeliverooClient, "_remint_after_stale_token", fake_remint),
    ):
        with pytest.raises(AggregatorAuthError):
            await client.request_json(session, "GET", "https://hub/api/orders")
    assert remints["n"] == 1


def test_restaurant_records_from_login_extracts_drn_and_status():
    # The opening-hours WRITE addresses the drn_id (UUID), not the numeric id, and
    # only persists for an OPEN restaurant — both come off the login/session body.
    body = {
        "restaurant_companies": [
            {
                "restaurants": [
                    {"id": 693359, "drn_id": "uuid-barsha", "status": "OPEN"},
                    {"id": "693361", "drn_id": "uuid-dso", "status": "READY_TO_OPEN"},
                    {"id": "693360", "drn_id": "uuid-majaz", "status": "CLOSED"},
                    {"id": "999", "status": "OPEN"},  # no drn -> dropped
                ]
            }
        ]
    }
    recs = _restaurant_records_from_login(body)
    assert set(recs) == {"693359", "693361", "693360"}
    assert recs["693359"] == {"drn_id": "uuid-barsha", "status": "OPEN"}
    assert recs["693361"]["status"] == "READY_TO_OPEN"
    assert recs["693360"]["drn_id"] == "uuid-majaz"


# ── The 2026-09-06 outage: a write through a session nobody owned ─────────────


def test_the_client_keeps_no_database_session_on_itself():
    """The provider is a module-level singleton, so any `AsyncSession` stashed on it
    outlives the `async with AsyncSessionFactory()` block it came from. The re-mint
    then wrote through that dead handle, opening a transaction in a scope that had
    already exited — nobody left to commit or roll it back. One of those sat open
    for three hours holding a row lock on `aggregator_session`; nine backends queued
    behind it and the API started returning 503."""
    client = DeliverooClient()
    assert not hasattr(client, "_db")
    assert not any(isinstance(v, AsyncSession) for v in vars(client).values()), (
        "no AsyncSession may be stored on the client"
    )


@pytest.mark.asyncio
async def test_remint_commits_on_its_own_session():
    """The minted token must survive the caller: the old one is dead the moment
    Deliveroo issues a replacement, so a caller's rollback would leave every
    following call authenticating with a token that no longer works."""
    client = DeliverooClient()
    _remint_attempted.set(False)
    session = _org_session()
    fresh = _org_session()
    fresh.tokens = {"access_token": "new-token"}
    fresh.cookies = {"token": "new-token"}

    committed: list[str] = []
    used: list[object] = []

    class _FakeSession:
        async def commit(self):
            committed.append("commit")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    fake_db = _FakeSession()

    async def fake_login(self, db, prev):
        used.append(db)
        return fresh

    async def fake_augment(self, db, s):
        used.append(db)
        return s

    with (
        patch(
            "app.services.providers.deliveroo_provider.AsyncSessionFactory",
            lambda: fake_db,
        ),
        patch.object(DeliverooClient, "_login", fake_login),
        patch.object(DeliverooClient, "_augment_from_db", fake_augment),
    ):
        out = await client._remint_after_stale_token(session)

    assert out is session
    assert session.tokens["access_token"] == "new-token"
    # Its own session, and committed — not the caller's, and not left open.
    assert used == [fake_db, fake_db]
    assert committed == ["commit"]


@pytest.mark.asyncio
async def test_remint_commits_even_when_the_augment_returns_nothing():
    """`_login` already minted a real token and wrote it. Discarding that because a
    follow-up lookup came back empty is what leaves the next call 401-ing — the four
    logins in eight seconds in the outage logs."""
    client = DeliverooClient()
    _remint_attempted.set(False)
    committed: list[str] = []

    class _FakeSession:
        async def commit(self):
            committed.append("commit")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_login(self, db, prev):
        return _org_session()

    async def fake_augment(self, db, s):
        return None

    with (
        patch(
            "app.services.providers.deliveroo_provider.AsyncSessionFactory",
            lambda: _FakeSession(),
        ),
        patch.object(DeliverooClient, "_login", fake_login),
        patch.object(DeliverooClient, "_augment_from_db", fake_augment),
    ):
        out = await client._remint_after_stale_token(_org_session())

    assert out is None
    assert committed == ["commit"]


@pytest.mark.asyncio
async def test_remint_runs_at_most_once_per_sweep():
    client = DeliverooClient()
    _remint_attempted.set(True)
    assert await client._remint_after_stale_token(_org_session()) is None


# ── the underlying failure: a minted token that never reached the database ────


@pytest.mark.asyncio
async def test_login_persists_the_token_on_its_own_committed_session():
    """Deliveroo's old token is dead the moment it mints a replacement, so the write
    has to survive whatever the caller does. It did not: `_session_for` runs
    `prepare_session`, which for this channel performs a real login, and every path
    that then declined the session threw the token away — `_sweep_channel` rolled
    back before the reauth wait, the poll loop and the coverage backfill never
    committed. So Deliveroo authenticated over and over while the database kept the
    dead token and every following call 401'd."""
    client = DeliverooClient()
    caller_db = MagicMock()  # the caller's session — must NOT be written through
    committed: list[str] = []
    upserts: list[dict] = []

    class _FakeSession:
        async def commit(self):
            committed.append("commit")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    own_db = _FakeSession()

    async def fake_upsert(db, **kwargs):
        assert db is own_db, "the token must not be written on the caller's session"
        upserts.append(kwargs)

    async def fake_load(db, channel, *a, **k):
        return _org_session()

    import app.services.aggregators.session_store as ss

    with (
        patch(
            "app.services.providers.deliveroo_provider.AsyncSessionFactory",
            lambda: own_db,
        ),
        patch.object(ss, "upsert_bootstrap", fake_upsert),
        patch.object(ss, "load", fake_load),
    ):
        out = await client._persist_minted(
            cookies={"token": "jwt-new"},
            tokens={"access_token": "jwt-new"},
            header_profile={},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=45),
        )

    assert out is not None
    assert len(upserts) == 1
    assert upserts[0]["tokens"]["access_token"] == "jwt-new"
    # Committed before anyone can roll it back.
    assert committed == ["commit"]
    caller_db.assert_not_called()


def test_every_login_path_persists_through_the_one_helper():
    """`_login` and `_refresh` are the only places a token is minted, and both must
    go through `_persist_minted` — a direct `upsert_bootstrap` on a caller's session
    would reintroduce the write-loss."""
    import inspect

    import app.services.providers.deliveroo_provider as dp

    for name in ("_login", "_refresh"):
        src = inspect.getsource(getattr(dp.DeliverooClient, name))
        assert "_persist_minted" in src, f"{name} must persist via _persist_minted"
        assert "upsert_bootstrap" not in src, (
            f"{name} must not write the session itself"
        )


@pytest.mark.asyncio
async def test_post_login_impersonates_and_carries_cf_clearance():
    """The credential mint must replay over the SAME impersonating transport the
    data calls use, carrying the prior session's Cloudflare cookies. A plain
    `httpx` POST with no `cf_clearance` is what Cloudflare intermittently 403'd —
    which left the server-side re-mint unable to self-heal and made the headed
    worker the only recovery, so every hours sweep that raced ahead of its heal
    recorded a "deliveroo returned 401" failure."""
    from types import SimpleNamespace

    import app.services.providers.deliveroo_provider as dp

    client = DeliverooClient()
    prev = LoadedSession(
        channel="deliveroo",
        account_ref="",
        cookies={"token": "old-jwt", "cf_clearance": "CFTOKEN"},
        tokens={"access_token": "old-jwt"},
    )
    captured: dict = {}

    async def fake_curl(
        self, method, url, headers, params, json_body, data, *, files=None, timeout=None
    ):
        captured.update(method=method, url=url, headers=headers, json_body=json_body)
        return SimpleNamespace(status_code=200, json=lambda: {})

    def _boom(*a, **k):  # httpx must NOT be reached on the impersonation path
        raise AssertionError("credential mint fell back to plain httpx")

    with (
        patch.object(dp, "_HAS_CURL_CFFI", True),
        patch.object(dp.DeliverooClient, "_curl_request", fake_curl),
        patch.object(dp.httpx, "AsyncClient", _boom),
    ):
        resp = await client._post_login(prev, {"email": "a@b.com", "password": "pw"})

    assert resp.status_code == 200
    assert captured["method"] == "POST"
    assert captured["url"].endswith("/api/session")
    assert captured["json_body"] == {"email": "a@b.com", "password": "pw"}
    # The prior session's anti-bot cookies ride along so Cloudflare clears the mint.
    assert "cf_clearance=CFTOKEN" in captured["headers"]["Cookie"]


# ── self-serve upsert (catalog-sync writer) ────────────────────────────────────
# Pure transformation tests: `selfserve_patch_draft`/`publish` are stubbed, so
# these assert the read-modify-write on the draft dict without any network.


def _draft_with(items, categories=None):
    # `updated_at` is deliveroo's real concurrency token (a nanosecond string); the
    # PATCH body sends it back as `last_updated_at`.
    return {
        "drn_id": "draft-1",
        "org_drn_id": "org-1",
        "name": "Melting Moments",
        "updated_at": "1789480054965248000",
        "menu": {"items": list(items), "categories": list(categories or [])},
    }


@pytest.mark.asyncio
async def test_selfserve_upsert_updates_existing_item_and_infers_minor_units():
    client = DeliverooClient()
    session = _org_session()
    # Existing price 4000 minor units == AED 40.00; MM price is 70.00.
    draft = _draft_with(
        [
            {
                "id": "itm-1",
                "plu": "FG0133",
                "name": {"en": "Lotus 250g", "ar": "لوتس"},
                "price_info": {"price": 4000},
            }
        ]
    )
    captured = {}

    async def fake_patch(self, sess, draft_id, body):
        captured["draft_id"] = draft_id
        captured["body"] = body
        return {}

    with patch.object(DeliverooClient, "selfserve_patch_draft", fake_patch):
        result = await client.selfserve_upsert_item(
            session,
            draft=draft,
            name_en="Lotus 250g",
            name_ar="لوتس ٢٥٠",
            description_en="Warm cookie",
            description_ar="كوكي",
            price=Decimal("70.00"),
            plu="FG0133",
        )

    assert result["action"] == "update"
    assert result["item_id"] == "itm-1"
    assert result["published"] is False
    assert "minor" in result["price"]
    item = captured["body"]["menu"]["items"][0]
    assert item["price_info"]["price"] == 7000  # 70.00 in minor units
    assert item["description"] == {"en": "Warm cookie", "ar": "كوكي"}
    assert item["name"]["ar"] == "لوتس ٢٥٠"
    # whole-draft PATCH sends the GET's `updated_at` back as `last_updated_at`
    assert captured["body"]["last_updated_at"] == "1789480054965248000"
    assert captured["body"]["name"] == "Melting Moments"


@pytest.mark.asyncio
async def test_selfserve_upsert_creates_and_links_new_item_via_item_ids():
    client = DeliverooClient()
    session = _org_session()
    draft = _draft_with(
        items=[],
        categories=[{"id": "cat-1", "name": "Cookie Melt", "item_ids": []}],
    )

    async def fake_patch(self, sess, draft_id, body):
        return {}

    with patch.object(DeliverooClient, "selfserve_patch_draft", fake_patch):
        result = await client.selfserve_upsert_item(
            session,
            draft=draft,
            name_en="Lotus 500g",
            name_ar="لوتس",
            price=Decimal("70.00"),
            plu="FG0134",
            category_name="Cookie Melt",
        )

    assert result["action"] == "create"
    # new item appended and linked into the matching category
    new_item = draft["menu"]["items"][0]
    assert new_item["plu"] == "FG0134"
    assert result["category"] == "linked (item_ids)"
    assert draft["menu"]["categories"][0]["item_ids"] == [result["item_id"]]
    # price scale unknown on a brand-new item → left for the reviewer, never guessed
    assert result["price"].startswith("skipped")
    # new item carries deliveroo's required schema, and a short base36 id (not a UUID)
    assert new_item["type"] == "ITEM"
    assert new_item["product_type"] == "FRESH_FOOD"
    assert new_item["price_info"] == {"price": 0, "overrides": [], "fees": []}
    assert "-" not in new_item["id"] and len(new_item["id"]) <= 11


@pytest.mark.asyncio
async def test_selfserve_upsert_publishes_when_asked():
    client = DeliverooClient()
    session = _org_session()
    draft = _draft_with([{"id": "itm-1", "plu": "FG0133", "name": {"en": "Lotus"}}])
    published = {}

    async def fake_patch(self, sess, draft_id, body):
        return {}

    async def fake_publish(self, sess, draft_id):
        published["id"] = draft_id
        return SimpleNamespace(status_code=200)

    from types import SimpleNamespace

    with (
        patch.object(DeliverooClient, "selfserve_patch_draft", fake_patch),
        patch.object(DeliverooClient, "selfserve_publish_draft", fake_publish),
    ):
        result = await client.selfserve_upsert_item(
            session, draft=draft, name_en="Lotus", plu="FG0133", publish=True
        )

    assert result["published"] is True
    assert published["id"] == "draft-1"


@pytest.mark.asyncio
async def test_selfserve_upsert_creates_a_missing_category_holding_the_item():
    """A product in a marketplace category the draft does not have yet (the
    Christmas box, 2026-12-15) gets the category, in the draft's own shape —
    it used to land in no category with only a warning."""
    client = DeliverooClient()
    draft = _draft_with(
        [
            {
                "id": "itm-1",
                "plu": "FG0153",
                "name": {"en": "Christmas Dessert Box"},
                "price_info": {"price": 11000},
            }
        ],
        categories=[
            {"id": "c1", "name": {"en": "Mix Boxes"}, "description": {}, "item_ids": []}
        ],
    )
    captured = {}

    async def fake_patch(self, sess, draft_id, body):
        captured["body"] = body
        return {}

    with patch.object(DeliverooClient, "selfserve_patch_draft", fake_patch):
        result = await client.selfserve_upsert_item(
            _org_session(),
            draft=draft,
            name_en="Christmas Dessert Box",
            price=Decimal("110.00"),
            plu="FG0153",
            category_name="Christmas",
            category_name_ar="عيد الميلاد",
        )

    assert result["category"] == "created category 'Christmas'"
    cats = captured["body"]["menu"]["categories"]
    new = next(c for c in cats if c["name"]["en"] == "Christmas")
    assert new["name"]["ar"] == "عيد الميلاد" and new["item_ids"] == ["itm-1"]
    assert cats[0]["item_ids"] == []  # Mix Boxes untouched


def _size_groups(*sold_out: str):
    return [
        {
            "name": "Your Choice of Size",
            "name_ar": "اختيارك للحجم",
            "min": 1,
            "max": 1,
            "options": [
                {"name": n, "name_ar": n, "price": p, "sold_out": n in sold_out}
                for n, p in (("Small", "45"), ("Large", "75"))
            ],
        }
    ]


async def _upsert_sized(draft, groups):
    async def fake_patch(self, sess, draft_id, body):
        return {}

    with patch.object(DeliverooClient, "selfserve_patch_draft", fake_patch):
        return await DeliverooClient().selfserve_upsert_item(
            _org_session(),
            draft=draft,
            name_en="Lotus Cookie Melt",
            price=Decimal("0"),
            plu="FG0151",
            category_name="Christmas",
            modifier_groups=groups,
            new_item_price_minor=True,
        )


@pytest.mark.asyncio
async def test_selfserve_upsert_new_sized_item_with_every_size_out_is_not_created():
    """FG0151, 2026-12-17: every size out at DSO made a price-0 item with no
    group, linked into its category — AED 0 once published."""
    draft = _draft_with(
        [], categories=[{"id": "c1", "name": {"en": "Christmas"}, "item_ids": []}]
    )
    draft["menu"]["modifiers"] = []
    result = await _upsert_sized(draft, _size_groups("Small", "Large"))
    assert result["sellable"] is False
    assert "Your Choice of Size" in result["unsellable_reason"]
    assert result["action"].startswith("skipped")
    assert result["category"].startswith("not linked")
    menu = draft["menu"]
    assert all(i.get("type") != "ITEM" for i in menu["items"])
    assert menu["categories"][0]["item_ids"] == []
    assert menu["modifiers"] == []


@pytest.mark.asyncio
async def test_selfserve_upsert_existing_sized_item_unlinked_then_relinked():
    draft = _draft_with(
        [], categories=[{"id": "c1", "name": {"en": "Christmas"}, "item_ids": []}]
    )
    draft["menu"]["modifiers"] = []
    first = await _upsert_sized(draft, _size_groups())
    assert first["sellable"] is True and first["category"] == "linked (item_ids)"
    item_id = first["item_id"]

    out = await _upsert_sized(draft, _size_groups("Small", "Large"))
    assert out["sellable"] is False and out["action"] == "update"
    assert out["category"].startswith("unlinked")
    assert draft["menu"]["categories"][0]["item_ids"] == []
    item = next(i for i in draft["menu"]["items"] if i["id"] == item_id)
    assert item["modifier_ids"] == []  # no required group left with zero options
    assert draft["menu"]["modifiers"] == []

    back = await _upsert_sized(draft, _size_groups("Small"))
    assert back["sellable"] is True
    assert back["category"] == "linked (item_ids)"
    assert draft["menu"]["categories"][0]["item_ids"] == [item_id]
    mod = draft["menu"]["modifiers"][0]
    choices = {c["id"]: c["name"]["en"] for c in draft["menu"]["items"]}
    assert [choices[i] for i in mod["item_ids"]] == ["Large"]


# ── Live item availability (webrom) ──────────────────────────────────────────


class _Resp:
    def __init__(self, status: int, body=None):
        self.status_code = status
        self._body = body
        self.content = b"x" if body is not None else b""
        self.text = str(body)

    def json(self):
        return self._body


async def test_webrom_logon_asks_by_drn_and_refuses_a_token_for_another_outlet():
    import json as _json
    from unittest.mock import AsyncMock

    from app.services.providers import aggregator_base
    from app.services.providers.aggregator_base import AggregatorUnavailableError
    from app.services.providers.deliveroo_provider import DeliverooClient

    client = DeliverooClient()
    client.restaurant_drn = AsyncMock(return_value="drn-dso")
    client.request_json = AsyncMock(return_value={"pass": "p1"})
    raw = AsyncMock(
        return_value=_Resp(
            200, {"restaurant_id": 693361, "token": "t", "restaurant_drn_id": "drn-dso"}
        )
    )
    with patch.object(aggregator_base.BaseAggregatorClient, "request_raw", raw):
        assert await client.webrom_logon("s", "693361") == ("693361", "drn-dso", "t")
        assert client.request_json.await_args.kwargs["json_body"] == {
            "restaurant_id": "drn-dso"
        }
        assert _json.loads(raw.await_args.kwargs["data"]) == {"pass": "p1"}
        with pytest.raises(AggregatorUnavailableError):
            await client.webrom_logon("s", "693360")


async def test_webrom_put_sends_full_sets_and_raises_on_an_error_status():
    import json as _json
    from unittest.mock import AsyncMock

    from app.services.providers import aggregator_base
    from app.services.providers.aggregator_base import AggregatorUnavailableError
    from app.services.providers.deliveroo_provider import DeliverooClient

    client = DeliverooClient()
    raw = AsyncMock(return_value=_Resp(204))
    with patch.object(aggregator_base.BaseAggregatorClient, "request_raw", raw):
        await client.webrom_set_unavailable(
            "s", "693361", "tok", unavailable=["1"], not_offered=["2", "3"]
        )
        method, url = raw.await_args.args[1], raw.await_args.args[2]
        headers = raw.await_args.kwargs["headers"]
        assert method == "PUT" and url.endswith("/rom/693361/unavailable_items")
        assert headers["x-session-auth"] == "693361:tok"
        assert headers["X-Roo-Restaurant-Manager-Client"] == "web-rom"
        assert _json.loads(raw.await_args.kwargs["data"]) == {
            "menu_items": ["1"],
            "not_offered_items": ["2", "3"],
        }
        raw.return_value = _Resp(429, {"error": "slow down"})
        with pytest.raises(AggregatorUnavailableError):
            await client.webrom_set_unavailable(
                "s", "693361", "tok", unavailable=[], not_offered=[]
            )
