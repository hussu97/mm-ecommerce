"""Talabat, as its partner portal's two GraphQLs answer.

The hardest of the five, on two counts. First, it is two APIs, not one: orders
live behind a supergraph, finance behind a separate gateway, and the two speak
different request envelopes.

- Sales: `POST https://vm-supergraph.eu.prd.portal.restaurant/graphql`. There is
  no "give me the orders" query — Talabat only exports orders as an async CSV
  job. So a pull is three GraphQL calls (`EstimateExportSize` → `RequestExport`
  → poll `ListExports` until the export completes and carries a `downloadUrl`),
  then an authenticated GET of that CSV, which is parsed into orders and their
  line items. This mirrors the browser's Report Builder flow exactly; the only
  thing the browser did that this cannot is *discover* the store ids by scraping
  the page, so those are read from the session (see `_order_account_ids`).
- Finance: `POST https://vagw-api.eu.prd.portal.restaurant/query`. Payouts
  (`ListPayouts`) and settlement metadata (`ListAdditionalStatements`) are real
  paginated queries, so finance is a straight map. The `accounts` descriptors
  these queries key on were captured off the network by the bootstrap and are
  read back from the session (see `_finance_accounts`).

Second, the bot wall. Talabat fronts everything with PerimeterX, which
fingerprints the TLS ClientHello, so `uses_tls_impersonation` is set and, where
`curl_cffi` is installed, the base sends a Chrome ClientHello. PerimeterX also
answers a flagged request not only with a 403 but sometimes a 200 whose body is
a "press & hold" / captcha challenge, so `_is_auth_failure` is overridden to
read the body as well as the status — a challenge is a dead session, not data.

Auth is a bearer `accessToken`. In the browser it is read from the `accessToken`
cookie first and localStorage second; here it is read from the session's cookies
first and its tokens second (`_access_token`), and sent as `Authorization:
Bearer …` on every call plus an `x-global-entity-id: tb_ae` header. Entity
defaults to `TB_AE` (Talabat UAE) but is read off the session
(`tokens["global_entity_id"]`, injected from `aggregator_account.extras` by
`session_store.enrich_session`) so a non-UAE entity needs no code change.

Money is taken verbatim and left null where a column is absent (None is
"unknown", not zero — a blank commission cell is not a free order), every order
keeps its `raw`, and a window the portal could not export in full sets a
`truncation_note` rather than implying it covered everything.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from openpyxl import load_workbook
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.money import money
from app.models.aggregator import (
    CHANNEL_TALABAT,
    GRAIN_LINE,
    STATEMENT_GRAIN_ORDER,
    STATEMENT_GRAIN_SUMMARY,
)
from app.services.aggregators.normalized import (
    PayoutsResult,
    SalesResult,
    StandardModifier,
    StandardOrder,
    StandardOrderItem,
    StandardPayout,
    StandardStatement,
    StandardStatementLine,
    StandardStatusEvent,
    StatementsResult,
)
from app.services.aggregators.session_store import LoadedSession
from app.services.providers._agg_parse import first_present as _first
from app.services.providers._agg_parse import parse_money as _money
from app.services.providers.aggregator_base import (
    AggregatorAuthError,
    AggregatorUnavailableError,
    BaseAggregatorClient,
)

logger = logging.getLogger(__name__)

# ── Endpoints and entity ──────────────────────────────────────────────────────
_ORDERS_GRAPHQL = "https://vm-supergraph.eu.prd.portal.restaurant/graphql"
_FINANCE_GRAPHQL = "https://vagw-api.eu.prd.portal.restaurant/query"
#: The default Talabat global entity (UAE). The live value is read off the
#: session (`tokens["global_entity_id"]`, populated from `aggregator_account`
#: `.extras` by `session_store.enrich_session`); this is only the fallback when
#: the account carries none, so behaviour is unchanged until an operator sets it.
_GLOBAL_ENTITY_ID = "TB_AE"

# ── Report Builder export constants (orders) ──────────────────────────────────
_EXPORT_TYPE_ORDERS = "EXPORT_TYPE_ORDERS_LIST"
_EXPORT_ACCOUNT_TYPE_VENDOR = "EXPORT_ACCOUNT_TYPE_VENDOR"
_DELIVERY_METHOD_DIRECT = "DELIVERY_METHOD_DIRECT"
_EXPORT_FORMAT_CSV = "CSV"
_EXPORT_STATUS_COMPLETED = "EXPORT_STATUS_COMPLETED"
_EXPORT_STATUS_TERMINAL_BAD = {
    "EXPORT_STATUS_FAILED",
    "EXPORT_STATUS_CANCELLED",
    "EXPORT_STATUS_EXPIRED",
}
_EXPORT_POLL_TIMEOUT_SECONDS = 180
_EXPORT_POLL_INTERVAL_SECONDS = 5
#: Year-long order exports can be several MB; the default 20s aggregator timeout
#: is too tight once PerimeterX has let the download start.
_CSV_DOWNLOAD_TIMEOUT_SECONDS = 120.0

# ── Finance pagination ────────────────────────────────────────────────────────
_FINANCE_PAGE_SIZE = 100
#: Hard ceiling so a stable `nextPageToken` (an API bug, or a session that has
#: quietly expired into a redirect) cannot spin the loop forever against a live
#: portal — ported verbatim from the Playwright scraper's guard.
_MAX_FINANCE_PAGES = 500

# ── GraphQL documents (ported verbatim from the Playwright exporter) ───────────
_ESTIMATE_EXPORT_SIZE_QUERY = """
query EstimateExportSize($input: EstimateExportSizeReq!) {
  estimateExportSize(input: $input) {
    withinLimits
    estimatedFileCount
    estimatedRowCount
    __typename
  }
}
""".strip()

_REQUEST_EXPORT_MUTATION = """
mutation RequestExport($input: RequestExportReq!) {
  requestExport(input: $input) {
    exportId
    status
    __typename
  }
}
""".strip()

_LIST_EXPORTS_QUERY = """
query ListExports($input: ListExportsReq!) {
  listExports(input: $input) {
    exports {
      exportId
      name
      exportType
      status
      requestedAt
      startedAt
      expiresAt
      downloadUrl
      columns {
        paths
        __typename
      }
      filters {
        from
        to
        accountIds
        accountType
        __typename
      }
      __typename
    }
    nextPageToken
    prevPageToken
    __typename
  }
}
""".strip()

# ── Order list + detail (per-order fees + per-line prices the CSV omits) ───────
# The Report Builder CSV (the sales-sweep source) is missing two things the
# marketplace's own order list carries. (1) FEES: the CSV ships the fee columns
# (`Commission`, `Online Payment Fee`, `Payout Amount`, …) but leaves them 0.00 —
# the export is generated before the order is billed, so every historical order
# lands with zero fees. `ListOrders.billing` answers the real `commissionAmount`
# (the 30% cut) and `netRevenue` (the vendor's estimated earnings) the DAY AFTER,
# inside our rolling window. (2) PER-LINE MONEY: the CSV has only the order
# `Subtotal`, so a MULTI-item order lands `amount_is_known=False` — recovered from
# `GetOrderDetails`. `ListOrders` also gives the EXACT `placedTimestamp` (to the
# second) that `GetOrderDetails` keys on; the CSV's minute precision is not enough.
# Both ops are on the SAME `_FINANCE_GRAPHQL` host/session as the finance queries.
# Captured live from the partner-app bundle 2026-09-22.
_LIST_ORDERS_QUERY = """
query ListOrders($params: ListOrdersReq!) {
  orders {
    listOrders(input: $params) {
      nextPageToken
      orders {
        orderId
        vendorId
        placedTimestamp
        subtotal
        billableStatus
        billing {
          commissionAmount
          netRevenue
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}
""".strip()

#: `GetOrderDetails` is the only source of the FULL per-order fee split: the CSV
#: ships zeros and `ListOrders` gives only commission + the vendor's net, not the
#: components. `billing` here itemises every fee Talabat takes — the card
#: `payment.paymentFee`, the Talabat-Pro/loyalty `revenue.marketingFees.total`
#: (a flat 4 AED on a Pro order), an avoidable `expense.waitTimeFee.totalCharge`,
#: a `expense.vendorCancellationFee` — alongside the commission and
#: `estimatedVendorNetRevenue` (== `ListOrders.netRevenue`). Populated the day
#: after the order (`billingStatus` leaves `NOT_PAID`), inside our rolling window.
_GET_ORDER_DETAILS_QUERY = """
query GetOrderDetails($params: OrderReq!) {
  orders {
    order(input: $params) {
      order {
        orderId
        orderValue
        items {
          id: productId
          name
          quantity
          unitPrice
          options {
            name
            quantity
            unitPrice
            __typename
          }
          __typename
        }
        __typename
      }
      billing {
        billingStatus
        estimatedVendorNetRevenue
        payment {
          paymentFee
          __typename
        }
        expense {
          commissionAmountGross
          waitTimeFee {
            totalCharge
            __typename
          }
          vendorCancellationFee {
            grossAmount
            __typename
          }
          __typename
        }
        revenue {
          marketingFees {
            total
            __typename
          }
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}
""".strip()

#: Order-detail enrichment paging + safety caps.
_LIST_ORDERS_PAGE_SIZE = 50
_MAX_LIST_ORDERS_PAGES = 40
#: Never fan out more than this many per-order detail calls in one sweep — a
#: guard against an unexpectedly large billed/unpriced-order set hammering the
#: portal. A month backfill runs day-by-day (each day well under this).
_MAX_DETAIL_FETCHES = 200

#: The most an order's fees + net may fall short of its gross and still count
#: as rounding: Talabat's net carries three decimals (30.096), our columns two.
_NET_RECONCILE_TOLERANCE = Decimal("0.02")

#: The return PIN and the rider's timeline for one order. The portal's order
#: drawer labels `pin` "Return PIN"; the schema's `returnOrderPin` exists but was
#: null on every cancellation checked (36, Jul–Sep 2026). `pin` is null while an
#: order is in flight and is minted on EVERY cancellation — even one cancelled
#: before a rider arrived — so whether anything is actually coming back is read
#: from `orderStatuses` (picked up, never delivered), not from the PIN.
#: `placedTimestamp` is not needed here; a wrong `vendorId` answers "Order Not
#: Found". Captured live from the partner-app bundle 2026-09-29.
_RETURN_DETAILS_QUERY = """
query GetOrderDetails($params: OrderReq!) {
  orders {
    order(input: $params) {
      pin
      returnOrderPin
      order {
        orderId
        status
        __typename
      }
      orderStatuses {
        status
        timestamp
        detail {
          ... on Cancelled {
            owner
            reason
            __typename
          }
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}
""".strip()

#: The rider has the box: either of Talabat's two pickup words.
_PICKED_UP_STATUSES = frozenset({"PICKED_UP", "PICKED_UP_BY_RIDER"})

#: At most this many return-detail reads per sales sweep. A return is a handful
#: a month (5 in Jul–Sep 2026); this is only a guard against a surprise.
_MAX_RETURN_FETCHES = 25

_LIST_PAYOUTS_QUERY = """
query ListPayouts($params: ListPayoutsRequest!) {
  finances {
    listPayouts(input: $params) {
      nextPageToken
      prevPageToken
      payouts {
        payoutId: id
        payoutAmount: netPayout
        payoutCurrency: currency
        payoutOrders: ordersCount
        at: paymentDateLocal
        status: payoutStatus
        payoutAttachments: attachments
        payoutAccount: account {
          grid
          billingParentId
          chainId
          __typename
        }
        invoices {
          invoiceId: id
          invoiceAmount: totalPayout
          invoiceCurrency: currency
          invoiceOrders: ordersCount
          processedDate
          invoiceAttachments: attachments
          period: earningsPeriod {
            from: invoiceStartDate
            to: invoiceEndDate
            __typename
          }
          invoiceAccount: account {
            grid
            billingParentId
            chainId
            __typename
          }
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}
""".strip()

_LIST_ADDITIONAL_STATEMENTS_QUERY = """
query ListAdditionalStatements($params: ListAdditionalStatementsRequest!) {
  finances {
    listAdditionalStatements(input: $params) {
      nextPageToken
      prevPageToken
      additionalStatements {
        statementId
        statementType
        amountGross
        currency
        statementDate
        globalEntityId
        attachments {
          path
          type
          __typename
        }
        account {
          grid
          billingParentId
          chainId
          __typename
        }
        __typename
      }
      __typename
    }
    __typename
  }
}
""".strip()

#: One statement's attachments → a signed `downloadUrl`. The listing hands back
#: bare storage paths (`TB/2026-10-08/TB_AE/files/additional_statements/…pdf`)
#: that 404 on every host; the portal's own download button exchanges them
#: through this query first (portalPluginFinance `AdditionalStatements` chunk,
#: captured 2026-10-10 and accepted live: TUAE-02161086 → its 92 KB PDF).
_STATEMENT_DOWNLOAD_QUERY = """
query RequestStatements($params: DownloadAdditionalStatementsRequest!) {
  finances {
    downloadAdditionalStatements(input: $params) {
      downloadUrl
    }
  }
}
""".strip()

#: One payout invoice's breakdown — here only for `customerRefundCharges`, the
#: "Order Compensation" Talabat deducts from a payout without naming the order
#: (2 × −15.00 in Sept 2026, on invoices 15328592 and 15545348; the monthly
#: credit note CUAE-00114424 is their sum). No other Talabat document carries
#: them per payout. Captured from portalPluginFinance 2026-10-10.
_INVOICE_DETAILS_QUERY = """
query getInvoiceDetails($params: GetInvoiceDetailsRequest!) {
  finances {
    getInvoiceDetails(input: $params) {
      breakdown {
        customerRefundCharges {
          total
          charges {
            reason
            amount
          }
        }
      }
    }
  }
}
""".strip()

_BULK_STATEMENT_COUNTS_QUERY = """
query GetBulkAdditionalStatementDownloadCounts($params: GetBulkAdditionalStatementDownloadCountsRequest!) {
  finances {
    getBulkAdditionalStatementDownloadCounts(input: $params) {
      fileCounts {
        totalFilesCount
        fileCountsDetails {
          filesCount
          fileFormat
          __typename
        }
        __typename
      }
      fileLimits {
        directDownloadLimit
        emailDownloadLimit
        __typename
      }
      __typename
    }
    __typename
  }
}
""".strip()

_BULK_STATEMENT_DOWNLOAD_QUERY = """
query RequestBulkDownloadAdditionalStatements($params: BulkDownloadAdditionalStatementsRequest!) {
  finances {
    bulkDownloadAdditionalStatements(input: $params) {
      downloadUrl
      __typename
    }
    __typename
  }
}
""".strip()


# ── value helpers ─────────────────────────────────────────────────────────────


#: Markers that mean a Talabat GraphQL `errors` array is really a dead session,
#: not a transient upstream hiccup. The gateway answers 200 and buries the auth
#: failure of a downstream service (`vp-report-builder`) in the errors — an expired
#: bearer surfaces as a 401 SUBREQUEST_HTTP_ERROR or a TOKEN_EXPIRED malformed
#: response — so the HTTP status the base inspects never sees it. Matched against
#: the serialised errors, lower-cased; kept auth-specific (no bare "401", which a
#: store id could carry) so a real VALIDATION_ERROR still reads as unavailable and
#: retries rather than forcing a re-login.
_GRAPHQL_AUTH_MARKERS = (
    "token_expired",
    "token expired",
    "unauthorized",
    "unauthenticated",
)


def _graphql_errors_are_auth(errors: Any) -> bool:
    """Whether a GraphQL `errors` payload signals an expired/invalid session."""
    blob = str(errors).lower()
    return any(marker in blob for marker in _GRAPHQL_AUTH_MARKERS)


#: Talabat's Report Builder sometimes ships an untranslated label key instead of
#: the status word — `plugins.reports.order_details_report.displayed_at_vendor`
#: (order 3946101752, 2026-10-09: a fresh order not yet accepted). Stored
#: verbatim it overflowed `aggregator_order.status` (varchar 40) and the upsert
#: failed every sweep until the order moved on. Keep the word the key names.
_I18N_STATUS_KEY_RE = re.compile(r"^(?:[a-z0-9_]+\.)+([a-z0-9_]+)$")


def _status_word(value: Any) -> str | None:
    """The CSV's `Order status`, with a leaked i18n key decoded to its word."""
    status = str(value or "").strip()
    if not status:
        return None
    key = _I18N_STATUS_KEY_RE.match(status)
    if key:
        return key.group(1).replace("_", " ").capitalize()
    return status


def _parse_dt(value: Any) -> datetime | None:
    """The CSV's `Order received at` (`YYYY-MM-DD HH:MM[:SS]`) as a datetime."""
    if not value or not isinstance(value, str):
        return None
    for pattern in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value.strip(), pattern)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


class _CsvRow(dict):
    """A Report Builder CSV row read by column name, whatever the header's case.

    Talabat re-cased its export on 2026-10-05: "Order Items" became "Order
    items", "Online Payment Fee" became "Online payment fee", and so on through
    twenty columns. Every exact-key read turned into None without an error. The
    export still parsed and orders still landed, but none of them had line
    items. At Karama, where nothing but this CSV supplies Talabat's lines, four
    delivered orders took no stock off the shelf. The fee, VAT and refund
    columns went blank the same way.

    The stored keys are left as Talabat sent them, so `dict(row)` (the `raw`
    kept on the order) is still the export verbatim; only lookups fold case.
    """

    def __init__(self, row: dict[str, Any]) -> None:
        super().__init__(row)
        self._folded = {
            key.strip().casefold(): value
            for key, value in row.items()
            if isinstance(key, str)
        }

    def get(self, key: str, default: Any = None) -> Any:
        return self._folded.get(key.strip().casefold(), default)

    def __getitem__(self, key: str) -> Any:
        return self._folded[key.strip().casefold()]


def is_return_candidate_row(row: dict) -> bool:
    """Whether a Report Builder CSV row reads as a box coming back.

    Cancelled, after it went out for delivery (`In delivery at`), and never
    delivered — a cancellation *after* delivery is a refund the customer kept the
    food for. Matched the portal's timeline on every return in prod (2026-09-29).
    """
    status = (_status_word(row.get("Order status")) or "").lower()
    return (
        status == "cancelled"
        and _parse_dt(row.get("In delivery at")) is not None
        and _parse_dt(row.get("Delivered at")) is None
    )


def parse_return_details(detail: dict) -> dict[str, Any]:
    """`GetOrderDetails` (return shape) → the JSON-safe facts a return needs.

    `returning` is the whole decision: the rider picked it up, it was never
    delivered, and it ended cancelled. The PIN is kept whatever the answer, so the
    admin can still quote it.
    """
    statuses = [s for s in (detail.get("orderStatuses") or []) if isinstance(s, dict)]
    words = [str(s.get("status") or "").upper() for s in statuses]
    order = detail.get("order") or {}
    cancelled = next((s for s in statuses if s.get("status") == "CANCELLED"), None)
    cancel_detail = (cancelled or {}).get("detail") or {}
    pin = detail.get("returnOrderPin") or detail.get("pin")
    is_cancelled = (
        str(order.get("status") or "").upper() == "CANCELLED" or cancelled is not None
    )
    return {
        "pin": str(pin).strip() if pin not in (None, "") else None,
        "picked_up": any(w in _PICKED_UP_STATUSES for w in words),
        "delivered": "DELIVERED" in words,
        "cancelled": is_cancelled,
        "returning": (
            is_cancelled
            and any(w in _PICKED_UP_STATUSES for w in words)
            and "DELIVERED" not in words
        ),
        "cancel_owner": cancel_detail.get("owner"),
        "cancel_reason": cancel_detail.get("reason"),
        "cancelled_at": (cancelled or {}).get("timestamp"),
        "timeline": [
            {"status": s.get("status"), "at": s.get("timestamp")} for s in statuses
        ],
    }


#: The export's status-timeline columns, in the order an order moves through
#: them, paired with the normalized status word each maps to. `_orders_from_csv`
#: walks this to build `StandardOrder.status_events`: a cell with a value emits
#: one event (dated by `_parse_dt`), sequenced by its position here. An empty or
#: absent cell is a step that has not happened, so it emits nothing.
_TIMELINE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("Order received at", "received"),
    ("Accepted at", "accepted"),
    ("Ready to pick up at", "ready"),
    ("Rider near pickup at", "rider_near_pickup"),
    ("In delivery at", "in_delivery"),
    ("Delivered at", "delivered"),
    ("Cancelled at", "cancelled"),
)


def _status_events_from_row(row: dict[str, Any]) -> list[StandardStatusEvent]:
    """The order's status trace, built from the export's timeline columns.

    One `StandardStatusEvent` per timeline column that carries a value, in the
    fixed lifecycle order of `_TIMELINE_COLUMNS` (so `sequence` reflects that
    order, not the sparse subset actually present). The cell is parsed to a
    naive Dubai datetime; a column that is empty or absent is skipped, so a
    still-open order carries only the steps it has reached.
    """
    events: list[StandardStatusEvent] = []
    for sequence, (column, status) in enumerate(_TIMELINE_COLUMNS):
        cell = row.get(column)
        if cell is None or (isinstance(cell, str) and not cell.strip()):
            continue
        events.append(
            StandardStatusEvent(
                status=status,
                at=_parse_dt(cell),
                sequence=sequence,
            )
        )
    return events


def _parse_date(value: Any) -> date | None:
    """A finance date (`Aug 26, 2026` / `2026-08-26` / `26/08/2026`) as a date."""
    if not value or not isinstance(value, str):
        return None
    for pattern in ("%b %d, %Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value.strip(), pattern).date()
        except ValueError:
            continue
    return None


def _date_str(value: Any) -> str | None:
    """A finance date normalised to `YYYY-MM-DD`, or None."""
    parsed = _parse_date(value)
    return parsed.isoformat() if parsed else None


def _split_balanced(value: str) -> list[str]:
    """Comma-split a string, keeping commas inside (…) or […] in the same token.

    `"1 Burger (No pickle, Extra cheese), 2 Fries"` → two tokens, not three.
    Talabat lists a box's chosen items in square brackets — `"Mix Brownies Box of 3
    [Tiramisu, Raspberry, Brookie]"` — so those commas must be balanced too, or the
    box shatters into "…Box of 3 [Tiramisu", "Raspberry", "Brookie]".
    """
    tokens: list[str] = []
    current: list[str] = []
    depth = 0
    for ch in value:
        if ch in "([":
            depth += 1
            current.append(ch)
        elif ch in ")]":
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == "," and depth == 0:
            tok = "".join(current).strip()
            if tok:
                tokens.append(tok)
            current = []
        else:
            current.append(ch)
    last = "".join(current).strip()
    if last:
        tokens.append(last)
    return tokens


#: A trailing "(250 grams)" / "(500 g)" / "(1 kg)" is a SIZE, part of the product
#: identity — not a modifier. Talabat splits a product into distinct sized SKUs
#: (Cookie Melt 250g vs 500g) and the catalogue map keys on the sized name.
#: WEIGHT units only, deliberately: MM splits *products* by weight. A count like
#: "(3 Pieces)" / "(6 pcs)" is a genuine quantity MODIFIER that carries its own
#: recipe (Eggless Fudge Brownies 3/6/9 Pieces), so it must still be extracted as
#: a modifier — never folded into the product name. Volume (ml/l) is likewise left
#: as a modifier (drink sizes, which are untracked anyway).
_SIZE_SUFFIX_RE = re.compile(
    r"^\s*\d+(?:\.\d+)?\s*(?:g|gm|gms|gr|gram|grams|kg|kgs)\s*$",
    re.IGNORECASE,
)


def _extract_item_modifiers(name: str) -> tuple[str, list[str]]:
    """Strip trailing parenthetical or `+ addon` chains from an item name token.

    Returns `(cleaned_name, list_of_modifier_texts)`. Handles:
    - Parenthetical: `"Burger (No pickle, Extra cheese)"` →
      `("Burger", ["No pickle", "Extra cheese"])`
    - Plus-addon chain: `"Burger + Extra sauce + No pickle"` →
      `("Burger", ["Extra sauce", "No pickle"])`
    - Both combined: parenthetical is extracted first, then any remaining `+` chains.
    - A trailing SIZE parenthetical (`"Lotus Cookie Melt (250 grams)"`) is kept in
      the name — it is product identity, not a modifier (see `_SIZE_SUFFIX_RE`).
    """
    mods: list[str] = []
    # Trailing group at end, in either bracket style. Talabat wraps a box's chosen
    # items in square brackets ("Mix Brownies Box of 3 [Tiramisu, Raspberry,
    # Brookie]"); the parenthetical form is the ordinary modifier list. Take
    # whichever ends the name so the box keeps a clean, catalogue-mappable name and
    # its picks become modifiers instead of separate mangled lines.
    group = re.search(r"[([]([^)\]]+)[)\]]\s*$", name)
    if group:
        inner_text = group.group(1)
        opener = name[group.start()]
        # A round-paren size/weight suffix is part of the product name (e.g. the
        # 250g vs 500g Cookie Melt). Stripping it as a modifier left a bare,
        # unmappable name that drew no stock; keep it so the sized name resolves.
        is_size = opener == "(" and _SIZE_SUFFIX_RE.match(inner_text) is not None
        if not is_size:
            inner = [s.strip() for s in inner_text.split(",") if s.strip()]
            mods.extend(inner)
            name = name[: group.start()].strip()
    # Plus-addon chain
    if " + " in name:
        parts = name.split(" + ")
        name = parts[0].strip()
        mods.extend(p.strip() for p in parts[1:] if p.strip())
    return name, mods


def _parse_items_text(value: str | None) -> list[tuple[Decimal, str]]:
    """The CSV's free-text `Order Items` field split into (qty, name) lines.

    A cell is a delimiter-joined list of `"<qty> <name>"` tokens; a token that
    does not start with a number is taken as quantity 1. Ported from the
    exporter's `_parse_talabat_order_items_text`.

    Newlines and semicolons are always safe item separators. Commas are split
    only when outside balanced parentheses, so modifier lists like
    `"1 Burger (No pickle, Extra cheese), 2 Fries"` produce two items rather
    than three broken fragments.
    """
    if not value:
        return []
    # Newlines / semicolons are unambiguous item separators.
    if "\n" in value or ";" in value:
        raw_tokens = [t.strip() for t in re.split(r"[\n;]+", value) if t.strip()]
    else:
        raw_tokens = _split_balanced(value)
    parsed: list[tuple[Decimal, str]] = []
    for token in raw_tokens:
        match = re.match(r"^(?P<qty>\d+(?:\.\d+)?)\s+(?P<name>.+)$", token)
        if match:
            parsed.append((Decimal(match.group("qty")), match.group("name").strip()))
        else:
            parsed.append((Decimal(1), token))
    return parsed


# ── statement bundle helpers (ported from automation parsers.py) ──────────────

_STATEMENT_PERIOD_PATTERN = re.compile(
    r"(?P<brand>.+?)\s*-\s*(?P<start>\d{2}/\d{2}/\d{4})"
    r"\s*-\s*(?P<end>\d{2}/\d{2}/\d{4})$"
)


def _bundle_period(title: object) -> tuple[date | None, date | None]:
    """Parse the sheet title `"Brand - DD/MM/YYYY - DD/MM/YYYY"` into dates."""
    if not isinstance(title, str):
        return None, None
    m = _STATEMENT_PERIOD_PATTERN.match(title.strip())
    if not m:
        return None, None
    return _parse_date(m.group("start")), _parse_date(m.group("end"))


def _bundle_headers(row: tuple[object, ...]) -> dict[str, int]:
    """Normalised column-name → index map for an xlsx header row."""
    return {
        str(v).strip(): i
        for i, v in enumerate(row)
        if isinstance(v, str) and str(v).strip()
    }


def _bundle_cell(
    row: tuple[object, ...], headers: dict[str, int], label: str
) -> object | None:
    idx = headers.get(label)
    return row[idx] if idx is not None and idx < len(row) else None


def _bundle_is_order_id(value: object) -> bool:
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    return str(value or "").strip().isdigit()


def _bundle_order_id_str(value: object) -> str:
    if isinstance(value, float):
        return str(int(value))
    return str(value or "").strip()


def _bundle_money(
    row: tuple[object, ...], headers: dict[str, int], col: str
) -> Decimal:
    """A Talabat xlsx cell as Decimal; zero for absent / blank / bad values."""
    return _money(_bundle_cell(row, headers, col)) or Decimal("0")


#: How far back the finance discovery looks, whatever the sweep's own window.
#: Talabat back-dates what it publishes: the August detailed statement and each
#: payout's invoice carry a statement date days before they become downloadable,
#: so the nightly 1-day pass asked about "yesterday" every night and was told
#: "No files available" every night (2026-09-01 → 2026-10-09). August arrived only
#: because somebody ran a 15-day window by hand; September and the 23–30 Sep
#: payouts never did. 45 days covers a calendar month plus the lag before its
#: statement lands. Writes are idempotent, so a re-read costs nothing but time.
_FINANCE_LOOKBACK_DAYS = 45


def _finance_from(since: datetime, until: datetime) -> date:
    """The first statement date a finance listing asks about (see
    `_FINANCE_LOOKBACK_DAYS`); never later than the sweep's own start."""
    return min(since.date(), until.date() - timedelta(days=_FINANCE_LOOKBACK_DAYS))


def _month_windows(from_date: date, to_date: date) -> list[tuple[date, date]]:
    """Monthly sub-windows covering `[from_date, to_date]` inclusive.

    Used when the file count exceeds the portal's direct-download limit and the
    request must be chunked by calendar month — ported from automation exports.py.
    """
    windows: list[tuple[date, date]] = []
    current = date(from_date.year, from_date.month, 1)
    while current <= to_date:
        if current.month == 12:
            next_month = date(current.year + 1, 1, 1)
        else:
            next_month = date(current.year, current.month + 1, 1)
        windows.append(
            (max(from_date, current), min(to_date, next_month - timedelta(days=1)))
        )
        current = next_month
    return windows


#: The DeliveryHero vendor-api that backs Talabat's menu-management console (a
#: different host from the order/finance GraphQL). UAE platform. Verified live from
#: the VM session 2026-09-01 — the stored session carries the `authorization`
#: bearer + `x-global-entity-id` the SPA sends, and request_json's TLS impersonation
#: passes PerimeterX, so the menu reads with the same session the sales ingest uses.
_MENU_API = "https://vendor-api-gdp-ae.me.restaurant-partners.com/api/5/platforms/TB_AE"
#: Origin of the vendor-api host — statement-attachment paths are often relative
#: (`/api/5/platforms/.../file`) and must be fetched here, not against GraphQL.
_VENDOR_API_ORIGIN = "https://vendor-api-gdp-ae.me.restaurant-partners.com"
#: DeliveryHero Vendor Time Service — opening hours (not on the menu API).
_VTS = "https://vts.eu.restaurant-partners.com/opening-times/v1"


class TalabatClient(BaseAggregatorClient):
    channel = CHANNEL_TALABAT
    uses_tls_impersonation = True
    impersonate_target = "chrome"

    # ── PerimeterX-aware auth-failure detection ───────────────────────────────
    def _is_auth_failure(self, response: Any) -> bool:
        """A dead session — a 401/403, or a PerimeterX bot challenge.

        PerimeterX flags a bad TLS/cookie fingerprint with a 403, but also
        sometimes with a 200 whose body is the "press & hold" / captcha
        interstitial rather than the expected JSON. Either way the session can
        only be revived by a browser bootstrap, so both map to an auth failure
        and never to a retry.
        """
        if getattr(response, "status_code", None) in (401, 403):
            return True
        try:
            body = (getattr(response, "text", "") or "")[:4000].lower()
        except Exception:  # noqa: BLE001 - an unreadable body is not a challenge
            return False
        markers = (
            "px-captcha",
            "perimeterx",
            "_pxhd",
            "press & hold",
            "press and hold",
            "access to this page has been denied",
            "please enable js",
            "human verification",
        )
        return any(marker in body for marker in markers)

    def build_headers(
        self, session: LoadedSession, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
        """Base headers, but with a FRESH `Authorization` bearer.

        The captured `header_profile` carries an `Authorization: Bearer <token>` from
        login time, and the base sends it verbatim. A heal that refreshes the
        `accessToken` cookie but not the profile then leaves the REST menu read
        replaying a stale bearer — the vendor-api answers `401 Authentication failed`
        with the session still marked `live` (found 2026-09-03: a fresh-cookie token
        as the bearer returns 200 on the same call). So overwrite any profiled
        Authorization with the current cookie token; the GraphQL path already did this
        per-call, this makes the REST path do it too."""
        headers = super().build_headers(session, extra)
        token = self._access_token(session)
        if token:
            for key in [k for k in headers if k.lower() == "authorization"]:
                del headers[key]
            headers["Authorization"] = f"Bearer {token}"
        return headers

    # ── session-sourced credentials ───────────────────────────────────────────
    @staticmethod
    def _global_entity_id(session: LoadedSession) -> str:
        """The Talabat global entity id for this session.

        Read from `tokens["global_entity_id"]` (injected from
        `aggregator_account.extras` by `session_store.enrich_session`), falling
        back to `_GLOBAL_ENTITY_ID` (`TB_AE`) when the account carries none — so
        the request is byte-identical to before until an operator sets it.
        """
        value = (session.tokens or {}).get("global_entity_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return _GLOBAL_ENTITY_ID

    @staticmethod
    def _access_token(session: LoadedSession) -> str | None:
        """The bearer `accessToken`, from the session's cookies then tokens.

        The browser read it from the `accessToken` cookie first and the
        `authentication` localStorage blob second; the bootstrap captures both
        into the session, so this reads `cookies["accessToken"]` first, then the
        common token keys.
        """
        cookie_token = (session.cookies or {}).get("accessToken")
        if isinstance(cookie_token, str) and cookie_token.strip():
            return cookie_token.strip()
        tokens = session.tokens or {}
        for key in ("accessToken", "access_token", "bearer", "token"):
            value = tokens.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _finance_accounts(session: LoadedSession) -> list[dict[str, Any]]:
        """The `accounts` descriptors the finance queries key on.

        The browser captured these off the finance page's own network traffic;
        the bootstrap stores them under one of these token keys. Each is a
        `{grid, billingParentId, chainId}` dict the gateway echoes back.
        """
        tokens = session.tokens or {}
        for key in ("finance_accounts", "accounts", "financeAccounts"):
            value = tokens.get(key)
            if isinstance(value, list) and value:
                return [a for a in value if isinstance(a, dict)]
        return []

    def _order_account_ids(self, session: LoadedSession) -> list[str]:
        """The store ids the order export scopes to.

        The browser scraped these from the Report Builder store picker; here
        they come from the session's tokens (`account_ids`/`store_ids`), falling
        back to the `grid`s of the finance accounts, which are the same numeric
        store ids.
        """
        tokens = session.tokens or {}
        for key in ("account_ids", "store_ids", "accountIds"):
            value = tokens.get(key)
            if isinstance(value, list) and value:
                return [str(v) for v in value if v is not None]
        grids = [
            str(a["grid"])
            for a in self._finance_accounts(session)
            if a.get("grid") is not None
        ]
        return grids

    @staticmethod
    def _account_ids_in(tokens: dict) -> bool:
        for key in ("account_ids", "store_ids", "accountIds"):
            value = tokens.get(key)
            if isinstance(value, list) and value:
                return True
        return False

    # ── catalog (catalog sync) ───────────────────────────────────────────────
    # Verified live from the VM session 2026-09-01:
    #   {_MENU_API}/vendors/{v}/catalogs
    #     -> {catalogs:[{id, name, categories:[{id, name}]}], ...}
    #   {_MENU_API}/vendors/{v}/catalogs/{catalogId}/categories/{categoryId}/products
    #     -> [{id, name, description, unitPrice, availability:{available}, active,
    #          productOptionIds, isVariation, ...}]
    #
    # Create: the nested per-category products URL is GET-only (405 on POST).
    # The Add Product drawer (menuManagementV2 1.15.11, captured 2026-09-04 on
    # Karama vendor 793319) POSTs `{_MENU_API}/vendors/{v}/catalogs/products`
    # with `{name, description, unitPrice, catalogIds, category, type:"PRODUCT",
    # active}`. Response is `{commandId}` (async command, not an immediate
    # product id). Still behind `CATALOG_SYNC_ENABLED`, dry-run default.

    async def list_catalogs(self, session: LoadedSession, vendor: str) -> Any:
        """The vendor's catalogs, each with its `categories` inline."""
        return await self.request_json(
            session, "GET", f"{_MENU_API}/vendors/{vendor}/catalogs"
        )

    async def list_category_products(
        self,
        session: LoadedSession,
        vendor: str,
        catalog_id: str,
        category_id: str,
    ) -> Any:
        """One category's products (a bare array)."""
        return await self.request_json(
            session,
            "GET",
            f"{_MENU_API}/vendors/{vendor}/catalogs/{catalog_id}"
            f"/categories/{category_id}/products",
            params={"locale": "en-AE", "sizeSupport": "true"},
        )

    async def list_product_options(self, session: LoadedSession, vendor: str) -> Any:
        """The vendor's product-option (modifier) groups — `GET /vendors/{v}/
        catalogs/product-options` (verified live 2026-09-05). A bare array; each
        group is `{id, name, names:[{locale,value}], quantity:{minimum,maximum},
        options:[{id, name, names:[...], unitPrice, active, availability}]}`. This
        is the mix-box "Options (Max N)" flavour groups a product references by
        `productOptionIds` — distinct from a SIZED_PRODUCT's `nestedProducts` sizes.
        A single group can also be fetched at `/catalogs/product-options/{id}`."""
        return await self.request_json(
            session,
            "GET",
            f"{_MENU_API}/vendors/{vendor}/catalogs/product-options",
            params={"locale": "en"},
        )

    async def get_product_detail(
        self, session: LoadedSession, vendor: str, product_id: str
    ) -> Any:
        """One product's full record, including its sizes. The category-products
        list carries only `productOptionIds`; the sizes (name + price) live in this
        detail call's `nestedProducts` (each `type:"SIZE"`). Endpoint captured live
        from the portal 2026-09-05 (`/catalogs/products/{id}?mode=READ_ONLY`).

        Localisation note (verified live 2026-09-05): Talabat's Karama menu is
        already fully bilingual — Arabic name/description AND Arabic size names are
        present and match MM. They are NOT in the READ_ONLY `names`/`descriptions`
        arrays (those come back empty); they live in the `?mode=EDITING` payload,
        each as `[{"locale":"ar-AE","value":...},{"locale":"en-AE","value":...}]`.
        `?mode=EDITING` also exposes `active` and `availability`
        ({"available":bool,"status":"COMMITTED"}) which READ_ONLY carries too.

        Writes (verified 2026-09-05, see `update_product`): **PATCH**
        `/catalogs/products/{id}` (PUT 405s). Known fields are [unitPrice,
        nestedProductOptions, names, vat, name, environmentalTax, pvcTax, posId,
        allergens, productOptionIds, netAmount, descriptions, tags, type, id,
        description, imageUrls, nutritionFacts, packagingCharge, nestedProducts,
        categories, catalogIds] — so en+ar title/desc, price and image all go here;
        there is NO `active` field on PATCH. On-shelf activation is a SEPARATE async
        endpoint (`set_availability`). Mix-box flavour choices are a
        `productOptionIds` group (Options (Max N)), not a SIZE."""
        return await self.request_json(
            session,
            "GET",
            f"{_MENU_API}/vendors/{vendor}/catalogs/products/{product_id}",
            params={"locale": "en", "mode": "READ_ONLY"},
        )

    async def create_menu_item(
        self,
        session: LoadedSession,
        vendor: str,
        *,
        name: str,
        catalog_id: str,
        category_id: str,
        category_name: str,
        price: Any,
        description: str = "",
        name_ar: str | None = None,
        description_ar: str | None = None,
        image_url: str | None = None,
        active: bool = False,
    ) -> Any:
        """Create one item via the partner Add Product drawer POST.

        Nested `.../catalogs/{id}/categories/{id}/products` is GET-only (405).
        Created off-shelf: the create does NOT take an `active` field (any value —
        bool or "ACTIVE"/"INACTIVE" — 400s; only omitting it validates, probed live
        2026-09-15). On-shelf activation is the separate async `set_availability`
        call, so a created item is not customer-visible until someone flips it —
        exactly the "never go live before review" the `active` arg still expresses
        (True would additionally call set_availability; here we only ever create
        off-shelf). Response is `{commandId}` — map the product on the next menu read.

        Bilingual + image land in the same create the console uses: `names` /
        `descriptions` are the `[{locale,value}]` arrays (en-AE + ar-AE, same as the
        PATCH), and `imageUrls` takes our public image URL directly — Talabat is the
        one channel that accepts a foreign URL (no upload step). All three are only
        emitted when present.
        """
        body: dict[str, Any] = {
            "name": name,
            "description": description or "",
            "unitPrice": float(price),
            "catalogIds": [str(catalog_id)],
            # The model field is `categories` — an array of category-id STRINGS
            # (`["20241871"]`), not the scalar `category` the 2026-09-04 drawer
            # capture used (400 on `category`) and not an array of {id,name}
            # objects (400 on `categories[0]`). Probed live 2026-09-15: the plain
            # id-string array is the shape the create validator accepts.
            "categories": [str(category_id)],
            # Talabat's product-type enum is "PRODUCT" (verified live from an
            # existing catalog item 2026-09-15); the drawer once captured
            # "Simple", which the model-validation now rejects (400 on `type`).
            "type": "PRODUCT",
            # NB: no `active` key — the create rejects it (any value 400s); the item
            # is created off-shelf and `set_availability` toggles it separately.
        }
        if name_ar is not None:
            body["names"] = self._locales(name, name_ar)
        if description or description_ar:
            body["descriptions"] = self._locales(description or None, description_ar)
        if image_url:
            body["imageUrls"] = [image_url]
        return await self.request_json(
            session,
            "POST",
            f"{_MENU_API}/vendors/{vendor}/catalogs/products",
            json_body=body,
        )

    @staticmethod
    def _locales(en: str | None, ar: str | None) -> list[dict[str, str]]:
        """Talabat's localised-field array shape ([{locale, value}]) — the EDITING
        payload uses `ar-AE`/`en-AE`. Only non-None values are emitted."""
        out: list[dict[str, str]] = []
        if ar is not None:
            out.append({"locale": "ar-AE", "value": ar})
        if en is not None:
            out.append({"locale": "en-AE", "value": en})
        return out

    async def update_product(
        self,
        session: LoadedSession,
        vendor: str,
        product_id: str,
        *,
        name: str | None = None,
        name_ar: str | None = None,
        description: str | None = None,
        description_ar: str | None = None,
        price: Any | None = None,
        image_url: str | None = None,
    ) -> Any:
        """Edit a product — PATCH `/catalogs/products/{id}` (verified live
        2026-09-05). Only the passed fields are sent. Localised title/description
        go as BOTH the scalar (`name`/`description`) and the `names`/`descriptions`
        [{locale,value}] arrays (en-AE + ar-AE), which is how the console writes
        bilingual copy. Price is `unitPrice`; image is `imageUrls` (a list). PUT
        405s here; this is NOT how on-shelf status changes — use `set_availability`.
        """
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
            payload["names"] = self._locales(name, name_ar)
        elif name_ar is not None:
            payload["names"] = self._locales(None, name_ar)
        if description is not None:
            payload["description"] = description
            payload["descriptions"] = self._locales(description, description_ar)
        elif description_ar is not None:
            payload["descriptions"] = self._locales(None, description_ar)
        if price is not None:
            payload["unitPrice"] = float(price)
        if image_url is not None:
            payload["imageUrls"] = [image_url]
        return await self.request_raw(
            session,
            "PATCH",
            f"{_MENU_API}/vendors/{vendor}/catalogs/products/{product_id}",
            json_body=payload,
        )

    async def set_availability(
        self, session: LoadedSession, vendor: str, product_id: str, *, available: bool
    ) -> Any:
        """Bring a product on/off shelf — PUT `/catalogs/products/{id}/availability`
        `{"available": bool, "availableTimeChanges": []}` (verified live
        2026-09-05). This is the on-shelf `active` toggle, distinct from a PATCH
        edit. The call is **async**: it returns 202 and the product's `active`
        flag flips a few seconds later (empty `availableTimeChanges` = always, no
        schedule). Sending a bare `{"available": true}` is accepted (202) but does
        NOT take effect — the `availableTimeChanges` key is required."""
        return await self.request_raw(
            session,
            "PUT",
            f"{_MENU_API}/vendors/{vendor}/catalogs/products/{product_id}/availability",
            json_body={"available": bool(available), "availableTimeChanges": []},
        )

    async def delete_product(
        self, session: LoadedSession, vendor: str, product_id: str
    ) -> Any:
        """Delete a product from the menu — DELETE `/catalogs/products/{id}`
        (verified live 2026-09-05, removing the seasonal Ramadan boxes). Async:
        returns 202 `{commandId}` and the product disappears a few seconds later;
        a follow-up delete of the same id then 404s ("Entity ... not found"), which
        is the success signal. Use this to drop channel items that are not in MM's
        sync set, for 1:1 parity."""
        return await self.request_raw(
            session,
            "DELETE",
            f"{_MENU_API}/vendors/{vendor}/catalogs/products/{product_id}",
        )

    async def delete_category(
        self, session: LoadedSession, vendor: str, catalog_id: str, category_id: str
    ) -> Any:
        """Delete a category — DELETE `/catalogs/{catalogId}/categories/{id}`
        (verified live 2026-09-05). Async (202 `{commandId}`). The category must be
        EMPTY first: a delete while it still holds a product 400s with
        `"Product <id> is in use by this category"`, so delete the members with
        `delete_product` and wait for them to clear before deleting the category."""
        return await self.request_raw(
            session,
            "DELETE",
            f"{_MENU_API}/vendors/{vendor}/catalogs/{catalog_id}/categories/{category_id}",
        )

    async def get_delivery_calendars(self, session: LoadedSession, vendor: str) -> Any:
        """The vendor's DELIVERY opening-hours calendars, read server-side.

        Opening hours live on the DeliveryHero Vendor Time Service
        (`vts.eu.restaurant-partners.com`), NOT the menu API — the portal's
        Opening-Times page fetches `.../opening-times/v1/vendor/TB_AE;{v}/
        calendars/DELIVERY`. It replays fine over the same TLS-impersonating
        session + vendor-portal bearer the menu/sales reads use (verified live
        2026-09-02: 200 for all three MM vendors). Returns
        `{calendars:[{name, schedule:{openingTimesByDay:[{day, openingTimes:
        [{from, to}]}]}}]}` — `from`/`to` are minutes-from-midnight, `day` is
        0=Monday..6=Sunday (`entity/configuration.firstDOW=0`)."""
        return await self.request_json(
            session,
            "GET",
            f"{_VTS}/vendor/TB_AE;{vendor}/calendars/DELIVERY",
        )

    async def put_delivery_calendars(
        self, session: LoadedSession, vendor: str, calendar: Any
    ) -> Any:
        """Write ONE of the vendor's calendars (its whole object, from the GET).

        Verified live 2026-09-05: the write is `PUT .../calendars` (the collection,
        NOT `/calendars/DELIVERY` — that path is GET-only and 405s every write
        method), and the body is a **single calendar object** (the full shape the
        GET returns: `{id, name, schedule:{type, openingTimesByDay}, comment,
        visible, active}`), NOT an array or a `{calendars:[…]}` wrapper (both 400
        "Failed to read request"). Sending only the "Normal" calendar edits that
        one and leaves the alternative (ramadan/eid) calendars untouched. Returns
        200. Live writes are behind `CATALOG_SYNC_ENABLED` and default dry-run.
        """
        return await self.request_raw(
            session,
            "PUT",
            f"{_VTS}/vendor/TB_AE;{vendor}/calendars",
            json_body=calendar,
        )

    async def prepare_session(
        self, db: AsyncSession, session: LoadedSession | None
    ) -> LoadedSession | None:
        """Fill store/finance account descriptors from `aggregator_branch_map`.

        The bootstrap often captures only the bearer and anti-bot cookies; the
        outlet ids the Report Builder and finance queries scope to live in the
        branch map (same pattern as Deliveroo's `prepare_session`).
        """
        if session is None:
            return None
        from app.services.aggregators import mapping

        tokens = dict(session.tokens or {})
        changed = False
        if not self._account_ids_in(tokens):
            outlets = await mapping.outlet_ids_for_channel(db, self.channel)
            if outlets:
                tokens["account_ids"] = outlets
                changed = True
        if not self._finance_accounts(replace(session, tokens=tokens)):
            accounts = await mapping.finance_accounts_for_channel(db, self.channel)
            if accounts:
                tokens["finance_accounts"] = accounts
                changed = True
        if changed:
            return replace(session, tokens=tokens)
        return session

    # ── GraphQL transport ─────────────────────────────────────────────────────
    async def _graphql(
        self,
        session: LoadedSession,
        *,
        endpoint: str,
        query: str,
        variables: dict[str, Any],
        operation_name: str,
    ) -> dict[str, Any]:
        """One GraphQL POST, returning its `data` object.

        Adds the bearer and the entity header, and turns a GraphQL-level
        `errors` array into `AggregatorUnavailableError` — the base already maps
        transport/auth failures, so only the application-level error is left to
        raise here.
        """
        headers = {
            "content-type": "application/json",
            "x-global-entity-id": self._global_entity_id(session).lower(),
        }
        token = self._access_token(session)
        if token:
            headers["authorization"] = f"Bearer {token}"
        payload = await self.request_json(
            session,
            "POST",
            endpoint,
            headers=headers,
            json_body={
                "query": query,
                "variables": variables,
                "operationName": operation_name,
            },
        )
        if isinstance(payload, dict) and payload.get("errors"):
            errors = payload["errors"]
            # A 200 whose errors carry an expired/invalid token is a dead session,
            # not a transient upstream error — raise the auth failure so the sweep
            # flips the session to `needs_bootstrap` (a re-login) and the run row
            # reads "session expired", instead of retrying a session that can only
            # be revived by a browser bootstrap.
            if _graphql_errors_are_auth(errors):
                raise AggregatorAuthError(
                    f"{self.channel} GraphQL {operation_name}: session token "
                    "expired — needs a re-login"
                )
            raise AggregatorUnavailableError(
                f"{self.channel} GraphQL {operation_name} returned errors: {errors}"
            )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise AggregatorUnavailableError(
                f"{self.channel} GraphQL {operation_name} returned no data object"
            )
        return data

    # ── sales (Report Builder async export → CSV) ─────────────────────────────
    async def fetch_sales(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> SalesResult:
        account_ids = self._order_account_ids(session)
        if not account_ids:
            raise AggregatorUnavailableError(
                f"{self.channel} session carries no order store ids "
                "(tokens.account_ids / finance accounts) — cannot scope an export"
            )
        entity = self._global_entity_id(session)
        from_iso = since.date().isoformat()
        # Talabat's export `to` is EXCLUSIVE (a `to` of the 27th returns the 26th),
        # while `until` here is the LAST day to include — so advance `to` by one day.
        # This also keeps a single-day window (`until.date() == since.date()`, the
        # "yesterday" pull) valid: without it `from == to` is an empty range and the
        # portal rejects it with a VALIDATION_ERROR from vp-report-builder.
        to_iso = (until.date() + timedelta(days=1)).isoformat()
        filters = {
            "from": from_iso,
            "to": to_iso,
            "accountType": _EXPORT_ACCOUNT_TYPE_VENDOR,
            "accountIds": account_ids,
        }

        truncation_note: str | None = None
        estimate = await self._graphql(
            session,
            endpoint=_ORDERS_GRAPHQL,
            query=_ESTIMATE_EXPORT_SIZE_QUERY,
            variables={
                "input": {
                    "globalEntityId": entity,
                    "exportType": _EXPORT_TYPE_ORDERS,
                    "filters": filters,
                }
            },
            operation_name="EstimateExportSize",
        )
        size = estimate.get("estimateExportSize")
        if isinstance(size, dict) and size.get("withinLimits") is False:
            truncation_note = (
                "Talabat estimated the order export exceeds the portal's file "
                f"limits ({size}); the export may be capped short of the window."
            )

        requested = await self._graphql(
            session,
            endpoint=_ORDERS_GRAPHQL,
            query=_REQUEST_EXPORT_MUTATION,
            variables={
                "input": {
                    "name": f"sales-{from_iso}-{to_iso}",
                    "globalEntityId": entity,
                    "exportType": _EXPORT_TYPE_ORDERS,
                    "filters": filters,
                    "format": _EXPORT_FORMAT_CSV,
                    "deliveryMethod": _DELIVERY_METHOD_DIRECT,
                    "locale": "en",
                }
            },
            operation_name="RequestExport",
        )
        request_export = requested.get("requestExport")
        if not isinstance(request_export, dict) or not request_export.get("exportId"):
            raise AggregatorUnavailableError(
                f"{self.channel} RequestExport returned no export id: {requested}"
            )
        export_id = str(request_export["exportId"])

        ready = await self._poll_export_ready(session, export_id=export_id)
        download_url = str(ready.get("downloadUrl") or "")
        if not download_url:
            raise AggregatorUnavailableError(
                f"{self.channel} export {export_id} completed without a download URL"
            )
        csv_text = await self._download_csv(session, download_url)
        orders = self._orders_from_csv(csv_text)
        orders = await self._enrich_orders(session, orders, since=since, until=until)
        orders = [self._fees_reconciled_to_net(o) for o in orders]
        await self._attach_return_details(session, orders)
        return SalesResult(orders=orders, truncation_note=truncation_note)

    # ── return PIN (orders cancelled after the rider collected them) ──────────
    async def fetch_return_details(
        self, session: LoadedSession, *, order_id: str, vendor_id: str
    ) -> dict[str, Any] | None:
        """The return PIN and rider timeline of one order, parsed; None if absent.

        One `GetOrderDetails` read keyed on the order id and its store. Raises the
        base's auth/unavailable errors like every other call — the callers decide
        what a failure means (the trigger retries, the sweep skips the order).
        """
        data = await self._graphql(
            session,
            endpoint=_FINANCE_GRAPHQL,
            query=_RETURN_DETAILS_QUERY,
            variables={
                "params": {
                    "orderId": order_id,
                    "GlobalVendorCode": {
                        "globalEntityId": self._global_entity_id(session),
                        "vendorId": vendor_id,
                    },
                }
            },
            operation_name="GetOrderDetails",
        )
        detail = (data.get("orders") or {}).get("order")
        if not isinstance(detail, dict):
            return None
        return parse_return_details(detail)

    async def _attach_return_details(
        self, session: LoadedSession, orders: list[StandardOrder]
    ) -> None:
        """Read the return PIN for every row that looks like a return.

        A row looks like one when the CSV says it was cancelled after it went out
        for delivery and never delivered (`is_return_candidate_row`). The parsed
        detail rides on `raw["_mm_return"]`, where promotion picks it up
        (`marketplace_returns.record_from_scrape`). Fail-soft per order: a failed
        read leaves the row as the CSV had it, and the next hourly refresh tries
        again.
        """
        if not settings.TALABAT_RETURN_PIN_ENABLED:
            return
        fetched = 0
        for order in orders:
            raw = order.raw if isinstance(order.raw, dict) else None
            if raw is None or not is_return_candidate_row(raw):
                continue
            if not order.external_outlet_id:
                continue
            if fetched >= _MAX_RETURN_FETCHES:
                logger.warning(
                    "talabat return PIN: cap of %s reached; rest wait for next sweep",
                    _MAX_RETURN_FETCHES,
                )
                return
            fetched += 1
            try:
                details = await self.fetch_return_details(
                    session,
                    order_id=order.external_order_id,
                    vendor_id=order.external_outlet_id,
                )
            except AggregatorAuthError:
                # A dead session fails every later call the same way; the sweep's
                # own calls already flip it to needs_bootstrap.
                return
            except Exception:  # noqa: BLE001 — fail-soft, the CSV row stands
                logger.warning(
                    "talabat return PIN: could not read %s",
                    order.external_order_id,
                    exc_info=True,
                )
                continue
            if details is not None:
                raw["_mm_return"] = details

    # ── per-order fee + per-line price enrichment (order list / detail) ───────
    async def _list_orders_meta(
        self,
        session: LoadedSession,
        *,
        vendor_ids: list[str],
        since: datetime,
        until: datetime,
    ) -> dict[str, dict[str, Any]]:
        """`orderId -> {placed, subtotal, commission, net_revenue, billable}`.

        The marketplace's own order list is the sales sweep's ONLY source of
        per-order fees: the Report Builder CSV carries the fee columns but leaves
        them 0.00 (it is generated before the order is billed), whereas
        `billing.commissionAmount` / `billing.netRevenue` here are the real cut
        and the vendor's estimated earnings, landing the day after the order and
        so inside our rolling window. `placedTimestamp` is also the exact instant
        (to the SECOND) `GetOrderDetails` keys on — the CSV's minute precision is
        not enough. Scoped to the vendors that actually have orders this sweep.
        """
        entity = self._global_entity_id(session)
        codes = [{"globalEntityId": entity, "vendorId": v} for v in vendor_ids]
        time_from = since.date().isoformat() + "T00:00:00.000Z"
        # `until` is the last day to include; make `to` exclusive-safe by covering
        # the whole day.
        time_to = (until.date() + timedelta(days=1)).isoformat() + "T00:00:00.000Z"
        out: dict[str, dict[str, Any]] = {}
        page_token: str | None = None
        for _ in range(_MAX_LIST_ORDERS_PAGES):
            pagination: dict[str, Any] = {"pageSize": _LIST_ORDERS_PAGE_SIZE}
            if page_token:
                pagination["pageToken"] = page_token
            data = await self._graphql(
                session,
                endpoint=_FINANCE_GRAPHQL,
                query=_LIST_ORDERS_QUERY,
                variables={
                    "params": {
                        "globalVendorCodes": codes,
                        "timeFrom": time_from,
                        "timeTo": time_to,
                        "pagination": pagination,
                    }
                },
                operation_name="ListOrders",
            )
            listing = (data.get("orders") or {}).get("listOrders") or {}
            for row in listing.get("orders") or []:
                oid = str(row.get("orderId") or "").strip()
                if not oid:
                    continue
                billing = row.get("billing") or {}
                out[oid] = {
                    "placed": str(row.get("placedTimestamp") or "").strip() or None,
                    "subtotal": _money(row.get("subtotal")),
                    "commission": _money(billing.get("commissionAmount")),
                    "net_revenue": _money(billing.get("netRevenue")),
                    "billable": str(row.get("billableStatus") or "").strip().upper()
                    == "BILLABLE",
                }
            page_token = (listing.get("nextPageToken") or "").strip() or None
            if not page_token:
                break
        return out

    @staticmethod
    def _fees_from_billing(billing: dict[str, Any]) -> dict[str, Decimal]:
        """The per-order fee columns from a `GetOrderDetails.billing` block.

        Every value is stored as a POSITIVE magnitude (as the CSV columns and the
        rest of `aggregator_order` do — the sign lives in the column's meaning,
        not the number). Only fields the marketplace actually reported are
        returned, so a null never overwrites a value a richer pull already stored.
        Marketing here is the Talabat-Pro/loyalty fee (a flat 4 AED on a Pro
        order), distinct from the percentage commission and payment fee.
        """
        payment = billing.get("payment") or {}
        expense = billing.get("expense") or {}
        revenue = billing.get("revenue") or {}
        marketing = revenue.get("marketingFees") or {}
        cancellation = expense.get("vendorCancellationFee") or {}

        def mag(value: Any) -> Decimal | None:
            parsed = _money(value)
            return abs(parsed) if parsed is not None else None

        fees: dict[str, Decimal] = {}
        for field_name, value in (
            ("commission_amount", mag(expense.get("commissionAmountGross"))),
            ("payment_fee", mag(payment.get("paymentFee"))),
            ("marketing_fee", mag(marketing.get("total"))),
            ("cancellation_fee", mag(cancellation.get("grossAmount"))),
            ("net_payable", _money(billing.get("estimatedVendorNetRevenue"))),
        ):
            if value is not None:
                fees[field_name] = value
        return fees

    async def _fetch_order_detail(
        self,
        session: LoadedSession,
        *,
        order_id: str,
        vendor_id: str,
        placed_timestamp: str,
    ) -> tuple[Decimal | None, list[StandardOrderItem], dict[str, Decimal]]:
        """`(orderValue, priced line items, fees)` from `GetOrderDetails`.

        Each line's price is `unitPrice` on the base item; a box's price sits on
        the parent item with its contents as zero-priced `options`, and a
        quantity modifier (e.g. "3 Pieces") carries the price on the option — the
        base item then being 0. Both reconstruct correctly via promote's existing
        `base_price + Σ(option price × qty)`, so both are represented as a base
        `StandardOrderItem` plus `StandardModifier` options.

        `fees` is the full per-order fee split (see `_fees_from_billing`), empty
        until the order is billed (`billingStatus == NOT_PAID` leaves every value
        null).
        """
        entity = self._global_entity_id(session)
        data = await self._graphql(
            session,
            endpoint=_FINANCE_GRAPHQL,
            query=_GET_ORDER_DETAILS_QUERY,
            variables={
                "params": {
                    "orderId": order_id,
                    "GlobalVendorCode": {
                        "globalEntityId": entity,
                        "vendorId": vendor_id,
                    },
                    "placedTimestamp": placed_timestamp,
                    "isBillingDataFlagEnabled": True,
                }
            },
            operation_name="GetOrderDetails",
        )
        detail = (data.get("orders") or {}).get("order") or {}
        order = detail.get("order") or {}
        fees = self._fees_from_billing(detail.get("billing") or {})
        order_value = _money(order.get("orderValue"))
        items: list[StandardOrderItem] = []
        for index, raw in enumerate(order.get("items") or [], start=1):
            name = str(raw.get("name") or "").strip() or None
            quantity = _money(raw.get("quantity")) or Decimal("1")
            unit_price = _money(raw.get("unitPrice")) or Decimal("0")
            modifiers: list[StandardModifier] = []
            for opt in raw.get("options") or []:
                opt_name = str(opt.get("name") or "").strip()
                if not opt_name:
                    continue
                modifiers.append(
                    StandardModifier(
                        name=opt_name,
                        quantity=_money(opt.get("quantity")) or Decimal("1"),
                        unit_price=_money(opt.get("unitPrice")) or Decimal("0"),
                    )
                )
            options_total = sum(
                ((m.unit_price or Decimal("0")) * m.quantity for m in modifiers),
                Decimal("0"),
            )
            line_total = (unit_price + options_total) * quantity
            items.append(
                StandardOrderItem(
                    source_key=f"{order_id}:{index}",
                    grain=GRAIN_LINE,
                    item_name=name,
                    quantity=quantity,
                    unit_price=unit_price + options_total,
                    gross_sales=line_total,
                    net_sales=line_total,
                    amount_is_known=True,
                    modifiers=modifiers,
                )
            )
        return order_value, items, fees

    @staticmethod
    def _list_order_fee_patches(
        orders: list[StandardOrder], meta: dict[str, dict[str, Any]]
    ) -> dict[str, dict[str, Decimal]]:
        """Fallback fee overlay from `ListOrders.billing`, as `{oid: {field: v}}`.

        The list carries only the two fees it answers directly — `commission_amount`
        (the cut) and `net_payable` (the vendor's estimated earnings), both exact
        and the whole point: the CSV leaves them 0.00. It does NOT split the
        payment fee / Pro-loyalty / wait-time components, so those come from the
        order detail (`_fetch_order_detail`). This overlay is the cheap floor that
        still lands commission + net when the detail fan-out is capped, fails, or
        is switched off. Unbilled orders carry no cut yet, so they are skipped.
        """
        patches: dict[str, dict[str, Decimal]] = {}
        if not meta:
            return patches
        for order in orders:
            if not order.external_order_id:
                continue
            row = meta.get(order.external_order_id)
            if not row:
                continue
            commission = row.get("commission")
            net = row.get("net_revenue")
            if commission is None or net is None:
                continue
            patches[order.external_order_id] = {
                "commission_amount": commission,
                "net_payable": net,
            }
        return patches

    @staticmethod
    def _fees_reconciled_to_net(order: StandardOrder) -> StandardOrder:
        """Book what Talabat deducted but did not itemise, so fees tie to its net.

        Talabat's own per-order net (`net_payable`, the "Estimated earnings") is
        the figure its payouts are made of: every Sept 2026 payout matched the sum
        of its orders' nets to the fils. The itemised fees do not always add up
        to it. On some orders the payment fee is reported before its 5% VAT (1.40
        on a 70 order whose net says 1.47 left), cash orders report no payment fee
        though the invoice bills "Cash Handling Charges", and the avoidable
        wait-time fee has no column of its own. Prod, Sept 2026: 140 orders, AED
        40.76 of deductions the P&L never saw.

        So on a billed, standing order the gap between the gross (less any refund)
        and fees + net is booked: the CSV's "Wait time fee" first, onto
        `cancellation_fee` (Talabat's other avoidable-delay penalty, a Misc fee in
        the P&L), and the rest onto `payment_fee`, where the August invoice puts
        the payment VAT and the cash handling. Talabat's net carries three
        decimals, so a gap within `_NET_RECONCILE_TOLERANCE` is rounding and is
        left alone, as is a gap the other way (fees above the net). A cancelled
        order is skipped: its settled net is the cancellation's outcome
        (`promote._cancellation_net`), not a sale's.
        """
        if (
            order.net_payable is None
            or order.commission_amount is None
            or order.gross_sales is None
            or (order.status or "").strip().lower() == "cancelled"
        ):
            return order
        payment = order.payment_fee or Decimal("0")
        cancellation = order.cancellation_fee or Decimal("0")
        gap = (
            order.gross_sales
            - (order.refund_amount or Decimal("0"))
            - order.commission_amount
            - (order.marketing_fee or Decimal("0"))
            - cancellation
            - payment
            - order.net_payable
        )
        if gap <= _NET_RECONCILE_TOLERANCE:
            return order
        wait = _money((order.raw or {}).get("Wait time fee")) or Decimal("0")
        wait = min(max(wait, Decimal("0")), gap)
        return replace(
            order,
            cancellation_fee=money(cancellation + wait),
            payment_fee=money(payment + gap - wait),
        )

    async def _enrich_orders(
        self,
        session: LoadedSession,
        orders: list[StandardOrder],
        *,
        since: datetime,
        until: datetime,
    ) -> list[StandardOrder]:
        """Overlay per-order fees, and real per-line prices, from the order detail.

        The Report Builder CSV ships the fee columns at 0.00 and omits per-line
        money; both are recovered from the marketplace's own order list/detail.

        FEES: `ListOrders.billing` gives commission + net for every billed order
        cheaply (one paged list). The FULL split — card payment fee, Talabat-Pro
        loyalty, avoidable-wait-time, cancellation — is only on `GetOrderDetails`,
        so we fan out to each BILLED order for the exact breakdown, falling back to
        the list's commission + net if a detail call is capped or fails. Fanning
        only to billed orders (the list already says which) keeps the count small:
        fees land the day after an order, so a sweep's freshest orders are skipped
        until they bill.

        PER-LINE PRICES: a MULTI-item order lands `amount_is_known=False`; for
        those the same detail call rebuilds priced lines, accepted only when they
        reconcile to BOTH the detail total and the CSV subtotal.

        The whole step is the single kill-switch `TALABAT_ORDER_DETAIL_ENRICH`
        (on by default) and capped by `_MAX_DETAIL_FETCHES`. Fail-soft throughout:
        any portal error leaves the CSV order untouched, so this never breaks the
        sales sweep.
        """
        if not settings.TALABAT_ORDER_DETAIL_ENRICH:
            return orders
        vendor_ids = sorted(
            {
                str(o.external_outlet_id)
                for o in orders
                if o.external_order_id and o.external_outlet_id
            }
        )
        if not vendor_ids:
            return orders
        try:
            meta = await self._list_orders_meta(
                session, vendor_ids=vendor_ids, since=since, until=until
            )
        except (AggregatorUnavailableError, AggregatorAuthError) as exc:
            logger.warning(
                "talabat order-list: ListOrders failed, skipping enrichment (%s)", exc
            )
            return orders

        # Cheap floor: commission + net for every billed order.
        fee_patches = self._list_order_fee_patches(orders, meta)

        replacements: dict[str, list[StandardOrderItem]] = {}
        # Fan out to billed orders (for the full fee split) and to any unpriced
        # order (for its line prices) — the union, so neither is starved.
        targets = [
            o
            for o in orders
            if o.external_order_id
            and o.external_outlet_id
            and (
                (meta.get(o.external_order_id) or {}).get("commission") is not None
                or any(not it.amount_is_known for it in o.items)
            )
        ]
        fetched = 0
        for order in targets:
            if fetched >= _MAX_DETAIL_FETCHES:
                logger.warning(
                    "talabat order-detail: hit fetch cap %s, leaving rest on CSV",
                    _MAX_DETAIL_FETCHES,
                )
                break
            placed = (meta.get(order.external_order_id) or {}).get("placed")
            if not placed:
                continue
            fetched += 1
            try:
                order_value, items, fees = await self._fetch_order_detail(
                    session,
                    order_id=order.external_order_id,
                    vendor_id=str(order.external_outlet_id),
                    placed_timestamp=placed,
                )
            except (AggregatorUnavailableError, AggregatorAuthError) as exc:
                logger.warning(
                    "talabat order-detail %s: fetch failed, keeping CSV (%s)",
                    order.external_order_id,
                    exc,
                )
                continue
            # Exact per-order fee split overrides the list's commission + net.
            if fees:
                fee_patches.setdefault(order.external_order_id, {}).update(fees)
            # Line-price rebuild — only for an unpriced order, and only when it
            # reconciles to the detail's own total AND the CSV subtotal.
            if not any(not it.amount_is_known for it in order.items):
                continue
            if not items or order_value is None:
                continue
            line_sum = sum(
                ((it.gross_sales or Decimal("0")) for it in items), Decimal("0")
            )
            if line_sum != order_value:
                logger.warning(
                    "talabat order-detail %s: line sum %s != orderValue %s, keeping CSV",
                    order.external_order_id,
                    line_sum,
                    order_value,
                )
                continue
            if order.gross_sales is not None and order_value != order.gross_sales:
                logger.warning(
                    "talabat order-detail %s: orderValue %s != CSV subtotal %s, keeping CSV",
                    order.external_order_id,
                    order_value,
                    order.gross_sales,
                )
                continue
            replacements[order.external_order_id] = items

        if not fee_patches and not replacements:
            return orders
        out: list[StandardOrder] = []
        for o in orders:
            oid = o.external_order_id or ""
            patch = fee_patches.get(oid)
            if (
                patch
                and patch.get("net_payable") == 0
                and (o.status or "").strip().lower() == "cancelled"
                and (o.net_payable or 0) > 0
            ):
                # The billing APIs report a rider-fault "Is Payable: no"
                # cancellation at earnings 0, like the CSV's own earnings column.
                # The compensation `_orders_from_csv` read off the payout is what
                # Talabat invoices (4720839603), so a 0 here must not erase it.
                patch = {**patch, "net_payable": o.net_payable}
            items = replacements.get(oid)
            if patch and items:
                out.append(replace(o, items=items, **patch))
            elif patch:
                out.append(replace(o, **patch))
            elif items:
                out.append(replace(o, items=items))
            else:
                out.append(o)
        return out

    async def _poll_export_ready(
        self, session: LoadedSession, *, export_id: str
    ) -> dict[str, Any]:
        """Poll `ListExports` until our export is completed (or terminally bad)."""
        entity = self._global_entity_id(session)
        deadline = asyncio.get_event_loop().time() + _EXPORT_POLL_TIMEOUT_SECONDS
        last: dict[str, Any] | None = None
        while asyncio.get_event_loop().time() < deadline:
            data = await self._graphql(
                session,
                endpoint=_ORDERS_GRAPHQL,
                query=_LIST_EXPORTS_QUERY,
                variables={
                    "input": {
                        "globalEntityId": entity,
                        "pagination": {"pageSize": 20, "sortOrder": "SORT_ORDER_DESC"},
                        "filter": {"exportType": []},
                    }
                },
                operation_name="ListExports",
            )
            exports = (data.get("listExports") or {}).get("exports") or []
            for export in exports:
                if not isinstance(export, dict) or export.get("exportId") != export_id:
                    continue
                last = export
                status = str(export.get("status") or "")
                if status == _EXPORT_STATUS_COMPLETED and export.get("downloadUrl"):
                    return export
                if status in _EXPORT_STATUS_TERMINAL_BAD:
                    raise AggregatorUnavailableError(
                        f"{self.channel} export {export_id} ended as {status}"
                    )
            await asyncio.sleep(_EXPORT_POLL_INTERVAL_SECONDS)
        raise AggregatorUnavailableError(
            f"{self.channel} export {export_id} did not finish in "
            f"{_EXPORT_POLL_TIMEOUT_SECONDS}s (last seen: {last})"
        )

    async def _download_csv(self, session: LoadedSession, download_url: str) -> str:
        """GET the completed export's CSV, replaying the bearer as the browser did."""
        token = self._access_token(session)
        headers = {"authorization": f"Bearer {token}"} if token else None
        response = await self.request_raw(
            session,
            "GET",
            download_url,
            headers=headers,
            timeout=_CSV_DOWNLOAD_TIMEOUT_SECONDS,
        )
        if self._is_auth_failure(response):
            # A 401/403 or a PerimeterX challenge on the download is a dead
            # session, not slowness — flip needs_bootstrap rather than loop.
            raise AggregatorAuthError(
                f"{self.channel} report download was challenged/blocked "
                "— session no longer authenticates"
            )
        status = getattr(response, "status_code", 0)
        if status >= 400:
            raise AggregatorUnavailableError(
                f"{self.channel} report download returned HTTP {status}"
            )
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray)):
            return bytes(content).decode("utf-8-sig", errors="replace")
        return str(getattr(response, "text", "") or "")

    def _orders_from_csv(self, csv_text: str) -> list[StandardOrder]:
        """Every order row in the export CSV, with its parsed line items.

        Columns and money mapping are ported from the exporter's
        `parse_talabat_order_details_csv` / `parse_talabat_order_items_csv`. The
        outlet is left as Talabat's own `Store ID` (the ingest resolves it to a
        branch via `aggregator_branch_map`), and — unlike the scraper, which
        dropped everything but `delivered` — all statuses are kept, verbatim, so
        cancellations remain in the sales truth for reconciliation.
        """
        reader = csv.DictReader(io.StringIO(csv_text))
        orders: list[StandardOrder] = []
        for csv_row in reader:
            row = _CsvRow(csv_row)
            external = (row.get("Order ID") or "").strip()
            if not external:
                continue
            placed_at = _parse_dt(row.get("Order received at"))
            status = _status_word(row.get("Order status"))
            subtotal = _money(row.get("Subtotal"))
            # Item-level reversal on a delivered order: when the customer reports a
            # missing/wrong item, Talabat refunds them and bills it back to the
            # vendor as an "Operational Charges" line. That money left the sale
            # after delivery, so carry it as the order's `refund_amount` — the
            # promote step books it onto `orders.refunded_amount`, which net
            # revenue already subtracts, so the gross the customer was charged
            # stays on the header while the net follows the ledger. Capped at the
            # subtotal so net never goes below zero.
            #
            # The other two columns are NOT refunds on a standing order (prod, all
            # five delivered orders with either, to 2026-10-30):
            # - "Vendor Refunds" is a refund TALABAT funded. It cuts the subtotal
            #   it reports by the refunded amount and pays that amount back to us,
            #   commission still on the full sale: 3946944067, a 70 sale reported
            #   as subtotal 40, commission 21, vendor refunds 30, payout 44.16 =
            #   40 - 21 - 0.84 - 4 + 30. So the sale is subtotal + vendor refunds
            #   and nothing came off it. Booked as a refund it cost the P&L 30
            #   Talabat had paid us.
            # - "Amount owed back to Talabat" is the shortfall of a negative payout
            #   (3959129572: net -8.79, owed back 8.79), not more money refunded.
            #   Added to the reversal it pushed that refund from 40 to the cap, 45.
            #
            # A *cancelled* order is different, and which way depends on whether it
            # was delivered first. Cancelled before delivery, its whole value goes
            # through the cancellation path, and the columns above mean other
            # things there. "Vendor Refunds" is compensation Talabat PAYS us (30% of
            # gross, equal to the payout), and "Amount owed back to Talabat" is its
            # commission clawback. Neither is money refunded to the customer, so
            # neither is a reversal (prod, every cancelled row to 2026-09-28).
            #
            # Cancelled *after* delivery is a customer dispute Talabat refunded
            # (AGG-20260925-081, AGG-20260927-016: delivered, then cancelled 1h40m
            # later, payout 0). A partial refund shows as Operational Charges below
            # the subtotal: that is the refund, and the order still stands. Anything
            # else is a full refund. `refund_amount` stays None and promote cancels
            # the order (`promote._refunded_after_delivery`).
            cancelled = (status or "").strip().lower() == "cancelled"
            operational = _money(row.get("Operational Charges")) or Decimal("0")
            if not cancelled:
                reversal = operational
                vendor_refunds = _money(row.get("Vendor Refunds")) or Decimal("0")
                if subtotal is not None and vendor_refunds > 0:
                    subtotal = subtotal + vendor_refunds
            elif _parse_dt(row.get("Delivered at")) is not None and (
                subtotal is None or operational < subtotal
            ):
                reversal = operational
            else:
                reversal = Decimal("0")
            refund_amount = (
                (min(reversal, subtotal) if subtotal is not None else reversal)
                if reversal > 0
                else None
            )
            # Talabat bills an order the day after the sale, and until then the
            # export ships every fee column, and the payout, as a literal 0.00. That
            # is "not billed yet", not "free". Booked as 0 it stamped the order with
            # no fee, so its Profit % read ~100% with no "fees pending" flag. It
            # also let a later export overwrite fees already stored, since ingest
            # only preserves None. The row says when it is billed: "Payment type"
            # (Cash / Online) is blank until billing and filled on every billed row,
            # cancellations included (prod, 1,097 orders, 2026-09-25). So until then
            # the fees are None (unknown). A billed 0, such as a cash order's
            # payment fee or a non-Pro order's marketing fee, stays 0.
            billed = bool((row.get("Payment type") or "").strip())

            def fee(*columns: str) -> Decimal | None:
                return _money(_first(row, *columns)) if billed else None

            # "Estimated earnings" first: it is the signed net. "Payout Amount"
            # is floored at 0.00 whenever Talabat pays nothing out: a cash order
            # the rider collected (earnings 86.18, payout 0), or a refund where
            # the shop owes Talabat its commission (earnings -33.08, payout 0).
            # Read first, it filed a charged cancellation as net 0, and the P&L
            # (`net_payable < 0`) left out the commission the shop really paid
            # (AGG-20260913-034).
            #
            # The one row where the payout is the truth: a rider-fault
            # cancellation Talabat marks "Is Payable: no". It still compensates
            # the shop 30% (Vendor Refunds = Payout Amount), but reports
            # earnings 0.00. Read as 0 it dropped money Talabat invoiced and
            # paid (4720839603: payout = vendor refunds, earnings 0.00, and its
            # invoice period came in above the orders' nets by that payout).
            net_payable = fee("Estimated earnings", "Payout Amount")
            payout = fee("Payout Amount")
            if cancelled and net_payable == 0 and payout is not None and payout > 0:
                net_payable = payout

            orders.append(
                StandardOrder(
                    external_order_id=external,
                    external_outlet_id=(row.get("Store ID") or "").strip() or None,
                    business_date=placed_at.date().isoformat() if placed_at else None,
                    placed_at=placed_at,
                    # The three moments promote dates its rungs by. Talabat was
                    # the only channel that never set them (0 of 361 orders), so
                    # its delivered/cancelled rungs were stamped at the placed
                    # time, and "cancelled after delivery" could not be seen.
                    accepted_at=_parse_dt(row.get("Accepted at")),
                    delivered_at=_parse_dt(row.get("Delivered at")),
                    cancelled_at=_parse_dt(row.get("Cancelled at")),
                    status=status,
                    status_events=_status_events_from_row(row),
                    currency="AED",
                    gross_sales=subtotal,
                    net_sales=subtotal,
                    commission_amount=fee("Commission"),
                    payment_fee=fee("Online Payment Fee"),
                    # The "Marketing Fees" column is the TALABAT PRO fee: a flat
                    # AED 4 the merchant pays on every Talabat Pro customer's order
                    # (funding their free delivery), 0 otherwise. It is a real
                    # merchant cost that reduces the payout, distinct from the
                    # percentage payment fee — carried on `marketing_fee` so the take
                    # and `OrderEconomics.net` both account for it. (The flat 4 also
                    # marks a Pro order — a cleaner signal than the delivery-fee proxy.)
                    marketing_fee=fee("Marketing Fees Total"),
                    # Talabat direct delivery: the vendor CSV carries no delivery
                    # fee column at all, so it stays unknown (None) rather than 0.
                    delivery_fee=None,
                    vat_amount=_money(_first(row, "Tax Amount", "Tax Charge")),
                    cancellation_fee=fee("Avoidable cancellation fee"),
                    net_payable=net_payable,
                    refund_amount=refund_amount,
                    # "Is Subscription Order" (Y/N) is Talabat Pro. Audited
                    # 2026-09-25 against the fee it drives: on 597 of 599 billed,
                    # delivered "Y" orders Talabat charged its 4 AED "Loyalty
                    # Charges - Pro Delivery Fee" (the 2 others were cash orders it
                    # waived), and on 0 of 462 "N" orders. Anything else is unknown.
                    # The 2026-10-05 export renamed it "Is Pro order", and it
                    # still drives the fee: 127 of 127 billed, delivered "Y"
                    # rows to 2026-10-10 were charged the 4 AED, 0 of 82 "N".
                    customer_is_member={"Y": True, "N": False}.get(
                        (_first(row, "Is Subscription Order", "Is Pro order") or "")
                        .strip()
                        .upper()
                    ),
                    items=self._items_from_row(row, external, subtotal),
                    raw=dict(row),
                )
            )
        return orders

    @staticmethod
    def _items_from_row(
        row: dict[str, Any], external_order_id: str, subtotal: Decimal | None
    ) -> list[StandardOrderItem]:
        """Line items parsed out of the CSV's free-text `Order Items` cell.

        The export gives per-line money only implicitly: when a row has exactly
        one item, that item's amount is the order subtotal; with several items
        the per-line split is unknown, so `amount_is_known` is False and the
        money is left null rather than guessed.

        Modifiers are extracted from the item name token via two patterns:
        - Trailing parenthetical: `"Burger (No pickle, Extra cheese)"`
        - Plus-addon chain:       `"Burger + Extra sauce"`

        When the Report Builder CSV carries a dedicated modifier column
        (`Modifier names` / `Modifiers` / `Add-ons`) and there is exactly one
        item in the order (so the column's text unambiguously belongs to it),
        that column takes priority over the free-text extraction.
        """
        parsed = _parse_items_text(row.get("Order Items"))
        known = len(parsed) == 1
        # Dedicated modifier column — only reliable when there's one item.
        col_mod_text: str | None = None
        if known:
            raw_col = _first(row, "Modifier names", "Modifiers", "Add-ons")
            if isinstance(raw_col, str) and raw_col.strip():
                col_mod_text = raw_col.strip()

        items: list[StandardOrderItem] = []
        for index, (quantity, raw_name) in enumerate(parsed, start=1):
            # Extract modifiers from the name token (parenthetical / + chain).
            name, free_mod_texts = _extract_item_modifiers(raw_name)
            if col_mod_text and known:
                # Column takes priority; split on comma/semicolon.
                mod_texts = [
                    s.strip() for s in re.split(r"[,;]+", col_mod_text) if s.strip()
                ]
            else:
                mod_texts = free_mod_texts

            modifiers = [
                StandardModifier(name=m, quantity=Decimal("1")) for m in mod_texts if m
            ]
            modifiers_text = raw_name if modifiers else None

            unit_price: Decimal | None = None
            if known and subtotal is not None and quantity:
                unit_price = subtotal / quantity
            items.append(
                StandardOrderItem(
                    source_key=f"{external_order_id}:{index}",
                    grain=GRAIN_LINE,
                    item_name=name,
                    quantity=quantity,
                    unit_price=unit_price,
                    gross_sales=subtotal if known else None,
                    net_sales=subtotal if known else None,
                    amount_is_known=known,
                    modifiers=modifiers,
                    modifiers_text=modifiers_text,
                )
            )
        return items

    # ── finance (statements + payouts as distinct surfaces) ───────────────────
    async def fetch_statements(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> StatementsResult:
        accounts = self._finance_accounts(session)
        if not accounts:
            raise AggregatorUnavailableError(
                f"{self.channel} session carries no finance accounts "
                "(tokens.finance_accounts) — cannot query statements"
            )
        from_date = _finance_from(since, until)
        to_date = until.date()
        statement_rows = await self._paginate_finance(
            session,
            accounts=accounts,
            from_date=from_date,
            to_date=to_date,
            query=_LIST_ADDITIONAL_STATEMENTS_QUERY,
            operation_name="ListAdditionalStatements",
            root_key="listAdditionalStatements",
            item_key="additionalStatements",
            date_keys=("statementDateFrom", "statementDateTo"),
        )
        statements: list[StandardStatement] = [
            s
            for s in (self._statement_from(r) for r in statement_rows)
            if s is not None
        ]
        # Attempt to enrich with the detailed xlsx bundle (per-order fee lines).
        # If the bulk download fails — a network blip, a missing permission, a
        # provider 5xx — we degrade gracefully: the metadata statements above are
        # still correct, but the per-order lines/fees are absent, so we flag that
        # in `truncation_note` rather than letting a metadata-only result pass for
        # a complete one. (A dead session raises AggregatorAuthError, which is not
        # caught here so it can flip needs_bootstrap.)
        truncation_note: str | None = None
        try:
            bundle_statements = await self._fetch_bundle_statements(
                session, accounts=accounts, from_date=from_date, to_date=to_date
            )
            statements.extend(bundle_statements)
        except AggregatorUnavailableError as exc:
            logger.warning(
                "%s bundle download skipped (%s); metadata statements only",
                self.channel,
                exc,
            )
            truncation_note = (
                "Talabat detailed statement bundle (xlsx) could not be "
                f"downloaded ({exc}); per-order statement lines and fee/VAT "
                "breakdowns are absent — the statements returned carry "
                "settlement metadata only."
            )
        # The `ListAdditionalStatements` feed is only Talabat's *adjustment*
        # statements and is usually empty; the primary settlement metadata lives
        # inside each payout's `invoices[]` (invoiceId/period/totalPayout). Derive a
        # statement per invoice so every payout has a statement to couple to — the
        # payments leg of the chain — deduped by id so a real additional-statement
        # or bundle row always wins over the derived one.
        seen = {s.statement_id for s in statements}
        for invoice in await self._payout_invoice_rows(
            session, accounts=accounts, from_date=from_date, to_date=to_date
        ):
            if invoice.statement_id not in seen:
                statements.append(await self._with_refund_charges(session, invoice))
                seen.add(invoice.statement_id)
        statements = await self._enrich_statements_with_attachment_lines(
            session, statements
        )
        if (
            truncation_note is None
            and statements
            and not any(
                line.grain == STATEMENT_GRAIN_ORDER
                for s in statements
                for line in s.lines
            )
        ):
            truncation_note = (
                "Talabat statements carry no per-order lines — the xlsx bundle "
                "and per-statement attachments were empty or unreadable."
            )
        return StatementsResult(statements=statements, truncation_note=truncation_note)

    async def _with_refund_charges(
        self, session: LoadedSession, invoice: StandardStatement
    ) -> StandardStatement:
        """The payout invoice with its `customerRefundCharges` as order-less
        `customer_refund` lines, dated at the end of the payout period.

        Talabat deducts "Order Compensation" (a flat 15.00 a time) from a payout
        and names no order — not on the credit note, the statement of account,
        the Detailed statement or the order export — so these are period-level
        refunds, which `period_refunds` hands to the P&L. Best-effort: a failed
        lookup keeps the invoice as it was."""
        raw = invoice.raw if isinstance(invoice.raw, dict) else {}
        invoice_id = str(raw.get("invoiceId") or "").strip()
        processed = _date_str(raw.get("processedDate"))
        account = raw.get("invoiceAccount")
        if not (invoice_id and processed and isinstance(account, dict)):
            return invoice
        try:
            data = await self._graphql(
                session,
                endpoint=_FINANCE_GRAPHQL,
                query=_INVOICE_DETAILS_QUERY,
                variables={
                    "params": {
                        "invoiceId": invoice_id,
                        "processedDate": processed,
                        "globalEntityId": self._global_entity_id(session),
                        "accounts": [
                            {k: v for k, v in account.items() if k != "__typename"}
                        ],
                    }
                },
                operation_name="getInvoiceDetails",
            )
        except AggregatorAuthError:
            raise
        except AggregatorUnavailableError as exc:
            logger.warning(
                "%s invoice %s breakdown skipped (%s)", self.channel, invoice_id, exc
            )
            return invoice
        breakdown = ((data.get("finances") or {}).get("getInvoiceDetails") or {}).get(
            "breakdown"
        ) or {}
        charges = (breakdown.get("customerRefundCharges") or {}).get("charges") or []
        line_date = invoice.period_end or processed
        lines = list(invoice.lines)
        for index, charge in enumerate(charges):
            if not isinstance(charge, dict):
                continue
            amount = _money(charge.get("amount"))
            if not amount:
                continue
            reason = str(charge.get("reason") or "Customer refund").strip()
            lines.append(
                StandardStatementLine(
                    source_key=f"{invoice_id}:customer_refund:{index}",
                    statement_id=invoice.statement_id,
                    line_date=line_date,
                    line_type="refund",
                    fee_category="customer_refund",
                    description=reason,
                    amount=-abs(amount),
                    currency=invoice.currency or "AED",
                    grain=STATEMENT_GRAIN_SUMMARY,
                )
            )
        return (
            replace(invoice, lines=lines)
            if len(lines) != len(invoice.lines)
            else invoice
        )

    async def _payout_invoice_rows(
        self,
        session: LoadedSession,
        *,
        accounts: list[dict[str, Any]],
        from_date: date,
        to_date: date,
    ) -> list[StandardStatement]:
        """A statement per invoice inside the `ListPayouts` rows.

        Each payout batches one or more invoices, and the invoice sub-object is the
        only place Talabat exposes primary settlement metadata over httpx. The
        derived statement's `payment_due_date` is the payout's own transfer date, so
        `link_statements_to_payouts`'s date roll-up couples it back to that payout.
        """
        rows = await self._paginate_finance(
            session,
            accounts=accounts,
            from_date=from_date,
            to_date=to_date,
            query=_LIST_PAYOUTS_QUERY,
            operation_name="ListPayouts",
            root_key="listPayouts",
            item_key="payouts",
            date_keys=("startDate", "endDate"),
        )
        out: list[StandardStatement] = []
        for row in rows:
            transfer_date = _date_str(_first(row, "at", "paymentDateLocal"))
            invoices = row.get("invoices")
            if not isinstance(invoices, list):
                continue
            for invoice in invoices:
                if not isinstance(invoice, dict):
                    continue
                invoice_id = str(invoice.get("invoiceId") or "").strip()
                if not invoice_id:
                    continue
                period = invoice.get("period") if isinstance(invoice, dict) else None
                period = period if isinstance(period, dict) else {}
                amount = _money(_first(invoice, "invoiceAmount", "totalPayout"))
                out.append(
                    StandardStatement(
                        statement_id=invoice_id,
                        period_start=_date_str(period.get("from")),
                        period_end=_date_str(period.get("to")),
                        payment_due_date=_date_str(invoice.get("processedDate"))
                        or transfer_date,
                        gross_sales=amount,
                        net_payable=amount,
                        currency=str(
                            _first(invoice, "invoiceCurrency", "currency") or "AED"
                        ),
                        raw=dict(invoice),
                    )
                )
        return out

    async def fetch_payouts(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> PayoutsResult:
        accounts = self._finance_accounts(session)
        if not accounts:
            raise AggregatorUnavailableError(
                f"{self.channel} session carries no finance accounts "
                "(tokens.finance_accounts) — cannot query payouts"
            )
        from_date = _finance_from(since, until)
        to_date = until.date()
        payout_rows = await self._paginate_finance(
            session,
            accounts=accounts,
            from_date=from_date,
            to_date=to_date,
            query=_LIST_PAYOUTS_QUERY,
            operation_name="ListPayouts",
            root_key="listPayouts",
            item_key="payouts",
            date_keys=("startDate", "endDate"),
        )
        payouts = [self._payout_from(r) for r in payout_rows]
        payouts = [p for p in payouts if p is not None]
        return PayoutsResult(payouts=payouts)

    async def _paginate_finance(
        self,
        session: LoadedSession,
        *,
        accounts: list[dict[str, Any]],
        from_date: date,
        to_date: date,
        query: str,
        operation_name: str,
        root_key: str,
        item_key: str,
        date_keys: tuple[str, str],
    ) -> list[dict[str, Any]]:
        """Walk a finance listing to exhaustion, deduping and token-loop-guarded.

        Ported from `_talabat_paginate_finance_rows`: it stops on an absent
        `nextPageToken`, on a token it has already followed, and on the hard page
        ceiling — any one of which prevents an infinite live-portal loop.
        """
        entity = self._global_entity_id(session)
        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        page_token: str | None = None
        for _ in range(_MAX_FINANCE_PAGES):
            pagination: dict[str, Any] = {"pageSize": _FINANCE_PAGE_SIZE}
            if page_token:
                pagination["pageToken"] = page_token
            params = {
                "globalEntityId": entity,
                "accounts": accounts,
                date_keys[0]: from_date.isoformat(),
                date_keys[1]: to_date.isoformat(),
                "filter": {},
                "pagination": pagination,
            }
            data = await self._graphql(
                session,
                endpoint=_FINANCE_GRAPHQL,
                query=query,
                variables={"params": params},
                operation_name=operation_name,
            )
            listing = (data.get("finances") or {}).get(root_key)
            if not isinstance(listing, dict):
                break
            for item in listing.get(item_key) or []:
                if not isinstance(item, dict):
                    continue
                row_id = str(_first(item, "payoutId", "statementId", "id") or id(item))
                if row_id not in seen_ids:
                    seen_ids.add(row_id)
                    rows.append(item)
            page_token = str(listing.get("nextPageToken") or "").strip() or None
            if not page_token or page_token in seen_tokens:
                break
            seen_tokens.add(page_token)
        return rows

    # ── statement bundle download + parse ────────────────────────────────────
    async def _fetch_bundle_statements(
        self,
        session: LoadedSession,
        *,
        accounts: list[dict[str, Any]],
        from_date: date,
        to_date: date,
    ) -> list[StandardStatement]:
        """Download the Talabat bulk statement zip and parse per-branch xlsx sheets.

        The portal's `bulkDownloadAdditionalStatements` GraphQL returns a
        pre-signed download URL for a zip that contains `Detailed_*.xlsx` files.
        httpx can fetch that URL with just the bearer token — no browser needed.
        If the file count exceeds the portal's direct-download limit the window
        is chunked into calendar months, matching the automation's behaviour.

        Raises `AggregatorUnavailableError` on any transport or API failure so
        the caller can degrade gracefully without dropping the metadata statements.
        """
        entity = self._global_entity_id(session)
        counts_data = await self._graphql(
            session,
            endpoint=_FINANCE_GRAPHQL,
            query=_BULK_STATEMENT_COUNTS_QUERY,
            variables={
                "params": {
                    "globalEntityId": entity,
                    "accounts": accounts,
                    "statementDateFrom": from_date.isoformat(),
                    "statementDateTo": to_date.isoformat(),
                    "filter": {},
                }
            },
            operation_name="GetBulkAdditionalStatementDownloadCounts",
        )
        counts_obj = (counts_data.get("finances") or {}).get(
            "getBulkAdditionalStatementDownloadCounts"
        ) or {}
        file_limits = counts_obj.get("fileLimits") or {}
        direct_limit = int(file_limits.get("directDownloadLimit") or 0)
        total_files = int(
            (counts_obj.get("fileCounts") or {}).get("totalFilesCount") or 0
        )
        windows = [(from_date, to_date)]
        if direct_limit and total_files > direct_limit:
            windows = _month_windows(from_date, to_date)
            logger.info(
                "%s chunking statement download into %d monthly windows "
                "(direct limit=%d, total=%d)",
                self.channel,
                len(windows),
                direct_limit,
                total_files,
            )

        all_statements: list[StandardStatement] = []
        for win_start, win_end in windows:
            url = await self._bundle_download_url(
                session, accounts=accounts, from_date=win_start, to_date=win_end
            )
            if not url:
                logger.debug(
                    "%s no bundle download URL for window %s – %s",
                    self.channel,
                    win_start,
                    win_end,
                )
                continue
            bundle_bytes = await self._download_bundle(session, url)
            parsed = self._parse_bundle_bytes(bundle_bytes)
            # Archive the downloaded zip (the VAT-claim source document) to R2 and
            # stamp the invoice fields onto every statement parsed out of it.
            # The archive is a blocking GCS upload — off the event loop.
            parsed = await asyncio.to_thread(
                self._archive_bundle,
                parsed,
                bundle_bytes,
                from_date=win_start,
                to_date=win_end,
            )
            logger.info(
                "%s bundle %s – %s: %d detailed statements",
                self.channel,
                win_start,
                win_end,
                len(parsed),
            )
            all_statements.extend(parsed)
        return all_statements

    def _archive_bundle(
        self,
        statements: list[StandardStatement],
        bundle_bytes: bytes,
        *,
        from_date: date,
        to_date: date,
    ) -> list[StandardStatement]:
        """Persist the statement zip to R2 and stamp the invoice fields on it.

        The zip is one physical document — the portal's own
        `additionalStatementsArchive_…zip` — covering every branch statement in
        the window, so each parsed statement points at the same archived object.

        `store_statement_invoice` returns None when R2 is unconfigured or the
        body is empty; then the statements are returned unchanged, still
        carrying their parsed totals and lines (archival is best-effort — it must
        never drop a statement). The same is true if the upload itself throws.
        """
        if not statements or not bundle_bytes:
            return statements
        from app.services.aggregators import statement_docs

        filename = (
            f"additionalStatementsArchive_{from_date.isoformat()}"
            f"_to_{to_date.isoformat()}.zip"
        )
        archive_id = f"bundle-{from_date.isoformat()}-{to_date.isoformat()}"
        try:
            stored = statement_docs.store_statement_invoice(
                channel=self.channel,
                statement_id=archive_id,
                filename=filename,
                body=bundle_bytes,
                content_type="application/zip",
            )
        except Exception:  # noqa: BLE001 - an archive failure must not drop lines
            logger.warning(
                "%s statement bundle archive failed for %s – %s; "
                "statements kept without an invoice document",
                self.channel,
                from_date,
                to_date,
                exc_info=True,
            )
            return statements
        if stored is None:
            return statements
        return [
            replace(
                stmt,
                invoice_object_key=stored.object_key,
                invoice_content_type=stored.content_type,
                invoice_original_filename=stored.original_filename,
                invoice_fetched_at=stored.fetched_at,
                invoice_attachments=stored.attachments,
            )
            for stmt in statements
        ]

    async def _bundle_download_url(
        self,
        session: LoadedSession,
        *,
        accounts: list[dict[str, Any]],
        from_date: date,
        to_date: date,
    ) -> str | None:
        """Request the bulk statement zip download URL for a single date window."""
        entity = self._global_entity_id(session)
        data = await self._graphql(
            session,
            endpoint=_FINANCE_GRAPHQL,
            query=_BULK_STATEMENT_DOWNLOAD_QUERY,
            variables={
                "params": {
                    "globalEntityId": entity,
                    "accounts": accounts,
                    "statementDateFrom": from_date.isoformat(),
                    "statementDateTo": to_date.isoformat(),
                    "filter": {},
                }
            },
            operation_name="RequestBulkDownloadAdditionalStatements",
        )
        url = str(
            (data.get("finances") or {})
            .get("bulkDownloadAdditionalStatements", {})
            .get("downloadUrl")
            or ""
        ).strip()
        return self._resolve_download_url(url) if url else None

    async def _download_bundle(
        self, session: LoadedSession, download_url: str
    ) -> bytes:
        """GET the bundle zip bytes, replaying the bearer as the browser did."""
        token = self._access_token(session)
        headers = {"authorization": f"Bearer {token}"} if token else None
        response = await self.request_raw(
            session,
            "GET",
            self._resolve_download_url(download_url),
            headers=headers,
            timeout=_CSV_DOWNLOAD_TIMEOUT_SECONDS,
        )
        if self._is_auth_failure(response):
            # A 401/403 or a PerimeterX challenge on the download is a dead
            # session, not slowness — flip needs_bootstrap rather than loop.
            raise AggregatorAuthError(
                f"{self.channel} bundle download was challenged/blocked "
                "— session no longer authenticates"
            )
        status = getattr(response, "status_code", 0)
        if status >= 400:
            raise AggregatorUnavailableError(
                f"{self.channel} bundle download returned HTTP {status}"
            )
        content = getattr(response, "content", None)
        if isinstance(content, (bytes, bytearray)):
            return bytes(content)
        raise AggregatorUnavailableError(
            f"{self.channel} bundle download returned no binary content"
        )

    @staticmethod
    def _resolve_download_url(url: str) -> str:
        """Absolute URL for a finance/menu attachment.

        GraphQL sometimes returns a relative vendor-api path. The menu reads
        already use that host; a relative GET against the GraphQL origin 404s
        and is how statement lines stayed empty.
        """
        value = (url or "").strip()
        if not value:
            return value
        if value.startswith("//"):
            return f"https:{value}"
        if value.startswith("http://") or value.startswith("https://"):
            return value
        if value.startswith("/"):
            return f"{_VENDOR_API_ORIGIN}{value}"
        return f"{_VENDOR_API_ORIGIN}/{value}"

    @staticmethod
    def _attachment_urls(raw: dict[str, Any] | None) -> list[str]:
        """Download URLs/paths off a ListAdditional or invoice row."""
        if not isinstance(raw, dict):
            return []
        atts = (
            raw.get("attachments")
            or raw.get("invoiceAttachments")
            or raw.get("payoutAttachments")
            or []
        )
        urls: list[str] = []
        if isinstance(atts, str) and atts.strip():
            return [atts.strip()]
        if not isinstance(atts, list):
            return []
        for item in atts:
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())
            elif isinstance(item, dict):
                path = item.get("path") or item.get("url") or item.get("downloadUrl")
                if path:
                    urls.append(str(path).strip())
        return urls

    @staticmethod
    def _as_bundle_zip(body: bytes) -> bytes:
        """A zip the existing Detailed_*.xlsx parser accepts.

        Per-statement attachments are often a lone xlsx; the bulk download is
        already a zip. Wrap the former so `_parse_bundle_bytes` is one parser.
        """
        if body[:2] == b"PK":
            return body
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr("Detailed_attachment.xlsx", body)
        return buf.getvalue()

    async def _attachment_download_url(
        self, session: LoadedSession, raw: dict[str, Any] | None, path: str
    ) -> str:
        """A downloadable URL for one attachment of a statement row.

        An absolute URL is used as given. A bare storage path is exchanged
        through `RequestStatements`, the way the portal's download button does
        it — fetching the path directly is what 404'd on every tax invoice,
        credit note and statement of account. Raises
        `AggregatorUnavailableError` when the row cannot be exchanged.
        """
        value = (path or "").strip()
        if value.startswith(("http://", "https://", "//")):
            return self._resolve_download_url(value)
        row = raw if isinstance(raw, dict) else {}
        statement_id = str(row.get("statementId") or "").strip()
        statement_type = str(row.get("statementType") or "").strip()
        day = _date_str(row.get("statementDate"))
        if not (statement_id and statement_type and day):
            raise AggregatorUnavailableError(
                f"{self.channel} attachment {value} has no statement to request it by"
            )
        data = await self._graphql(
            session,
            endpoint=_FINANCE_GRAPHQL,
            query=_STATEMENT_DOWNLOAD_QUERY,
            variables={
                "params": {
                    "statements": [
                        {"statementId": statement_id, "statementType": statement_type}
                    ],
                    "attachmentPaths": [value],
                    "globalEntityId": str(
                        row.get("globalEntityId") or self._global_entity_id(session)
                    ),
                    "statementDateFrom": day,
                    "statementDateTo": day,
                }
            },
            operation_name="RequestStatements",
        )
        url = str(
            (
                (data.get("finances") or {}).get("downloadAdditionalStatements") or {}
            ).get("downloadUrl")
            or ""
        ).strip()
        if not url:
            raise AggregatorUnavailableError(
                f"{self.channel} attachment {value}: no downloadUrl returned"
            )
        return self._resolve_download_url(url)

    def _archive_attachments(
        self, stmt: StandardStatement, documents: list[tuple[str, bytes, str]]
    ) -> StandardStatement:
        """Archive a statement's downloaded documents (its tax invoice, credit
        note, statement of account) as its invoice, the first as the primary and
        the rest as extras. Best-effort, like `_archive_bundle`: a failure keeps
        the statement without a document rather than dropping it."""
        if not documents or stmt.invoice_object_key:
            return stmt
        from app.services.aggregators import statement_docs

        (name, body, content_type), *extras = documents
        try:
            stored = statement_docs.store_statement_invoice(
                channel=self.channel,
                statement_id=stmt.statement_id,
                filename=name,
                body=body,
                content_type=content_type,
                extra_files=extras,
            )
        except Exception:  # noqa: BLE001 - an archive failure must not drop the row
            logger.warning(
                "%s statement %s attachment archive failed",
                self.channel,
                stmt.statement_id,
                exc_info=True,
            )
            return stmt
        if stored is None:
            return stmt
        return replace(
            stmt,
            invoice_object_key=stored.object_key,
            invoice_content_type=stored.content_type,
            invoice_original_filename=stored.original_filename,
            invoice_fetched_at=stored.fetched_at,
            invoice_attachments=stored.attachments,
        )

    async def _enrich_statements_with_attachment_lines(
        self, session: LoadedSession, statements: list[StandardStatement]
    ) -> list[StandardStatement]:
        """Fetch each statement's own attachments: archive its documents, and
        fill empty `lines` from a Detailed xlsx.

        A Detailed xlsx is the same per-order data the bulk bundle carries, under
        a different statement id, so it is parsed only when the bundle produced
        no lines in this pull — otherwise every order would be counted twice.
        Statements that already have lines are left alone. A failed attachment
        is skipped so one bad file cannot drop the metadata row.
        """
        bundle_has_lines = any(
            line.grain == STATEMENT_GRAIN_ORDER
            for stmt in statements
            for line in stmt.lines
        )
        out: list[StandardStatement] = []
        for stmt in statements:
            if stmt.lines:
                out.append(stmt)
                continue
            lines: list[StandardStatementLine] = []
            documents: list[tuple[str, bytes, str]] = []
            for path in self._attachment_urls(stmt.raw):
                is_sheet = path.lower().split("?")[0].endswith((".xlsx", ".zip"))
                if is_sheet and bundle_has_lines:
                    continue
                try:
                    url = await self._attachment_download_url(session, stmt.raw, path)
                    body = await self._download_bundle(session, url)
                    parsed = (
                        self._parse_bundle_bytes(self._as_bundle_zip(body))
                        if is_sheet
                        else []
                    )
                except AggregatorAuthError:
                    raise
                except AggregatorUnavailableError as exc:
                    logger.warning(
                        "%s attachment %s for %s skipped (%s)",
                        self.channel,
                        path,
                        stmt.statement_id,
                        exc,
                    )
                    continue
                if not is_sheet:
                    name = path.rsplit("/", 1)[-1] or f"{stmt.statement_id}.pdf"
                    kind = (
                        "application/pdf"
                        if body[:4] == b"%PDF"
                        else "application/octet-stream"
                    )
                    documents.append((name, body, kind))
                    continue
                for parsed_stmt in parsed:
                    for line in parsed_stmt.lines:
                        lines.append(
                            replace(
                                line,
                                statement_id=stmt.statement_id,
                                source_key=(f"{stmt.statement_id}:{line.source_key}"),
                            )
                        )
            enriched = replace(stmt, lines=lines) if lines else stmt
            # Blocking GCS uploads — off the event loop.
            out.append(
                await asyncio.to_thread(self._archive_attachments, enriched, documents)
            )
        return out

    @staticmethod
    def _parse_bundle_bytes(bundle_bytes: bytes) -> list[StandardStatement]:
        """Parse a Talabat statement zip bundle into per-branch StandardStatement objects.

        Each `Detailed_*.xlsx` inside the zip covers one billing period. Rows are
        per-order; we accumulate totals and per-order fee lines per branch, then
        emit one `StandardStatement` per branch with those lines attached.

        The statement_id uses `detailed-{start}-{end}-{branch}` — the same
        per-branch key the automation uses — so two branches in one period produce
        two distinct statements rather than one overwriting the other (see the
        automation comments on the unique-key bug that was fixed there).
        """
        statements: list[StandardStatement] = []
        try:
            archive = zipfile.ZipFile(io.BytesIO(bundle_bytes))
        except zipfile.BadZipFile as exc:
            raise AggregatorUnavailableError(
                f"Talabat bundle is not a valid zip: {exc}"
            ) from exc

        with archive:
            workbook_names = [
                name
                for name in archive.namelist()
                if name.lower().endswith(".xlsx") and "detailed_" in name.lower()
            ]
            for member_name in workbook_names:
                wb = load_workbook(
                    io.BytesIO(archive.read(member_name)),
                    data_only=True,
                    read_only=True,
                )
                sheet = wb[wb.sheetnames[0]]
                period_start, period_end = _bundle_period(sheet["A1"].value)

                header_map: dict[str, int] = {}
                header_row_idx: int | None = None
                for row_idx, row in enumerate(
                    sheet.iter_rows(min_row=1, max_row=10, values_only=True), start=1
                ):
                    cands = _bundle_headers(row)
                    if "Order Id" in cands and "Net Payment Per Order" in cands:
                        header_row_idx = row_idx
                        header_map = cands
                        break
                if header_row_idx is None:
                    logger.debug(
                        "Talabat bundle sheet %s: no recognisable header row",
                        member_name,
                    )
                    continue

                start_token = (
                    period_start.isoformat() if period_start else "unknown-start"
                )
                end_token = period_end.isoformat() if period_end else "unknown-end"

                # per_branch_totals[branch_id] = {gross_sales, net_payable, total_fees, total_vat}
                per_branch_totals: dict[str, dict[str, Decimal]] = {}
                per_branch_lines: dict[str, list[StandardStatementLine]] = {}

                for row in sheet.iter_rows(
                    min_row=header_row_idx + 1, values_only=True
                ):
                    order_id_raw = _bundle_cell(row, header_map, "Order Id")
                    if not _bundle_is_order_id(order_id_raw):
                        continue
                    external_order_id = _bundle_order_id_str(order_id_raw)
                    branch_id = str(
                        _bundle_cell(row, header_map, "Branch Id") or ""
                    ).strip()
                    branch_token = f"-{branch_id}" if branch_id else ""
                    statement_id = f"detailed-{start_token}-{end_token}{branch_token}"

                    # Parse line date
                    line_date_raw = _bundle_cell(row, header_map, "Date / Time")
                    line_date_str: str | None = None
                    if isinstance(line_date_raw, datetime):
                        line_date_str = line_date_raw.date().isoformat()
                    elif line_date_raw:
                        d = _parse_date(str(line_date_raw).split(" ")[0])
                        line_date_str = d.isoformat() if d else None

                    # Money helpers for this row
                    def m(col: str) -> Decimal:
                        return _bundle_money(row, header_map, col)

                    gross = m("SubTotal")
                    fee = (
                        m("Commission VAT Exclu.")
                        + m("Payment Handling Charges")
                        + m("Promotional Fees")
                        + m("Sponsored Deal Fees")
                        + m("Avoidable Wait Time Fee")
                        + m("Cost Per Order")
                        + m("GEM Fee")
                        + m("Loyalty Charges")
                    )
                    vat = (
                        m("Commission VAT")
                        + m("Payment Handling Charges VAT")
                        + m("Avoidable Wait Time Fee VAT")
                    )
                    net = m("Net Payment Per Order")

                    totals = per_branch_totals.setdefault(
                        branch_id,
                        {
                            "gross_sales": Decimal("0"),
                            "net_payable": Decimal("0"),
                            "total_fees": Decimal("0"),
                            "total_vat": Decimal("0"),
                        },
                    )
                    totals["gross_sales"] += gross
                    totals["total_fees"] += fee
                    totals["total_vat"] += vat
                    totals["net_payable"] += net

                    # Emit per-order fee lines (skip zero amounts)
                    lines_for_branch = per_branch_lines.setdefault(branch_id, [])
                    line_specs = [
                        ("gross_sales", "subtotal", gross),
                        ("fee", "commission", -abs(m("Commission VAT Exclu."))),
                        ("vat", "commission_vat", -abs(m("Commission VAT"))),
                        (
                            "fee",
                            "payment_handling",
                            -abs(m("Payment Handling Charges")),
                        ),
                        (
                            "vat",
                            "payment_handling_vat",
                            -abs(m("Payment Handling Charges VAT")),
                        ),
                        ("fee", "promotional_fees", -abs(m("Promotional Fees"))),
                        ("fee", "sponsored_deal_fees", -abs(m("Sponsored Deal Fees"))),
                        (
                            "fee",
                            "avoidable_wait_time_fee",
                            -abs(m("Avoidable Wait Time Fee")),
                        ),
                        (
                            "vat",
                            "avoidable_wait_time_fee_vat",
                            -abs(m("Avoidable Wait Time Fee VAT")),
                        ),
                        ("fee", "cost_per_order", -abs(m("Cost Per Order"))),
                        ("fee", "gem_fee", -abs(m("GEM Fee"))),
                        ("fee", "loyalty_charges", -abs(m("Loyalty Charges"))),
                        ("net_payable", "net_payable", net),
                    ]
                    for line_type, fee_category, amount in line_specs:
                        if amount == Decimal("0"):
                            continue
                        lines_for_branch.append(
                            StandardStatementLine(
                                source_key=f"{statement_id}:{external_order_id}:{fee_category}",
                                statement_id=statement_id,
                                external_order_id=external_order_id,
                                line_date=line_date_str,
                                line_type=line_type,
                                fee_category=fee_category,
                                description=(
                                    f"Talabat detailed statement {fee_category.replace('_', ' ')}"
                                ),
                                amount=amount,
                                currency="AED",
                            )
                        )

                for branch_id, totals in sorted(per_branch_totals.items()):
                    if totals["gross_sales"] == Decimal("0") and totals[
                        "net_payable"
                    ] == Decimal("0"):
                        continue
                    branch_token = f"-{branch_id}" if branch_id else ""
                    statement_id = f"detailed-{start_token}-{end_token}{branch_token}"
                    q = Decimal("0.01")
                    statements.append(
                        StandardStatement(
                            statement_id=statement_id,
                            period_start=period_start.isoformat()
                            if period_start
                            else None,
                            period_end=period_end.isoformat() if period_end else None,
                            payment_due_date=period_end.isoformat()
                            if period_end
                            else None,
                            gross_sales=totals["gross_sales"].quantize(q),
                            net_payable=totals["net_payable"].quantize(q),
                            total_fees=totals["total_fees"].quantize(q),
                            total_vat=totals["total_vat"].quantize(q),
                            currency="AED",
                            external_outlet_id=branch_id if branch_id else None,
                            lines=per_branch_lines.get(branch_id, []),
                        )
                    )

        return statements

    @staticmethod
    def _payout_from(row: dict[str, Any]) -> StandardPayout | None:
        """A `ListPayouts` row mapped to a payout — port of
        `normalize_talabat_graphql_payout_rows`."""
        payout_id = str(_first(row, "payoutId", "id") or "").strip()
        transfer_date = _date_str(_first(row, "at", "paymentDateLocal"))
        if not payout_id or not transfer_date:
            return None
        payment_reference = payout_id
        invoices = row.get("invoices")
        if isinstance(invoices, list) and invoices and isinstance(invoices[0], dict):
            invoice_id = str(invoices[0].get("invoiceId") or "").strip()
            if invoice_id:
                payment_reference = invoice_id
        status = str(_first(row, "status", "payoutStatus") or "").lower() or None
        return StandardPayout(
            transfer_id=payout_id,
            transfer_date=transfer_date,
            payment_due_date=transfer_date,
            transfer_amount=_money(_first(row, "payoutAmount", "netPayout")),
            transfer_status=status,
            payment_reference=payment_reference,
            currency=str(_first(row, "payoutCurrency", "currency") or "AED"),
        )

    @staticmethod
    def _statement_from(row: dict[str, Any]) -> StandardStatement | None:
        """A `ListAdditionalStatements` row mapped to a statement — port of
        `normalize_talabat_graphql_statement_rows`.

        This is the settlement *metadata* (id, date, gross). Per-order fee
        lines come from the row's `attachments` and/or the bulk xlsx bundle,
        both wired in `fetch_statements` via `_parse_bundle_bytes`.
        """
        statement_id = str(row.get("statementId") or "").strip()
        statement_date = _date_str(row.get("statementDate"))
        if not statement_id or not statement_date:
            return None
        gross = _money(row.get("amountGross"))
        return StandardStatement(
            statement_id=statement_id,
            period_end=statement_date,
            payment_due_date=statement_date,
            gross_sales=gross,
            net_payable=gross,
            currency=str(row.get("currency") or "AED"),
            raw=dict(row),
        )


#: The module-level singleton, matching the careem/grubops/foodics providers —
#: stateless (the session is passed per call), so sharing it is free.
provider = TalabatClient()
