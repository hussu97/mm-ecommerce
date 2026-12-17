"""noon Food — dual-source sales: OMS (near-realtime items) + RMS (settled fees).

Ported from the Playwright exporter the bootstrap used to drive by hand. The
browser is only there to solve the login (email OTP + a passkey nag) and to run
Akamai's sensor; once a session is captured, every read here is a plain request
the console's own SPA makes — so the hourly path never opens a browser.

**Where the reads come from.**

*OMS* (`restaurant-orders.noon.partners`):
  `POST /_oms/order/panel/history` — near-realtime per-order JSON with item
  lines, modifier quantities, and outlet/customer timing. Paginated at
  `_OMS_PAGE_SIZE` per page, capped at `_OMS_MAX_PAGES` total pages (≈1 000
  orders). Orders whose `createdAt` falls outside the `since`/`until` window are
  discarded in Python. If the OMS call fails (auth or unavailability), `fetch_sales`
  falls back to RMS-only with a truncation note — the nightly ingest keeps running.

*RMS* (`restaurant.noon.partners`):
  Two surfaces:
  - *Order-level statement*: `POST /_food-restaurant/finance/statement/orders`
    with `{"statementNrList": [...]}`. CSV of every settled order — the source of
    truth for fees (commission, payment, delivery, VAT) and `statement_id`.
  - *Wallet tabs*: `POST /_food-restaurant/finance/wallet` with
    `{"entryType": "statement" | "payment"}`. Used to discover which statement
    reference numbers to query, and by `fetch_statements` / `fetch_payouts`.

**Merge strategy.** `fetch_sales` reads both sources for the window and merges
by `external_order_id`: OMS contributes `items`, `placed_at`/`accepted_at`/
`delivered_at`, `external_outlet_id`, and the outlet-subtotal money fields; RMS
fills `commission_amount`, per-fee fields, `vat_amount`, `net_payable`, and
`statement_id`. OMS-only orders (not yet settled) are returned with fee fields
as None. RMS-only orders (settled before / outside the OMS cap) carry no items.

**Modifier quantities.** OMS items carry modifiers as a nested qty map
`{MDxxx: {Ixxx: qty}}`. `expand_modifiers` expands this into `StandardModifier`
rows with the option code as `name` and `external_ref`, and the true qty — never
`json.dumps`.

**Identity (`n-restaurantcode` / `x-project` / `x-locale`).** Shared by both
hosts. Read from `session.tokens` first, then `session.header_profile`, then
`en-ae` for the locale. Not pinned to one outlet.

**Anti-bot.** Both hosts sit behind Akamai Bot Manager (`bm_sv` cookie, scoped
to `.noon.partners` so it covers both). `uses_tls_impersonation` is set;
`_is_auth_failure` reads the body for the "Access Denied / Reference #" deny
page. A block is an auth failure, never a transient retry.

Money is `Decimal | None`: None means "noon did not say", not zero. `commission_amount`
is derived from `fees_exc_vat` minus the itemised fees; None when `fees_exc_vat`
is absent. Every RMS record keeps its `raw`; OMS items keep their source order.

**Which fees are per order, and their VAT.** Every merchant fee noon bills per
order is itemised on the RMS order row, VAT-exclusive: `lead_generation_fee`
(the commission), `payment_fee` (2% of the order, every payment method) and
`cancellation_fee` (on an outlet-caused cancellation), plus
`long_distance_fee_mp` / `discount_service_fee` / `delivery_discount_fee`, zero on
every order so far. `total_vat` is the 5% VAT **on those fees** (e.g. fees 10.80
→ 0.54) — not the sale's VAT. The statement's Tax Invoice (`statement/overview`)
is exactly those per-order rows summed, so the payment and cancellation fees are
booked on the order and never again as statement-level charges. Only two
charges are genuinely statement-level: the monthly platform fee and the monthly
long-distance fee, which the order rows never carry. We store every fee
VAT-inclusive (×1.05, `_fee_incl_vat`), and consumers take the VAT back out as
5/105.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.core.config import settings
from app.core.money import money as _money
from app.models.aggregator import CHANNEL_NOON, STATEMENT_GRAIN_SUMMARY
from app.services.aggregators.modifiers import expand_modifiers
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
from app.services.aggregators.statement_docs import store_statement_invoice
from app.services.providers._agg_parse import first_present as _first
from app.services.providers._agg_parse import parse_money as _num
from app.services.providers.aggregator_base import (
    AggregatorAuthError,
    AggregatorUnavailableError,
    BaseAggregatorClient,
)

logger = logging.getLogger(__name__)

#: UAE VAT on noon's per-order fees. noon reports them VAT-exclusive; this grosses
#: them up so commission, payment and cancellation fees are VAT-inclusive like the
#: other channels and like the `orders.*_fee` contract. noon exposes no per-fee VAT
#: in this feed (only the sale's `total_vat`), so the flat 5% is the basis.
_FEE_VAT_RATE = Decimal("0.05")


def _fee_incl_vat(value: Decimal | None) -> Decimal | None:
    """A noon per-order fee grossed up to VAT-inclusive, None-preserving.

    The same treatment `_commission_from` gives commission, applied to the
    itemised payment / cancellation fees so they too land VAT-inclusive on the
    order — `OrderEconomics.net` subtracts them verbatim as the real cost, and
    booking them ex-VAT understated noon's take by the 5% fee VAT. None stays
    None (unknown, not zero)."""
    if value is None:
        return None
    return _money(value * (Decimal(1) + _FEE_VAT_RATE))


_RMS = "https://restaurant.noon.partners"
_ORDER_STATEMENT_URL = f"{_RMS}/_food-restaurant/finance/statement/orders"
_WALLET_URL = f"{_RMS}/_food-restaurant/finance/wallet"
#: Per-statement Tax Invoice breakdown (feeName / priceExclVat / vatAmount /
#: priceInclVat per fee). Carries the STATEMENT-LEVEL fees — the platform fee —
#: that the per-order settlement feed never attributes to an order.
_STATEMENT_OVERVIEW_URL = f"{_RMS}/_food-restaurant/finance/statement/overview"
_DEFAULT_LOCALE = "en-ae"

_OMS = "https://restaurant-orders.noon.partners"
_OMS_HISTORY_URL = f"{_OMS}/_oms/order/panel/history"
#: Orders per OMS page. 100 matches the console's own page size — but noon
#: ignores it: measured 2026-12-15, every call returns the newest 1 000 orders
#: (~two months) as one page (`pages=1`), and date/year filters in the body are
#: ignored too. The loop below still honours `pages` in case that changes.
_OMS_PAGE_SIZE = 100
#: Hard cap: fetch at most this many pages (≈1 000 orders) per `fetch_sales` call.
#: If `data.pages` exceeds this, a truncation note is added to the result.
_OMS_MAX_PAGES = 10
#: The OMS history call's own timeout. That 1 000-order answer takes noon 10–17 s
#: to build (the network leg is ~0.3 s; even a 404 on that host takes ~9 s), so the
#: shared 20 s `AGGREGATOR_TIMEOUT_SECONDS` sat right on its edge: in the busy
#: afternoon/evening it tipped over on 5–10 sweeps a day, each of which then wrote
#: no new orders. DSO has no GrubOps feed, so its noon orders reached MM hours late
#: (AGG-20261214-054/-055, ~3.5 h). The sweep holds no DB connection while it
#: fetches, so waiting longer costs nothing but the wait.
_OMS_TIMEOUT_SECONDS = 60.0
#: One more try after a transient (timeout / 5xx) OMS failure, after this pause.
#: Auth failures are not retried — they need a browser, not a second request.
_OMS_RETRY_DELAY_SECONDS = 5.0


def _publication_since(since: datetime) -> datetime:
    """Earliest date for wallet statement/payment discovery (weekly publish grain).

    Noon publishes wallet statements roughly weekly (~7–8 days between refs), and
    the shared daily ingest lookback is 1 day — which almost always contains no
    statement *publication* date, so a nightly finance pass looked empty even
    though the restaurant traded. `AGGREGATOR_NOON_PUBLICATION_LOOKBACK_DAYS`
    widens discovery to cover at least one publish cycle; upserts stay idempotent.
    """
    days = max(settings.AGGREGATOR_NOON_PUBLICATION_LOOKBACK_DAYS - 1, 0)
    return since - timedelta(days=days)


#: Distinctive phrases from an Akamai Bot Manager deny page. Kept narrow so a
#: legitimate JSON/CSV settlement body never trips them.
_AKAMAI_MARKERS = (
    "access denied",
    "reference #",
    "akamaighost",
    "errors.edgesuite.net",
    "you don't have permission to access",
)


def _abs(value: Decimal | None) -> Decimal | None:
    """`abs`, but None-preserving — an unknown fee stays unknown."""
    return abs(value) if value is not None else None


def _str_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _name_noon_modifier(
    mod: StandardModifier, item_lookup: dict[str, dict[str, Any]]
) -> StandardModifier:
    """Give a coded noon modifier its human name from the order's ``menuInfo``.

    noon's OMS modifier map is keyed by item code, so an expanded option arrives
    named like its ``external_ref`` ("I926940603A"). The chosen picks are menu
    items in their own right, so their names live in ``menuInfo.items``; resolve
    the code to that name so it can match a catalogue option. The code is kept as
    ``external_ref``. A no-op when the code is absent from ``menuInfo`` (leaves
    the option for an ``external_item_map`` row / proposal, as before).
    """
    code = mod.external_ref or mod.name
    menu_item = item_lookup.get(str(code)) if code else None
    if not menu_item:
        return mod
    human = str(
        menu_item.get("name")
        or menu_item.get("nameEn")
        or menu_item.get("nameAr")
        or ""
    ).strip()
    if not human or human == mod.name:
        return mod
    return replace(mod, name=human)


def _agent_str(value: Any) -> str | None:
    """A delivery-agent string, or None. Like `_str_or_none`, but also treats
    noon's `UNKNOWN` placeholder as absent — the OMS panel fills an unassigned
    rider's `daName`/`daPhone`/status with that literal, and it is not a value."""
    text = _str_or_none(value)
    if text is None or text.upper() == "UNKNOWN":
        return None
    return text


def _coordinate_degrees(value: Any) -> float | None:
    """Normalise noon's decimal-degree or E7 integer coordinate encoding.

    OMS currently returns customerInfo.addressLat/addressLng as E7 integers
    (for example ``250045035`` means ``25.0045035``), while historic payloads
    and test fixtures use ordinary decimal degrees. Magnitude, not endpoint,
    determines the format: neither a latitude nor longitude in decimal degrees
    can exceed 180.
    """
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if abs(number) > 180:
        number /= Decimal("10000000")
    return float(number)


def _customer_address_from(info: dict[str, Any]) -> dict[str, Any] | None:
    """The end-customer's delivery address from OMS `customerInfo`, as the
    `{"area":..., "city":..., "street":..., "lat":..., "lng":...}` shape the
    ingest stores. None/empty parts are dropped, so an order noon only geocoded
    (lat/lng, no text) still carries its coordinates and a fully masked address
    collapses to None rather than a dict of nulls."""
    if not isinstance(info, dict):
        return None
    candidates = {
        "area": _str_or_none(info.get("addressArea")),
        "city": _str_or_none(info.get("addressCity")),
        "street": _str_or_none(info.get("addressStreet")),
        "lat": _coordinate_degrees(info.get("addressLat")),
        "lng": _coordinate_degrees(info.get("addressLng")),
    }
    address = {k: v for k, v in candidates.items() if v not in (None, "")}
    return address or None


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _parse_datetime(value: Any) -> datetime | None:
    """ISO-8601 datetime string → datetime, or None. Naive strings stay naive."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _entry_type(row: dict[str, Any]) -> str:
    value = _first(row, "entry_type", "entryType", "type")
    return str(value).strip().lower() if value is not None else ""


def _row_date(row: dict[str, Any]) -> date | None:
    return _parse_date(
        _first(row, "date", "entry_date", "entryDate", "createdAt", "statementDate")
    )


def _in_window(day: date | None, since: datetime, until: datetime) -> bool:
    return day is not None and since.date() <= day <= until.date()


def _order_business_date(order: StandardOrder) -> date | None:
    """The order's Dubai business date as a `date`, from its ISO `business_date`."""
    if not order.business_date:
        return None
    try:
        return date.fromisoformat(order.business_date)
    except (TypeError, ValueError):
        return None


def _rows_from_csv(text: str) -> list[dict[str, str]]:
    """CSV → list of stripped dicts. The shape "Export Current View" produces."""
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, str]] = []
    for row in reader:
        rows.append(
            {
                key.strip(): (value or "").strip().strip('"')
                for key, value in row.items()
                if key is not None
            }
        )
    return rows


def _rows_from_json(text: str) -> list[dict[str, Any]]:
    """JSON → list of dicts — a defensive fallback for the day an endpoint hands
    back its data as JSON rather than the CSV the browser downloaded."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if isinstance(data, list):
        candidates: Any = data
    elif isinstance(data, dict):
        candidates = None
        for key in ("data", "rows", "entries", "results", "items", "list", "lines"):
            value = data.get(key)
            if isinstance(value, list):
                candidates = value
                break
        if candidates is None and isinstance(data.get("data"), dict):
            inner = data["data"]
            for key in ("rows", "entries", "results", "items", "list", "lines"):
                value = inner.get(key)
                if isinstance(value, list):
                    candidates = value
                    break
        candidates = candidates or []
    else:
        candidates = []
    return [row for row in candidates if isinstance(row, dict)]


def _parse_tabular(text: str) -> list[dict[str, Any]]:
    """The endpoints answer CSV; accept a JSON body too, so a served-shape change
    degrades to a mapping miss (empty rows) rather than a crash."""
    stripped = (text or "").strip()
    if not stripped or stripped == "[]":
        return []
    if stripped[0] in "[{":
        return _rows_from_json(stripped)
    return _rows_from_csv(stripped)


def _truncation_note(rows: list[dict[str, Any]], since: datetime) -> str | None:
    """A note when the wallet's "current view" starts newer than the requested
    window — its cap may have dropped earlier in-window entries."""
    dates = [day for row in rows if (day := _row_date(row))]
    if not dates:
        return None
    oldest = min(dates)
    if oldest > since.date():
        return (
            f"noon wallet export returned entries only back to {oldest.isoformat()}, "
            f"newer than the requested start {since.date().isoformat()}; the wallet "
            "'current view' may be capped, so earlier in-window entries could be missing."
        )
    return None


def _merge_oms_into_rms(oms: StandardOrder, rms: StandardOrder) -> StandardOrder:
    """Merge an OMS order (items/timing) with a matching RMS order (settled fees).

    OMS is the primary source for: items, timestamps, external_outlet_id, and
    the outlet-subtotal money (gross_sales / net_sales as a fallback when RMS
    carries no value).  RMS is authoritative for the settlement layer:
    commission_amount, payment/delivery/vat/cancellation fees, net_payable, and
    statement_id.  The `coalesce(rms, oms)` rule mirrors what the ingest's
    `_PRESERVE_IF_NULL` would do across two separate passes, but collapses them
    into a single upsert so the row is complete on arrival.

    Both sources now define gross_sales the same way — the realised outlet
    subtotal net of *merchant-funded* promotions, and 0 for a cancelled order
    (see `_order_from` / `_order_from_oms`) — so which one wins only decides
    whose (equal) figure is stored.  A post-delivery outlet adjustment (a
    goodwill/quality credit) is carried as `refund_amount`, not netted out of
    gross, mirroring the Talabat partial-refund treatment.
    """
    return StandardOrder(
        external_order_id=rms.external_order_id,
        # The short customer code lives on the OMS order; RMS rarely carries it.
        display_ref=oms.display_ref or rms.display_ref,
        external_outlet_id=rms.external_outlet_id or oms.external_outlet_id,
        business_date=rms.business_date or oms.business_date,
        placed_at=oms.placed_at or rms.placed_at,
        accepted_at=oms.accepted_at or rms.accepted_at,
        delivered_at=oms.delivered_at or rms.delivered_at,
        cancelled_at=oms.cancelled_at or rms.cancelled_at,
        status=rms.status or oms.status,
        currency=rms.currency or oms.currency,
        customer_name=oms.customer_name,
        customer_phone=oms.customer_phone,
        # Address, rider and the status trace are OMS-only (RMS drops them).
        customer_address=oms.customer_address,
        driver_name=oms.driver_name,
        driver_phone=oms.driver_phone,
        driver_status=oms.driver_status,
        status_events=oms.status_events,
        gross_sales=rms.gross_sales if rms.gross_sales is not None else oms.gross_sales,
        net_sales=rms.net_sales if rms.net_sales is not None else oms.net_sales,
        commission_amount=rms.commission_amount,
        payment_fee=rms.payment_fee if rms.payment_fee is not None else oms.payment_fee,
        delivery_fee=rms.delivery_fee
        if rms.delivery_fee is not None
        else oms.delivery_fee,
        vat_amount=rms.vat_amount,
        cancellation_fee=rms.cancellation_fee,
        refund_amount=rms.refund_amount
        if rms.refund_amount is not None
        else oms.refund_amount,
        net_payable=rms.net_payable if rms.net_payable is not None else oms.net_payable,
        statement_id=rms.statement_id,
        items=oms.items,
        raw=oms.raw,
    )


class NoonClient(BaseAggregatorClient):
    channel = CHANNEL_NOON
    #: Akamai fingerprints the TLS ClientHello, so a plain Python handshake is
    #: flagged even with perfect cookies — the base sends a Chrome ClientHello.
    uses_tls_impersonation = True

    # ── identity / scoping ──────────────────────────────────────────────────
    def _rms_context(self, session: LoadedSession) -> tuple[str, str, str]:
        """`(restaurant_code, project, locale)` for the RMS headers.

        Read generically — `session.tokens` first, then the verbatim header
        profile the browser sent, then `en-ae` for the locale. Never pinned to
        one outlet: a second restaurant is a different captured session.
        """
        tokens = session.tokens or {}
        profile = session.header_profile or {}
        code = (
            tokens.get("restaurant_code")
            or tokens.get("n-restaurantcode")
            or tokens.get("restaurant_id")
            or profile.get("n-restaurantcode")
        )
        project = (
            tokens.get("project")
            or tokens.get("x-project")
            or tokens.get("project_id")
            or profile.get("x-project")
        )
        locale = (
            tokens.get("locale")
            or tokens.get("x-locale")
            or profile.get("x-locale")
            or _DEFAULT_LOCALE
        )
        if not code or not project:
            # Not transient and not a dead cookie — the capture is incomplete, so
            # only a fresh bootstrap that stashes the identity can fix it.
            raise AggregatorAuthError(
                f"{self.channel} session is missing the restaurant code / project "
                "needed to scope RMS calls — re-bootstrap to capture them"
            )
        return str(code), str(project), str(locale)

    def _rms_headers(self, session: LoadedSession) -> dict[str, str]:
        code, project, locale = self._rms_context(session)
        return {
            "accept": "application/json, text/plain, */*",
            "content-type": "application/json",
            "n-restaurantcode": code,
            "x-locale": locale,
            "x-platform": "web",
            "x-project": project,
        }

    # ── menu (catalog sync) ──────────────────────────────────────────────────
    # Verified live from the VM session 2026-09-01, RMS on _RMS with the same
    # `n-restaurantcode`/`x-project` headers the finance reads use:
    #   GET  /_food-restaurant/menu/list -> {data:[{menuCode, menuName, itemCount,
    #        restaurantCode}]}  (the "Ext. grubtech" menus are the Foodics-fed ones)
    #   POST /_food-restaurant/menu/details {menuCode} -> {data:{items:[{itemCode,
    #        nameEn, nameAr, price, isActive, isOos, categoryCode, modifiers,
    #        itemType}], categories:[{categoryCode, nameEn, items:[itemCode]}]}}

    async def list_menus(self, session: LoadedSession) -> Any:
        return await self.request_json(
            session,
            "GET",
            f"{_RMS}/_food-restaurant/menu/list",
            headers=self._rms_headers(session),
        )

    async def get_menu_details(self, session: LoadedSession, menu_code: str) -> Any:
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/details",
            headers=self._rms_headers(session),
            json_body={"menuCode": menu_code},
        )

    # ── hours (catalog sync) ─────────────────────────────────────────────────
    # Verified live 2026-09-01 from the portal: the outlet detail carries the
    # weekly schedule. POST /_food-restaurant/restaurant/outlet/details
    # {outletCode, version:0} -> data.schedule.periods:
    #   {"0,1,2,3":[["08:00:00","22:00:00"]], "4":[["12:01:00","22:00:00"]], ...}
    # Keys are day indices (comma-joined for shared schedules); the response's own
    # `periodsDesc` proves the origin — day 0=Mon … 6=Sun.
    async def get_outlet_details(self, session: LoadedSession, outlet_code: str) -> Any:
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/restaurant/outlet/details",
            headers=self._rms_headers(session),
            json_body={"outletCode": outlet_code, "version": 0},
        )

    async def save_outlet_schedule(
        self, session: LoadedSession, outlet_code: str, schedule: dict[str, Any]
    ) -> Any:
        """Persist an outlet's weekly schedule.

        Captured live 2026-09-05 from the Opening Hours editor: the save is
        `POST /_food-restaurant/restaurant/outlet/edit/bulk` with body
        `{"outlets":[{"outletCode":<code>,"schedule":{"periods":{…},"periodsDesc":""}}]}`
        — NOT `/outlet/save` (that 404s). `periods` is keyed by day-index 0=Mon…6=Sun,
        each `[[ "HH:MM:SS", "HH:MM:SS" ]]`. `periodsDesc` is required (empty string).
        Live writes are behind `CATALOG_SYNC_ENABLED` and default dry-run.
        """
        sched = {**schedule}
        sched.setdefault("periodsDesc", "")
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/restaurant/outlet/edit/bulk",
            headers=self._rms_headers(session),
            json_body={"outlets": [{"outletCode": outlet_code, "schedule": sched}]},
        )

    # ── menu create/delete (catalog sync writer) ─────────────────────────────
    # VERIFIED live by a controlled create-then-delete on the MM menu 2026-09-01:
    # noon's menu is per-item (NOT a whole-document rewrite as first assumed).
    #   POST /_food-restaurant/menu/item/create
    #     {menuCode, itemType:"main", nameEn, nameAr, price, categoryCode, isActive}
    #     -> {status:"success", data:{…menu…}}  (created off-shelf when isActive=false)
    #   POST /_food-restaurant/menu/item/delete {menuCode, itemCode}
    #     -> {status:"success"}  (needs the n-restaurantcode header, which _rms_headers
    #        supplies; the create tolerates its absence but delete does not)
    # Only reached behind CATALOG_SYNC_ENABLED.
    async def create_menu_item(
        self,
        session: LoadedSession,
        *,
        menu_code: str,
        name: str,
        category_code: str,
        price: Any,
        name_ar: str | None = None,
        active: bool = False,
        modifiers: list[str] | None = None,
    ) -> Any:
        """Create one item on a noon menu. Off-shelf (`isActive=false`) by default so
        a sync never makes an item live before review. `modifiers` is the list of
        menu-level modifier codes (`MD…`) the item offers — a sized item is price 0
        with its size group here (the console's own item create carries the same
        `modifiers` key)."""
        body: dict[str, Any] = {
            "menuCode": menu_code,
            "itemType": "main",
            "nameEn": name,
            "nameAr": name_ar or name,
            # float at the wire boundary: json can't serialise a Decimal.
            "price": float(price),
            "categoryCode": category_code,
            "isActive": active,
        }
        if modifiers:
            body["modifiers"] = list(modifiers)
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/item/create",
            headers=self._rms_headers(session),
            json_body=body,
        )

    # ── modifier groups (sized items) ────────────────────────────────────────
    # Decoded from the RMS menu-maker bundle 2026-11-30 (`gb` API object in chunk
    # 7026): a noon modifier group is MENU-level — `{modifierCode, nameEn, nameAr,
    # minTotalOptions, maxTotalOptions, maxSingleOption, options:[{itemCode,
    # price, isPriceOverriden}]}` in `menu/details.data.modifiers` — and each
    # option is itself a menu item of `itemType: "modifier"`. The console builds a
    # new group as: create each option item (`menu/item/create`, itemType
    # modifier), then `menu/modifier/create` with the option codes (a per-group
    # price is sent as `{itemCode, price}`, an inherited one as `{itemCode}`), then
    # attaches the group by writing its code into each main item's `modifiers`.
    # Every create answers with the whole menu, so a new code is the one that was
    # not there before.

    @staticmethod
    def _new_codes(before: set[str], menu: Any, key: str, code: str) -> list[str]:
        data = (menu or {}).get("data") if isinstance(menu, dict) else None
        rows = (data or {}).get(key) or []
        return [r[code] for r in rows if r.get(code) and r[code] not in before]

    async def create_menu_option_item(
        self,
        session: LoadedSession,
        *,
        menu_code: str,
        name: str,
        price: Any,
        name_ar: str | None = None,
        active: bool = True,
        known_item_codes: set[str],
    ) -> str:
        """Create one option item (`itemType: modifier`) and return its new code.
        `known_item_codes` is every item code on the menu before the call."""
        menu = await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/item/create",
            headers=self._rms_headers(session),
            json_body={
                "menuCode": menu_code,
                "itemType": "modifier",
                "nameEn": name,
                "nameAr": name_ar or name,
                "descEn": "",
                "descAr": "",
                "price": float(price),
                "isActive": active,
                "nutritionInfo": {},
                "dietType": None,
            },
        )
        new = self._new_codes(known_item_codes, menu, "items", "itemCode")
        if len(new) != 1:
            raise AggregatorUnavailableError(
                f"noon: option create for {name!r} returned {len(new)} new items"
            )
        known_item_codes.add(new[0])
        return new[0]

    async def create_menu_modifier(
        self,
        session: LoadedSession,
        *,
        menu_code: str,
        name: str,
        name_ar: str | None,
        options: list[dict[str, Any]],
        min_total: int,
        max_total: int,
        max_single: int = 1,
        known_modifier_codes: set[str],
        internal_name: str | None = None,
    ) -> str:
        """Create one menu-level modifier group and return its new `MD…` code.
        `options` = `[{itemCode, price}]` (price present = overridden for this
        group)."""
        menu = await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/modifier/create",
            headers=self._rms_headers(session),
            json_body={
                "menuCode": menu_code,
                "nameEn": name,
                "nameAr": name_ar or name,
                "internalName": internal_name,
                "minTotalOptions": int(min_total),
                "maxTotalOptions": int(max_total),
                "maxSingleOption": int(max_single),
                "options": [
                    {"itemCode": o["itemCode"], "price": float(o["price"])}
                    if o.get("price") is not None
                    else {"itemCode": o["itemCode"]}
                    for o in options
                ],
                "isActive": True,
            },
        )
        new = self._new_codes(known_modifier_codes, menu, "modifiers", "modifierCode")
        if len(new) != 1:
            raise AggregatorUnavailableError(
                f"noon: modifier create for {name!r} returned {len(new)} new groups"
            )
        known_modifier_codes.add(new[0])
        return new[0]

    async def set_outlet_items_oos(
        self,
        session: LoadedSession,
        *,
        outlet_code: str,
        item_codes: list[str],
        minutes: int,
    ) -> Any:
        """Take items (main or option items) out of stock at ONE outlet for
        `minutes`, or put them back with `minutes=0` — the orders app's inventory
        toggle, decoded 2026-11-30: `POST {OMS}/_oms/outlet/oos
        {itemCodeList, activeAfterMinute, outletCode}`. noon has no "until further
        notice": the console's longest is "until tomorrow", so a standing hold is a
        long `minutes` that the caller re-asserts. Works on published items only."""
        return await self.request_json(
            session,
            "POST",
            f"{_OMS}/_oms/outlet/oos",
            headers=self._rms_headers(session),
            json_body={
                "itemCodeList": list(item_codes),
                "activeAfterMinute": int(minutes),
                "outletCode": outlet_code,
            },
        )

    async def publish_menu(self, session: LoadedSession, *, menu_code: str) -> Any:
        """Submit the menu's draft changes as a new version (`menu/publish`) — the
        console's "Submit for approval". New items/groups go to noon's QC; the
        version's `qcInfo.status` reads back pending/published/rejected."""
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/publish",
            headers=self._rms_headers(session),
            json_body={"menuCode": menu_code},
        )

    async def delete_menu_item(
        self, session: LoadedSession, *, menu_code: str, item_code: str
    ) -> Any:
        """Delete one item from a noon menu (needs the RMS restaurant header)."""
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/item/delete",
            headers=self._rms_headers(session),
            json_body={"menuCode": menu_code, "itemCode": item_code},
        )

    #: The item fields `menu/item/edit` accepts — the exact envelope the RMS
    #: console posts (captured live 2026-09-05). A `menu/details` item already
    #: carries every one of these, so an update is read-modify-write: take the
    #: current item, overlay the changed fields, and post the whole thing back.
    _EDIT_FIELDS = (
        "itemCode",
        "itemType",
        "posSku",
        "image",
        "price",
        "discountPrice",
        "discountPercentage",
        "fakeOriginalPrice",
        "categoryCode",
        "position",
        "schedule",
        "modifiers",
        "tags",
        "nutritionInfo",
        "nameEn",
        "nameAr",
        "descEn",
        "descAr",
        "isOos",
        "oosUntil",
        "maxQty",
        "isActive",
        "dietType",
        "itemIdentifier",
    )

    async def update_menu_item(
        self,
        session: LoadedSession,
        *,
        menu_code: str,
        item: dict[str, Any],
        name: str | None = None,
        name_ar: str | None = None,
        description: str | None = None,
        description_ar: str | None = None,
        price: Any | None = None,
        image: str | None = None,
        active: bool | None = None,
        modifiers: list[str] | None = None,
        category_code: str | None = None,
        publish: bool = True,
    ) -> Any:
        """Edit one item on a noon menu — read-modify-write, verified live
        2026-09-05.

        `category_code` moves the item to another category of the same menu (the
        edit's `categoryCode`; used live 2026-12-17 to move FG0151 Cookies →
        Christmas). Like every edit it stages on the draft menu.

        `POST /_food-restaurant/menu/item/edit` takes the FULL item object (not a
        partial patch), so pass the item as `menu/details` returned it and this
        overlays only the fields given (`nameEn`/`nameAr`/`descEn`/`descAr`/`price`/
        `image`/`isActive`). The edit only STAGES the change on the draft menu; a
        change "eligible for auto approval" then needs a per-item publish, so by
        default this follows the edit with `publish_menu_item`. `image` must be a
        noon-hosted media path: the field ACCEPTS a foreign URL string, but noon
        renders it CORRUPT (confirmed live 2026-09-15), so upload the picture to
        noon's media first and pass that path — never a raw GCS URL."""
        body = {k: item.get(k) for k in self._EDIT_FIELDS}
        body["menuCode"] = menu_code
        if name is not None:
            body["nameEn"] = name
        if name_ar is not None:
            body["nameAr"] = name_ar
        if description is not None:
            body["descEn"] = description
        if description_ar is not None:
            body["descAr"] = description_ar
        if price is not None:
            body["price"] = float(price)
        if image is not None:
            body["image"] = image
        if active is not None:
            body["isActive"] = active
        if modifiers is not None:
            body["modifiers"] = list(modifiers)
        if category_code is not None:
            body["categoryCode"] = category_code
        result = await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/item/edit",
            headers=self._rms_headers(session),
            json_body=body,
        )
        if publish and body.get("itemCode"):
            await self.publish_menu_item(
                session, menu_code=menu_code, item_code=str(body["itemCode"])
            )
        return result

    async def publish_menu_item(
        self, session: LoadedSession, *, menu_code: str, item_code: str
    ) -> Any:
        """Publish one staged item edit to the live menu — `POST /_food-restaurant/
        menu/item/publish` `{menuCode, itemCode}` (verified live 2026-09-05). This
        is the per-item auto-approval the console fires after an eligible edit; it
        publishes only this item, leaving any other draft changes staged."""
        return await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/item/publish",
            headers=self._rms_headers(session),
            json_body={"menuCode": menu_code, "itemCode": item_code},
        )

    # ── item image upload ────────────────────────────────────────────────────
    async def upload_menu_item_image(
        self,
        session: LoadedSession,
        *,
        image_bytes: bytes,
        filename: str,
        content_type: str = "image/png",
        menu_code: str | None = None,
    ) -> str:
        """Upload a picture to noon's own storage; return the stored PATH to set as
        an item's `image`.

        **Changed 2026-11-30** (menu-maker bundle): the signed-url call now takes
        `{filename (no extension), filetype, menuCode}` — `menuCode` is REQUIRED
        (a body without it is a 400 "Field required") — and answers with the signed
        PUT URL itself in `data`. The path to save is that URL without its query and
        without the `…/noon-<env>-food-api/` bucket prefix (the console's own
        `imageUrl`), e.g. `food/menu/M…/name.png`. The older
        `{filename, filetype, idPartner}` → `{putSignedUrl, path}` shape is still
        read if it comes back.

        noon renders a foreign image URL corrupt (confirmed live 2026-09-15), so
        the RMS console never sends one — it asks its gateway for a signed upload
        URL, PUTs the bytes straight to storage, then saves the returned path on the
        item. Reverse-engineered from the public RMS bundle 2026-09-15 (noon Food
        RMS is the Meituan "sailorProduct" backend):
          1. ``POST /_food-restaurant/menu/item/image-signed-url``
             ``{filename, filetype, idPartner}`` -> ``{data:{putSignedUrl, path}}``
             — ``putSignedUrl`` is a Google Cloud Storage signed PUT URL, ``path``
             the reference to persist.
          2. ``PUT putSignedUrl`` with only ``Content-Type`` and the raw bytes. The
             signature is in the URL, so this call must NOT carry the noon session:
             any extra signed-out-of-band header breaks the GCS signature check,
             which is exactly why a plain foreign URL renders corrupt. Uses a bare
             ``httpx`` client, bypassing ``build_headers``.
          3. Return ``path``; the caller passes it to ``update_menu_item(image=…)``.
        Only reached behind ``CATALOG_SYNC_ENABLED``.
        """
        code, _project, _locale = self._rms_context(session)
        tokens = session.tokens or {}
        # `idPartner` scopes the upload; the RMS console derives it from the
        # partner identity. Prefer an explicitly captured value, else the
        # restaurant code the reads already scope by.
        id_partner = (
            tokens.get("id_partner")
            or tokens.get("partner_id")
            or tokens.get("idpartner")
            or code
        )
        filetype = (content_type.split("/", 1)[-1] or "png").lower()
        body: dict[str, Any] = {"filename": filename, "filetype": filetype}
        if menu_code:
            body["filename"] = filename.rsplit(".", 1)[0]
            body["menuCode"] = menu_code
        else:
            body["idPartner"] = id_partner
        signed = await self.request_json(
            session,
            "POST",
            f"{_RMS}/_food-restaurant/menu/item/image-signed-url",
            headers=self._rms_headers(session),
            json_body=body,
        )
        raw = (signed or {}).get("data") if isinstance(signed, dict) else None
        if isinstance(raw, str):
            put_url = raw
            path = re.split(r"/noon-[^/]*-food-api/", raw.split("?")[0])[-1]
        else:
            data = raw or {}
            put_url = (
                data.get("putSignedUrl")
                or data.get("signedUrl")
                or data.get("uploadUrl")
            )
            path = data.get("path") or data.get("picUrl") or data.get("cdnUrl")
        if not put_url or not path:
            raise AggregatorUnavailableError(
                f"{self.channel} image-signed-url returned no putSignedUrl/path: "
                f"{str(signed)[:200]}"
            )
        # A clean client: the GCS signature covers only method + URL + Content-Type,
        # so the noon session's cookies/headers must not ride along.
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            put = await client.put(
                str(put_url),
                content=image_bytes,
                headers={"Content-Type": content_type},
            )
        if put.status_code >= 400:
            raise AggregatorUnavailableError(
                f"{self.channel} image PUT to storage failed {put.status_code}: "
                f"{put.text[:200]}"
            )
        return str(path)

    # ── anti-bot ─────────────────────────────────────────────────────────────
    def _is_auth_failure(self, response: Any) -> bool:
        """A dead cookie *or* an Akamai block. Both need a browser, not a retry."""
        if getattr(response, "status_code", None) in (401, 403):
            return True
        return self._looks_like_akamai_block(response)

    @staticmethod
    def _looks_like_akamai_block(response: Any) -> bool:
        """Akamai Bot Manager can answer 200/406 with an "Access Denied /
        Reference #" page instead of a clean status, so the body is read."""
        body = getattr(response, "text", "") or ""
        if not isinstance(body, str):
            return False
        lowered = body[:2000].lower()
        return any(marker in lowered for marker in _AKAMAI_MARKERS)

    # ── transport: a raw POST whose body is CSV (or JSON) ───────────────────
    async def _post_tabular(
        self, session: LoadedSession, url: str, json_body: Any
    ) -> list[dict[str, Any]]:
        """POST an RMS endpoint and parse its CSV/JSON body into rows.

        `request_json` can't be used — these answer `text/csv` — so the status
        checks `request_json` does are done here by hand, mapping the same two
        signals (`AggregatorAuthError` / `AggregatorUnavailableError`).
        """
        response = await self.request_raw(
            session,
            "POST",
            url,
            headers=self._rms_headers(session),
            json_body=json_body,
        )
        if self._is_auth_failure(response):
            raise AggregatorAuthError(
                f"{self.channel} returned {getattr(response, 'status_code', '?')} "
                "or an Akamai block — session no longer authenticates"
            )
        status = getattr(response, "status_code", 0)
        if status >= 500:
            raise AggregatorUnavailableError(f"{self.channel} returned {status}")
        if status >= 400:
            raise AggregatorUnavailableError(
                f"{self.channel} returned {status}: "
                f"{getattr(response, 'text', '')[:200]}"
            )
        return _parse_tabular(getattr(response, "text", "") or "")

    async def _post_tabular_with_raw(
        self, session: LoadedSession, url: str, json_body: Any
    ) -> tuple[list[dict[str, Any]], bytes]:
        """POST an RMS endpoint and return (parsed rows, raw response bytes).

        Same auth/status validation as `_post_tabular`; also returns the raw
        bytes so callers can archive the settlement document verbatim.
        """
        response = await self.request_raw(
            session,
            "POST",
            url,
            headers=self._rms_headers(session),
            json_body=json_body,
        )
        if self._is_auth_failure(response):
            raise AggregatorAuthError(
                f"{self.channel} returned {getattr(response, 'status_code', '?')} "
                "or an Akamai block — session no longer authenticates"
            )
        status = getattr(response, "status_code", 0)
        if status >= 500:
            raise AggregatorUnavailableError(f"{self.channel} returned {status}")
        if status >= 400:
            raise AggregatorUnavailableError(
                f"{self.channel} returned {status}: "
                f"{getattr(response, 'text', '')[:200]}"
            )
        text = getattr(response, "text", "") or ""
        # Prefer the original bytes (preserves encoding); fall back to UTF-8.
        raw_bytes: bytes = getattr(response, "content", None) or text.encode("utf-8")
        return _parse_tabular(text), raw_bytes

    async def _wallet_rows(
        self, session: LoadedSession, entry_type: str
    ) -> list[dict[str, Any]]:
        """One wallet tab's ledger — the `Export Current View` dataset."""
        return await self._post_tabular(session, _WALLET_URL, {"entryType": entry_type})

    # ── OMS (near-realtime items + modifiers) ───────────────────────────────
    async def _fetch_oms_orders(
        self,
        session: LoadedSession,
        *,
        since: datetime,
        until: datetime,
    ) -> tuple[list[StandardOrder], str | None]:
        """Paginate OMS order history and return orders in the since/until window.

        Fetches up to `_OMS_MAX_PAGES` pages of `_OMS_PAGE_SIZE` orders each.
        Orders whose `createdAt` falls outside the window are skipped. Returns
        `(orders, truncation_note)`; the note is non-None when the cap was hit
        and more pages exist.
        """
        orders: list[StandardOrder] = []
        truncation: str | None = None
        total_pages = 1

        for page_no in range(1, _OMS_MAX_PAGES + 1):
            data = await self._oms_history_page(session, page_no)
            data_block = (data or {}).get("data") if isinstance(data, dict) else None
            if not isinstance(data_block, dict):
                break
            total_pages = int(data_block.get("pages") or 1)
            raw_orders = data_block.get("orders") or []
            if not raw_orders:
                break

            for raw_order in raw_orders:
                if not isinstance(raw_order, dict):
                    continue
                placed_at = _parse_datetime(raw_order.get("createdAt"))
                if placed_at is None:
                    continue
                if placed_at.date() < since.date() or placed_at.date() > until.date():
                    continue
                order = self._order_from_oms(raw_order)
                if order:
                    orders.append(order)

            if page_no >= total_pages:
                break

            if page_no >= _OMS_MAX_PAGES:
                truncation = (
                    f"noon OMS history capped at {_OMS_MAX_PAGES} pages "
                    f"({_OMS_MAX_PAGES * _OMS_PAGE_SIZE} orders); "
                    f"{total_pages} total pages exist — orders earlier in the "
                    "window may be missing."
                )
                break

        return orders, truncation

    async def _oms_history_page(self, session: LoadedSession, page_no: int) -> Any:
        """One OMS history page, on the long OMS timeout, retried once if transient."""
        try:
            return await self._request_oms_history(session, page_no)
        except AggregatorUnavailableError as exc:
            logger.warning(
                "noon OMS history page %s failed (%s); retrying once", page_no, exc
            )
            await asyncio.sleep(_OMS_RETRY_DELAY_SECONDS)
            return await self._request_oms_history(session, page_no)

    async def _request_oms_history(self, session: LoadedSession, page_no: int) -> Any:
        return await self.request_json(
            session,
            "POST",
            _OMS_HISTORY_URL,
            headers=self._rms_headers(session),
            json_body={"pageNo": page_no, "pageSize": _OMS_PAGE_SIZE},
            timeout=_OMS_TIMEOUT_SECONDS,
        )

    def _order_from_oms(self, order: dict[str, Any]) -> StandardOrder | None:
        """Parse an OMS JSON order into a StandardOrder with items.

        Provides: identity, timing, outlet, gross_sales/net_sales, and item rows
        with expanded modifier quantities.  Settlement fields (commission, fees,
        vat, statement_id) are left None — RMS fills them in `_merge_oms_into_rms`.
        """
        order_id = _str_or_none(_first(order, "orderNr", "order_nr"))
        if not order_id:
            return None
        placed_at = _parse_datetime(order.get("createdAt"))
        outlet_info = order.get("outletInfo") or {}
        # The OMS order carries the end customer under `customerInfo` (name +
        # UAE mobile), with `receiverInfo` as the fallback when the payer and the
        # receiver differ. Both are dropped by the RMS statement path, so an
        # OMS-sourced order is the only place noon exposes who the order was for.
        customer_info = order.get("customerInfo") or order.get("receiverInfo") or {}
        if not isinstance(customer_info, dict):
            customer_info = {}
        # OMS `orderOutletSubtotal` is already net of merchant-funded promotions
        # (orderSubtotal + orderDiscountOutletSubtotal), so it needs no discount
        # term; a cancelled order is zeroed and a post-delivery outlet adjustment
        # becomes a partial refund — the same gross definition RMS uses.
        is_cancelled = (
            _str_or_none(order.get("orderStatusCode")) or ""
        ).strip().lower() in self._CANCELLED_WORDS
        gross, refund = self._gross_and_refund(
            gross_menu=_num(
                order.get("orderOutletSubtotal")
                if order.get("orderOutletSubtotal") is not None
                else order.get("orderSubtotal")
            ),
            merchant_discount=None,
            outlet_adjustment=_num(order.get("orderOutletAdjustment")),
            is_cancelled=is_cancelled,
        )
        return StandardOrder(
            external_order_id=order_id,
            # The short customer code the merchant/rider quote (and the value
            # GrubTech mirrors as its `externalId`) — kept next to the long
            # `orderNr` so a Barsha/Sharjah order converges with its GrubOps twin.
            display_ref=_str_or_none(_first(order, "orderRef", "order_ref")),
            external_outlet_id=_str_or_none(
                outlet_info.get("outletCode") if isinstance(outlet_info, dict) else None
            ),
            business_date=placed_at.date().isoformat() if placed_at else None,
            placed_at=placed_at,
            accepted_at=_parse_datetime(order.get("estimatedAcceptedAt")),
            # `estimatedDeliveryAt` is an ETA noon sets at order time and keeps
            # after a cancel (see `_status_events_from`), so it is a delivery time
            # only once the order really is delivered. Stamped on a cancel, it made
            # promote read every noon cancellation as "refunded after delivery":
            # all 11 in Oct 2026 were climbed to delivered and drew stock, though
            # noon's own logistics status said cancelled.
            delivered_at=(
                _parse_datetime(order.get("estimatedDeliveryAt"))
                if self._current_status(order) == "delivered"
                else None
            ),
            cancelled_at=None,
            status=_str_or_none(order.get("orderStatusCode")),
            currency=_str_or_none(order.get("currencyCode")) or "AED",
            customer_name=_str_or_none(customer_info.get("name")),
            customer_phone=_str_or_none(customer_info.get("phone")),
            # Address + rider live on the OMS order only (the RMS statement drops
            # both), so this is the sole place noon exposes where the order went
            # and who took it.
            customer_address=_customer_address_from(customer_info),
            driver_name=_agent_str(order.get("daName")),
            driver_phone=_agent_str(order.get("daPhone")),
            # The live logistics word, falling back to the outlet-side status when
            # the logistics leg has not reported yet.
            driver_status=_agent_str(order.get("logisticsStatusCode"))
            or _agent_str(order.get("outletStatusCode")),
            status_events=self._status_events_from(order),
            gross_sales=gross,
            net_sales=gross,
            commission_amount=None,
            # Unknown until the order settles, like commission. OMS carries no
            # merchant payment fee: its `orderPostpaidFee` is the flat 2 AED
            # cash-on-delivery surcharge the CUSTOMER pays (it is inside
            # `orderPaymentAmount`), not noon's 2% charge to the merchant. Booking
            # it here costed COD orders 2.10 and prepaid ones 0. It was also
            # re-pulled hourly, overwriting the settled fee. The RMS row is the
            # only source (`_order_from`, `backfill_order_economics_from_statement`).
            payment_fee=None,
            delivery_fee=_abs(_num(order.get("orderDeliveryFeeOutlet"))),
            vat_amount=None,
            cancellation_fee=None,
            refund_amount=refund,
            net_payable=_num(order.get("orderRestaurantToInvoice")),
            statement_id=None,
            items=self._items_from_oms(order),
            raw=order,
        )

    #: The OMS order timeline, in the order the steps occur. Each entry is
    #: `(payload field, marketplace status word)`. Two fields can carry the same
    #: word (`createdAt`/`omsVisibleAt` both mean "placed", `estimatedOutletPickedUpAt`
    #: /`estimatedPickedUpAt` both "picked_up") — the first present timestamp wins
    #: and the later one is dropped, so a status never appears twice.
    _OMS_STATUS_STEPS: tuple[tuple[str, str], ...] = (
        ("createdAt", "placed"),
        ("omsVisibleAt", "placed"),
        ("estimatedAcceptedAt", "accepted"),
        ("estimatedDaAssignedAt", "driver_assigned"),
        ("estimatedDaReachedRestaurantAt", "driver_at_restaurant"),
        ("estimatedReadyAt", "ready"),
        ("estimatedOutletPickedUpAt", "picked_up"),
        ("estimatedPickedUpAt", "picked_up"),
        ("estimatedDeliveryAt", "delivered"),
    )

    #: Steps a cancelled order must never show: noon keeps the `estimated*`
    #: completion ETAs on a cancel, so emitting these fabricated a delivery/pickup
    #: that never happened.
    _COMPLETION_STEPS: frozenset[str] = frozenset({"ready", "picked_up", "delivered"})

    #: Marketplace words that mean the order was terminated without delivery.
    _CANCELLED_WORDS: frozenset[str] = frozenset(
        {"canceled", "cancelled", "rejected", "failed", "declined"}
    )

    def _current_status(self, order: dict[str, Any]) -> str:
        """The order's real current status word, normalised (order > logistics > outlet)."""
        for field in ("orderStatusCode", "logisticsStatusCode", "outletStatusCode"):
            value = _str_or_none(order.get(field))
            if value:
                return value.strip().lower().replace(" ", "_")
        return ""

    def _status_events_from(self, order: dict[str, Any]) -> list[StandardStatusEvent]:
        """The order's marketplace timeline as StandardStatusEvents.

        IMPORTANT: the `estimated*` timestamps are noon's ESTIMATES of when each
        step happened, not exact transition instants — the OMS panel exposes no
        true per-status audit trail — so `at` is approximate and `sequence` (not
        `at`) is the authoritative ordering. A step is emitted only when its
        timestamp is present, and each status word appears at most once (first
        present timestamp wins), so a missing field simply omits that step rather
        than shifting the sequence.

        The ETA fields are present even for a step the order never reached — noon
        sets `estimatedDeliveryAt` at order time and keeps it after a cancel — so
        a step is emitted only when the order's real status justifies it: the
        `delivered` step only once the order is actually `delivered`, and none of
        the completion steps on a cancel, which instead ends on a `cancelled`
        event. Without this a cancelled order showed a fabricated `delivered` in
        its trace (order FG96NNWXZT6J5DA, 2026-09-06).
        """
        real = self._current_status(order)
        cancelled = real in self._CANCELLED_WORDS
        delivered = real == "delivered"

        events: list[StandardStatusEvent] = []
        seen: set[str] = set()
        sequence = 0
        for field_name, status in self._OMS_STATUS_STEPS:
            if status in seen:
                continue
            if cancelled and status in self._COMPLETION_STEPS:
                continue
            if status == "delivered" and not delivered:
                continue
            at = _parse_datetime(order.get(field_name))
            if at is None:
                continue
            seen.add(status)
            sequence += 1
            events.append(StandardStatusEvent(status=status, at=at, sequence=sequence))
        if cancelled:
            # No per-status audit trail exposes when the cancel landed; place it
            # after the last real step (or at placement) so it sorts last.
            cancel_at = (
                events[-1].at if events else _parse_datetime(order.get("createdAt"))
            )
            if cancel_at is not None:
                sequence += 1
                events.append(
                    StandardStatusEvent(
                        status="cancelled", at=cancel_at, sequence=sequence
                    )
                )
        return events

    def _items_from_oms(self, order: dict[str, Any]) -> list[StandardOrderItem]:
        """Extract and normalise OMS line items with expanded modifier quantities."""
        order_nr = str(order.get("orderNr") or "")
        menu_info = order.get("menuInfo") or {}
        if not isinstance(menu_info, dict):
            menu_info = {}

        # Name/category lookups from menuInfo
        item_lookup: dict[str, dict[str, Any]] = {}
        for mi in menu_info.get("items") or []:
            if isinstance(mi, dict) and mi.get("itemCode"):
                item_lookup[str(mi["itemCode"])] = mi

        category_lookup: dict[str, str] = {}
        for cat in menu_info.get("categories") or []:
            if isinstance(cat, dict) and cat.get("categoryCode"):
                category_lookup[str(cat["categoryCode"])] = str(
                    cat.get("nameEn") or cat.get("nameAr") or cat.get("name") or ""
                )

        placed_at = _parse_datetime(order.get("createdAt"))
        result: list[StandardOrderItem] = []
        for index, item in enumerate(order.get("items") or [], start=1):
            if not isinstance(item, dict):
                continue
            item_code = str(item.get("itemCode") or f"item-{index}")
            menu_item = item_lookup.get(item_code, {})
            category_code = str(menu_item.get("categoryCode") or "")
            raw_mods = item.get("modifiers")
            mods: list[StandardModifier] = (
                expand_modifiers(raw_mods) if raw_mods else []
            )
            # noon's OMS modifier map is coded (`{MDxxx: {Ixxx: qty}}`), so
            # `expand_modifiers` yields options whose NAME is the bare item code
            # (e.g. "I926940603A"). A code matches no catalogue option name, so a
            # box's chosen contents landed unresolved and drew no stock. The picks
            # are themselves menu items, so translate each code to its human name
            # via `menuInfo` here; the code is kept as `external_ref` for the map.
            if mods:
                mods = [_name_noon_modifier(m, item_lookup) for m in mods]
            result.append(
                StandardOrderItem(
                    source_key=f"{order_nr}:{item_code}:{index}",
                    item_name=str(
                        menu_item.get("name")
                        or menu_item.get("nameEn")
                        or menu_item.get("nameAr")
                        or item_code
                    ),
                    category_name=category_lookup.get(category_code) or None,
                    quantity=_num(item.get("qty")),
                    unit_price=_num(item.get("price")),
                    gross_sales=_num(item.get("totalPrice")),
                    net_sales=_num(item.get("totalPrice")),
                    amount_is_known=True,
                    modifiers=mods,
                    business_date=placed_at.date().isoformat() if placed_at else None,
                )
            )
        return result

    # ── sales (dual-source: OMS items + RMS fees) ───────────────────────────
    async def fetch_sales(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> SalesResult:
        """Orders in the window, items from OMS, settlement fees from RMS.

        Two sources are read and merged by `external_order_id`:

        1. OMS history (`_oms/order/panel/history`): near-realtime per-order JSON
           with item lines and modifier quantities. Capped at
           `_OMS_MAX_PAGES × _OMS_PAGE_SIZE` orders.  If the OMS call fails, a
           truncation note is added and the method falls back to RMS-only so the
           nightly ingest keeps running.

        2. RMS order-level statement (`statement/orders`): settled orders with
           commission / fee / vat figures. Statement publication is weekly so
           `_publication_since` widens discovery.

        OMS-only orders (not yet settled) are returned with fee fields as None.
        RMS-only orders (outside the OMS cap / window) carry no items.
        """
        # ── OMS pull (best-effort; auth/network failures fall back gracefully) ──
        oms_orders: dict[str, StandardOrder] = {}
        oms_truncation: str | None = None
        try:
            raw_oms, oms_truncation = await self._fetch_oms_orders(
                session, since=since, until=until
            )
            for o in raw_oms:
                if o.external_order_id:
                    oms_orders[o.external_order_id] = o
        except (AggregatorAuthError, AggregatorUnavailableError) as exc:
            oms_truncation = (
                f"noon OMS history unavailable ({exc}); order items will be "
                "absent until the next successful OMS pull"
            )
            logger.warning("noon OMS history failed, continuing with RMS-only: %s", exc)

        # ── RMS pull (authoritative for fees; propagates auth failures) ──────
        statement_rows = await self._wallet_rows(session, "statement")
        publish_since = _publication_since(since)
        in_window = [
            row
            for row in statement_rows
            if _entry_type(row) == "statement"
            and _in_window(_row_date(row), publish_since, until)
        ]
        statement_ids = [
            ref
            for row in in_window
            if (ref := _first(row, "reference_nr", "referenceNr", "reference"))
        ]
        rms_truncation = _truncation_note(statement_rows, publish_since)

        rms_orders: dict[str, StandardOrder] = {}
        if statement_ids:
            order_rows = await self._post_tabular(
                session, _ORDER_STATEMENT_URL, {"statementNrList": statement_ids}
            )
            for row in order_rows:
                o = self._order_from(row)
                if o and o.external_order_id:
                    rms_orders[o.external_order_id] = o
        else:
            logger.info(
                "noon sales: 0/%s wallet statements in publication window "
                "%s..%s (ingest since=%s)",
                len(statement_rows),
                publish_since.date().isoformat(),
                until.date().isoformat(),
                since.date().isoformat(),
            )

        # ── merge ──────────────────────────────────────────────────────────────
        merged: list[StandardOrder] = []
        for order_id, oms_order in oms_orders.items():
            rms_order = rms_orders.get(order_id)
            merged.append(
                _merge_oms_into_rms(oms_order, rms_order)
                if rms_order is not None
                else oms_order
            )
        for order_id, rms_order in rms_orders.items():
            if order_id in oms_orders:
                continue
            # RMS statements are discovered over a WIDER window than the sales one
            # (`_publication_since`, because fees post up to a couple weeks late), so
            # this loop sees settled orders from well before `since`. An RMS-only
            # order outside the sales window is an OLDER sale now settling, not part
            # of THIS window's sales — including it made a 1-day "yesterday" pull
            # return a fortnight of settlements. Its fee data still reaches the MM
            # order through the finance sweep's statement lines; here we keep only
            # RMS-only orders that actually fall in the sales window.
            if _in_window(_order_business_date(rms_order), since, until):
                merged.append(rms_order)

        notes = [n for n in (oms_truncation, rms_truncation) if n]
        if not merged and not notes:
            notes.append(
                "No noon orders found: the OMS window is empty and no "
                "statements were published in the requested window."
            )
        return SalesResult(
            orders=merged,
            truncation_note=" | ".join(notes) if notes else None,
        )

    @staticmethod
    def _gross_and_refund(
        *,
        gross_menu: Decimal | None,
        merchant_discount: Decimal | None,
        outlet_adjustment: Decimal | None,
        is_cancelled: bool,
        gross_fallback: Decimal | None = None,
    ) -> tuple[Decimal | None, Decimal | None]:
        """`(gross_sales, refund_amount)` under noon's one gross definition.

        gross_sales is the realised outlet subtotal: the gross menu value less
        any *merchant-funded* promotion (`outlet_discount` / `orderDiscountOutlet`,
        already negative), and 0 for a cancelled order (the whole value is
        reversed — the cancellation path, not a partial refund, owns it).

        A negative `outlet_adjustment` on a *delivered* order is a post-delivery
        goodwill/quality credit: it is returned as `refund_amount` (capped at
        gross so net never goes below zero), NOT subtracted from gross — exactly
        how the Talabat vendor CSV's "Operational Charges"/"Vendor Refunds" are
        handled, so the gross the customer was charged stays on the header while
        the promote step books the refund onto `orders.refunded_amount`.
        """
        if is_cancelled:
            return Decimal("0"), None
        if gross_menu is not None:
            gross = gross_menu + (merchant_discount or Decimal("0"))
        else:
            gross = gross_fallback
        refund: Decimal | None = None
        if (
            outlet_adjustment is not None
            and outlet_adjustment < 0
            and gross is not None
        ):
            refund = min(-outlet_adjustment, gross)
        return gross, refund

    def _order_from(self, row: dict[str, Any]) -> StandardOrder | None:
        order_id = _first(row, "order_nr", "orderNr", "order_id")
        if not order_id:
            return None
        order_date = _parse_date(
            _first(row, "order_date", "orderDate", "business_date")
        )
        status = _first(row, "order_status", "orderStatus")
        status_norm = (
            (str(status).strip().lower().replace(" ", "_") or None)
            if status is not None
            else None
        )
        is_cancelled = status_norm in self._CANCELLED_WORDS
        gross, refund = self._gross_and_refund(
            gross_menu=_num(_first(row, "item_value", "itemValue")),
            merchant_discount=_num(_first(row, "outlet_discount", "outletDiscount")),
            outlet_adjustment=_num(_first(row, "outlet_adj", "outletAdj")),
            is_cancelled=is_cancelled,
            gross_fallback=_num(_first(row, "order_value", "orderValue")),
        )
        return StandardOrder(
            external_order_id=str(order_id),
            external_outlet_id=_str_or_none(_first(row, "outlet_code", "outletCode")),
            business_date=order_date.isoformat() if order_date else None,
            placed_at=(
                datetime.combine(order_date, datetime.min.time())
                if order_date
                else None
            ),
            status=status_norm,
            currency=_first(row, "currency", "currencyCode") or "AED",
            # gross is the realised outlet subtotal net of *merchant-funded*
            # promotions (0 for a cancelled order). `order_value` is NOT used
            # for gross: it also nets the outlet adjustment, which is a
            # post-delivery goodwill/quality credit — carried as `refund_amount`
            # (like Talabat), so net follows the ledger without shrinking gross.
            gross_sales=gross,
            net_sales=gross,
            commission_amount=self._commission_from(row),
            # VAT-inclusive, like commission: noon reports these ex-VAT and the
            # order contract is inclusive (see `_fee_incl_vat`).
            payment_fee=_fee_incl_vat(
                _abs(_num(_first(row, "payment_fee", "paymentFee")))
            ),
            delivery_fee=_abs(_num(_first(row, "delivery_fee", "deliveryFee"))),
            vat_amount=_abs(_num(_first(row, "total_vat", "totalVat"))),
            cancellation_fee=_fee_incl_vat(
                _abs(_num(_first(row, "cancellation_fee", "cancellationFee")))
            ),
            refund_amount=refund,
            net_payable=_num(_first(row, "net_payable", "netPayable")),
            statement_id=_str_or_none(_first(row, "statement_nr", "statementNr")),
            # RMS has no per-item lines; OMS items are merged in by fetch_sales.
            items=[],
            raw=row,
        )

    #: The genuinely SEPARATE fees on a noon statement row — the ones that are
    #: not the commission and so must be netted out of `fees_exc_vat` to leave
    #: it. `lead_generation_fee` is deliberately NOT here: verified against the
    #: live statement (item 30 → fees_exc_vat -8.1 = commission -7.5 + payment
    #: -0.6), noon reports the COMMISSION itself under `lead_generation_fee`, so
    #: subtracting it as if it were an extra fee zeroed every noon commission.
    _NOON_NON_COMMISSION_FEES: tuple[tuple[str, str], ...] = (
        ("payment_fee", "paymentFee"),
        ("delivery_fee", "deliveryFee"),
        ("cancellation_fee", "cancellationFee"),
        ("discount_service_fee", "discountServiceFee"),
        ("long_distance_fee_mp", "longDistanceFeeMp"),
        ("delivery_discount_fee", "deliveryDiscountFee"),
    )

    #: The non-commission fees an RMS order row itemises, booked as per-order
    #: statement lines: (snake, camel, fee_category, keep_zero). Payment and
    #: cancellation keep an explicit zero, because
    #: `backfill_order_economics_from_statement` makes the statement's figure the
    #: order's, and "the statement says 0" has to be able to clear a wrong
    #: provisional value. The rest have been zero on every order so far. They are
    #: booked only when non-zero, so a fee noon starts charging per order shows up
    #: in the Fees & VAT roll-up instead of disappearing inside
    #: `_commission_from`'s subtraction.
    _ORDER_FEE_LINES: tuple[tuple[str, str, str, bool], ...] = (
        ("payment_fee", "paymentFee", "payment_fee", True),
        ("cancellation_fee", "cancellationFee", "cancellation_fee", True),
        ("long_distance_fee_mp", "longDistanceFeeMp", "long_distance_fee", False),
        ("discount_service_fee", "discountServiceFee", "discount_service_fee", False),
        (
            "delivery_discount_fee",
            "deliveryDiscountFee",
            "delivery_discount_fee",
            False,
        ),
        ("delivery_fee", "deliveryFee", "delivery_fee", False),
    )

    @staticmethod
    def _commission_from(row: dict[str, Any]) -> Decimal | None:
        """The real commission, backed out of the statement: `fees_exc_vat` less
        the genuinely non-commission fees (`_NOON_NON_COMMISSION_FEES`), floored
        at zero, then made VAT-INCLUSIVE. `lead_generation_fee` is the commission
        itself and is left in. None when `fees_exc_vat` is absent — an unknown cut,
        not a zero one.

        VAT basis: noon reports `fees_exc_vat` VAT-EXCLUSIVE, but every other
        channel's `commission_amount` (Keeta, Careem, Talabat) is VAT-INCLUSIVE,
        and `OrderEconomics.net` subtracts it verbatim as the real cost. Booking
        noon ex-VAT therefore understated its take and overstated net by the 5%
        commission VAT, and left noon's reconciliation rate ex-VAT while the others
        were inclusive. So gross it up by VAT to match. noon exposes no per-fee VAT
        in this feed (only the sale's `total_vat`), so the flat 5% is the available
        basis; migration 251 backfills the rows already stored ex-VAT.
        """
        fees_exc_vat = _num(_first(row, "fees_exc_vat", "feesExcVat"))
        if fees_exc_vat is None:
            return None
        other = Decimal(0)
        for snake, camel in NoonClient._NOON_NON_COMMISSION_FEES:
            fee = _abs(_num(_first(row, snake, camel)))
            if fee is not None:
                other += fee
        value = abs(fees_exc_vat) - other
        if value <= 0:
            return Decimal(0)
        return _money(value * (Decimal(1) + _FEE_VAT_RATE))

    @staticmethod
    def _signed_commission_from(row: dict[str, Any]) -> Decimal | None:
        """The commission as a signed, VAT-inclusive statement line amount.

        On an ordinary row every fee is a charge (negative), and this is exactly
        `-_commission_from(row)`, floor included. A row carrying a credit — noon
        handing a fee back on a later statement — has to keep the signs, because
        `_commission_from` works in magnitudes: on a row that only refunds the
        cancellation fee (`fees_exc_vat` and `cancellation_fee` both positive and
        equal) the commission is the signed remainder, 0, and a commission refund
        comes out positive.
        """
        fees_exc_vat = _num(_first(row, "fees_exc_vat", "feesExcVat"))
        if fees_exc_vat is None:
            return None
        others = [
            _num(_first(row, snake, camel))
            for snake, camel in NoonClient._NOON_NON_COMMISSION_FEES
        ]
        others = [o for o in others if o is not None]
        if fees_exc_vat <= 0 and all(o <= 0 for o in others):
            commission = NoonClient._commission_from(row)
            return -commission if commission else commission
        return _money((fees_exc_vat - sum(others, Decimal(0))) * (1 + _FEE_VAT_RATE))

    #: The Tax Invoice lines that are genuinely statement-level: no order row
    #: carries them, so they are booked as summary-grain lines with no order id.
    #: Keyed on the lower-cased `feeName` (noon has served "Long Distance Fee" and
    #: "Long distance fee"), valued as the `fee_category` we book. Both known ones
    #: are monthly and land on the month-end statement: the platform fee (149 + 5%
    #: VAT) and the long-distance fee, which noon bills as one monthly total even
    #: though every order row's `long_distance_fee_mp` is 0.
    _OVERVIEW_SUMMARY_FEES: dict[str, str] = {
        "platform fee": "platform_fee",
        "long distance fee": "long_distance_fee",
        "manual fee": "manual_fee",
    }

    #: The Tax Invoice lines that are the per-order rows summed. They are not
    #: booked again, since every order already carries its share (see
    #: `_statement_lines_from_order_row`), and booking them made them look like
    #: period charges. They are only checked against the order rows: `feeName` →
    #: the order-row column(s) they total, VAT-exclusive. "Order Value" is the gross
    #: sale, not a fee.
    _OVERVIEW_ORDER_LEVEL_FEES: dict[str, tuple[str, ...]] = {
        "lead generation fee": ("lead_generation_fee", "leadGenerationFee"),
        "payment fee": ("payment_fee", "paymentFee"),
        "cancellation fee": ("cancellation_fee", "cancellationFee"),
        "order value": (),
    }

    #: The most a statement's total may differ from its rows and still be read
    #: as noon's rounding. Anything larger means rows are missing, and is left
    #: as a visible gap rather than booked.
    _ROUNDING_TOLERANCE = Decimal("2.00")

    @classmethod
    def _statement_rounding_line(
        cls, statement: StandardStatement
    ) -> StandardStatementLine | None:
        """A summary line for the gap between what noon credited for a
        statement and the sum of its per-order settlement and statement-level
        fee lines, when that gap is rounding. None when the statement has no
        per-order rows yet, no total, no gap, or a gap too large to be rounding.
        """
        if statement.net_payable is None:
            return None
        lines = list(statement.lines or [])
        order_net = [
            line.amount or Decimal("0")
            for line in lines
            if line.grain != STATEMENT_GRAIN_SUMMARY
            and (line.line_type or "").lower() == "settlement"
        ]
        if not order_net:
            return None
        summary = [
            line.amount or Decimal("0")
            for line in lines
            if line.grain == STATEMENT_GRAIN_SUMMARY
            and line.fee_category != "statement_rounding"
        ]
        gap = _money(
            Decimal(str(statement.net_payable))
            - sum(order_net, Decimal("0"))
            - sum(summary, Decimal("0"))
        )
        if gap == 0:
            return None
        if abs(gap) > cls._ROUNDING_TOLERANCE:
            logger.warning(
                "noon statement %s: total %s is %s off its rows — not booked as "
                "rounding",
                statement.statement_id,
                statement.net_payable,
                gap,
            )
            return None
        return StandardStatementLine(
            source_key=f"noon:{statement.statement_id}:statement_rounding",
            statement_id=statement.statement_id,
            external_order_id=None,
            line_date=statement.period_end,
            line_type="adjustment",
            fee_category="statement_rounding",
            description="Statement rounding",
            amount=gap,
            currency=statement.currency or "AED",
            grain=STATEMENT_GRAIN_SUMMARY,
        )

    async def _overview_summary_lines(
        self,
        session: LoadedSession,
        statement_id: str,
        order_rows: list[dict[str, Any]] | None = None,
    ) -> list[StandardStatementLine]:
        """The statement-level charges on a statement's Tax Invoice overview
        (`_OVERVIEW_SUMMARY_FEES`): the platform fee, the long-distance fee and any
        manual fee. Delivery is not among them, because noon does not bill the
        merchant for it.

        The overview reports each fee VAT-exclusive plus its VAT. We book the
        VAT-inclusive amount (`priceInclVat`, what the merchant actually pays) as
        one summary-grain line per fee with no order id, the same basis as the
        per-order fee lines. Signed as booked (a fee is negative). Keyed on
        statement + category, so a re-fetch upserts instead of duplicating.

        The order-level lines (commission, payment, cancellation) are not booked.
        They are compared with the statement's own order rows (`order_rows`), and
        a mismatch or an unknown fee name is logged. That way a fee noon starts
        billing at statement level, or stops itemising per order, shows up in the
        logs instead of disappearing quietly.
        """
        url = f"{_STATEMENT_OVERVIEW_URL}/{statement_id}"
        payload = await self.request_json(
            session, "GET", url, headers=self._rms_headers(session)
        )
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return []
        period_end = _str_or_none(data.get("periodEnd"))
        currency = _str_or_none(data.get("currencyCode")) or "AED"
        lines: list[StandardStatementLine] = []
        for entry in data.get("lines") or []:
            if not isinstance(entry, dict):
                continue
            fee_name = str(entry.get("feeName") or "").strip()
            key = fee_name.lower()
            if key in self._OVERVIEW_ORDER_LEVEL_FEES:
                self._check_order_level_fee(
                    statement_id, fee_name, entry, order_rows, key
                )
                continue
            category = self._OVERVIEW_SUMMARY_FEES.get(key)
            amount = _num(entry.get("priceInclVat"))
            if category is None:
                if amount:
                    logger.warning(
                        "noon statement %s: unknown tax-invoice fee %r (%s) — not "
                        "booked; map it in _OVERVIEW_SUMMARY_FEES or "
                        "_OVERVIEW_ORDER_LEVEL_FEES",
                        statement_id,
                        fee_name,
                        amount,
                    )
                continue
            if amount is None or amount == 0:
                continue
            lines.append(
                StandardStatementLine(
                    source_key=f"noon:{statement_id}:{category}",
                    statement_id=statement_id,
                    external_order_id=None,
                    line_date=period_end,
                    line_type="fee",
                    fee_category=category,
                    description=fee_name,
                    amount=amount,
                    currency=currency,
                    grain=STATEMENT_GRAIN_SUMMARY,
                )
            )
        return lines

    def _check_order_level_fee(
        self,
        statement_id: str,
        fee_name: str,
        entry: dict[str, Any],
        order_rows: list[dict[str, Any]] | None,
        key: str,
    ) -> None:
        """Warn when a Tax Invoice fee differs from its order rows' total.

        Compared VAT-exclusive: noon rounds VAT once on the invoice but once per
        order on the rows, so only the ex-VAT figures tie out exactly."""
        columns = self._OVERVIEW_ORDER_LEVEL_FEES[key]
        invoiced = _num(entry.get("priceExclVat"))
        if not columns or invoiced is None or order_rows is None:
            return
        on_orders = sum(
            (_num(_first(r, *columns)) or Decimal(0) for r in order_rows), Decimal(0)
        )
        if abs(abs(invoiced) - abs(on_orders)) > Decimal("0.05"):
            logger.warning(
                "noon statement %s: tax-invoice %r is %s ex-VAT but its order "
                "rows total %s — part of it is not on any order",
                statement_id,
                fee_name,
                invoiced,
                on_orders,
            )

    # ── finance (statements + payouts as distinct wallet tabs) ──────────────
    async def fetch_statements(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> StatementsResult:
        """Wallet Statement tab — settlement summaries plus per-order lines.

        The wallet row is a summary; the per-order settlement breakdown (the
        line grain that maps each fee/credit back to a sales order) lives in the
        RMS `statement/orders` endpoint keyed by the statement refs. We fetch it
        once for every in-window statement and attach the lines to their parent,
        so a finance sweep fills `aggregator_statement_line`. noon exposes no
        downloadable statement file of its own, so we also render those same
        per-order rows to a CSV and archive it as the statement document
        (`_archive_statement_csv`).
        """
        statement_rows = await self._wallet_rows(session, "statement")
        publish_since = _publication_since(since)
        statements: list[StandardStatement] = []
        by_id: dict[str, StandardStatement] = {}
        for row in statement_rows:
            if _entry_type(row) != "statement":
                continue
            if not _in_window(_row_date(row), publish_since, until):
                continue
            statement = self._statement_from(row)
            if statement is not None:
                statements.append(statement)
                by_id[statement.statement_id] = statement

        # Per-order settlement lines for the in-window statements. Best-effort:
        # a failure here must not lose the summaries we already have.
        lines_note: str | None = None
        raw_by_stmt: dict[str, list[dict]] = {}
        if by_id:
            try:
                order_rows = await self._post_tabular(
                    session,
                    _ORDER_STATEMENT_URL,
                    {"statementNrList": list(by_id.keys())},
                )
                grouped: dict[str, list[StandardStatementLine]] = {}
                for row in order_rows:
                    stmt_ref = _str_or_none(
                        _first(row, "statement_nr", "statementNr", "reference_nr")
                    )
                    if stmt_ref is None or stmt_ref not in by_id:
                        continue
                    grouped.setdefault(stmt_ref, []).extend(
                        self._statement_lines_from_order_row(stmt_ref, row)
                    )
                    raw_by_stmt.setdefault(stmt_ref, []).append(row)
                for stmt_ref, lines in grouped.items():
                    parent = by_id[stmt_ref]
                    idx = statements.index(parent)
                    # Generate + archive a statement DOCUMENT from the settled
                    # per-order rows: render noon's own per-order settlement data —
                    # every fee, VAT and net line — to a CSV and archive it as the
                    # period's VAT document. Best-effort, so an archive failure
                    # never loses the summary or the lines.
                    #
                    # The console DOES expose an official Tax Invoice, found
                    # 2026-08-29 (the earlier "no endpoint responds" audit was
                    # wrong): the Payments → Statement tab's per-statement
                    # fee breakdown is `GET /_food-restaurant/finance/statement/
                    # overview/{referenceNr}` (feeName / priceExclVat / vatRate /
                    # vatAmount / priceInclVat per fee — the exact lines on the
                    # invoice), and the PDF itself is `GET …/finance/invoice/
                    # details/{referenceNr}/{token}`. Not wired here yet: the PDF
                    # path needs a per-statement Fernet token whose client-side
                    # source is not yet pinned, and noon's anti-bot cookie has to
                    # be warm for the RMS host to answer over httpx at all. Until
                    # both are settled, the rendered CSV stays the archived doc.
                    # Renders + uploads to GCS (blocking) — off the event loop.
                    archive = await asyncio.to_thread(
                        self._archive_statement_csv,
                        stmt_ref,
                        raw_by_stmt.get(stmt_ref, []),
                    )
                    if archive is not None:
                        statements[idx] = replace(
                            parent,
                            lines=lines,
                            invoice_object_key=archive.object_key,
                            invoice_content_type=archive.content_type,
                            invoice_original_filename=archive.original_filename,
                            invoice_fetched_at=archive.fetched_at,
                        )
                    else:
                        statements[idx] = replace(parent, lines=lines)
            except (AggregatorAuthError, AggregatorUnavailableError) as exc:
                lines_note = (
                    f"noon statement lines unavailable ({exc}); statement "
                    "summaries stored without per-order lines"
                )
                logger.warning("noon statement-line fetch failed: %s", exc)

        # noon bills its monthly platform and long-distance fees at the STATEMENT
        # level, not per order. They appear only on the statement's Tax Invoice
        # overview, never in the per-order settlement feed, so the per-order lines
        # above and per-order reconciliation both miss them. Pull the overview for
        # each in-window statement, attach those as summary-grain lines, and check
        # the order-level fees on it against the order rows. The index
        # is by statement id (positions are stable across the `replace`s above), and
        # each fetch is isolated so one bad overview never drops the rest.
        idx_by_ref = {s.statement_id: i for i, s in enumerate(statements)}
        for stmt_ref in by_id:
            try:
                summary_lines = await self._overview_summary_lines(
                    session, stmt_ref, raw_by_stmt.get(stmt_ref)
                )
            except (AggregatorAuthError, AggregatorUnavailableError) as exc:
                logger.warning("noon overview fetch failed for %s: %s", stmt_ref, exc)
                continue
            if not summary_lines:
                continue
            idx = idx_by_ref[stmt_ref]
            existing = list(statements[idx].lines or [])
            statements[idx] = replace(statements[idx], lines=existing + summary_lines)

        # What noon pays for a statement is its own rounded total, a few fils off
        # the sum of the rows it publishes (Sept 2026: +0.31 to +0.44 a week).
        # Book that as one summary line so the channel nets to the wallet credit.
        for stmt_ref in by_id:
            idx = idx_by_ref[stmt_ref]
            rounding = self._statement_rounding_line(statements[idx])
            if rounding is not None:
                statements[idx] = replace(
                    statements[idx], lines=[*statements[idx].lines, rounding]
                )

        notes = [
            n
            for n in (_truncation_note(statement_rows, publish_since), lines_note)
            if n
        ]
        return StatementsResult(
            statements=statements,
            truncation_note=" | ".join(notes) if notes else None,
        )

    async def fetch_payouts(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> PayoutsResult:
        """Wallet Payment tab — transfers noon has made (not statements)."""
        payment_rows = await self._wallet_rows(session, "payment")
        publish_since = _publication_since(since)
        payouts = [
            payout
            for row in payment_rows
            if _entry_type(row) == "payment"
            and _in_window(_row_date(row), publish_since, until)
            and (payout := self._payout_from(row)) is not None
        ]
        return PayoutsResult(
            payouts=payouts,
            truncation_note=_truncation_note(payment_rows, publish_since),
        )

    @staticmethod
    def _payout_from(row: dict[str, Any]) -> StandardPayout | None:
        day = _row_date(row)
        ref = _first(row, "reference_nr", "referenceNr", "reference")
        transfer_id = (
            str(ref) if ref else (f"payment-{day.isoformat()}" if day else None)
        )
        if transfer_id is None:
            return None
        return StandardPayout(
            transfer_id=transfer_id,
            transfer_date=day.isoformat() if day else None,
            payment_due_date=day.isoformat() if day else None,
            transfer_amount=_abs(_num(_first(row, "amount", "value"))),
            transfer_status="paid",
            payment_reference=_first(row, "invoice_nr", "invoiceNr") or transfer_id,
            currency=_first(row, "currency", "currencyCode") or "AED",
        )

    @staticmethod
    def _statement_from(row: dict[str, Any]) -> StandardStatement | None:
        day = _row_date(row)
        statement_id = (
            _first(row, "reference_nr", "referenceNr")
            or _first(row, "invoice_nr", "invoiceNr")
            or (day.isoformat() if day else None)
        )
        if statement_id is None:
            return None
        # The wallet statement row carries the settlement window explicitly
        # (periodStart/periodEnd). Prefer them; the row `date` is only the
        # publication day, which is why period_start used to come back null.
        period_start = _parse_date(_first(row, "period_start", "periodStart"))
        period_end = _parse_date(_first(row, "period_end", "periodEnd")) or day
        return StandardStatement(
            statement_id=str(statement_id),
            period_start=period_start.isoformat() if period_start else None,
            period_end=period_end.isoformat() if period_end else None,
            payment_due_date=day.isoformat() if day else None,
            net_payable=_num(_first(row, "amount", "value")),
            currency=_first(row, "currency", "currencyCode") or "AED",
            raw=row,
        )

    @staticmethod
    def _archive_statement_csv(statement_id: str, rows: list[dict]):
        """Render the statement's settled per-order rows to a CSV and archive it.

        noon publishes no downloadable statement file, so this is noon's own
        settlement data (order id, business date, item value, every fee, VAT,
        net payable) written out as the statement document and stored under the
        private invoice prefix. Returns the `StoredStatementInvoice`, or None when
        there is nothing to archive or object storage is unconfigured / errors —
        the caller keeps the statement either way.
        """
        if not rows:
            return None
        fieldnames: list[str] = []
        for row in rows:
            for key in row:
                if key not in fieldnames:
                    fieldnames.append(str(key))
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({str(k): v for k, v in row.items()})
        body = buffer.getvalue().encode("utf-8")
        try:
            return store_statement_invoice(
                channel=CHANNEL_NOON,
                statement_id=statement_id,
                filename=f"{statement_id}.csv",
                body=body,
                content_type="text/csv",
            )
        except Exception:  # noqa: BLE001 — archival is best-effort
            logger.exception("noon statement-doc archive failed for %s", statement_id)
            return None

    @staticmethod
    def _statement_lines_from_order_row(
        statement_id: str, row: dict[str, Any]
    ) -> list[StandardStatementLine]:
        """Per-order settlement lines from an RMS `statement/orders` row.

        Each settled order carries an `external_order_id` (order_nr) plus its
        fee breakdown — the natural join back to the sales orders (Q5). We emit
        one `order`-grain line per non-null figure so a line keeps both the
        order ref and what the marketplace charged/paid for it. Amounts are
        left null when the column is absent (unknown, never a fabricated zero).
        """
        order_id = _first(row, "order_nr", "orderNr", "order_id")
        if not order_id:
            return []
        order_id = str(order_id)
        line_date = _parse_date(_first(row, "order_date", "orderDate", "business_date"))
        line_date_iso = line_date.isoformat() if line_date else None
        currency = _first(row, "currency", "currencyCode") or "AED"
        # (label, line_type, fee_category, value). Every merchant fee noon bills
        # for this order gets its own line, VAT-INCLUSIVE and signed as booked (a
        # fee is negative, like every other channel's). The commission comes from
        # `_commission_from`, the rest from `_ORDER_FEE_LINES`. Together they are
        # the order's share of the Tax Invoice's commission, payment and
        # cancellation fees. There is no separate VAT line: the fee lines already
        # include it, and consumers take it back out as 5/105 (noon is in
        # `_VAT_INCLUSIVE_FEE_CHANNELS`). `total_vat` is that same fee VAT
        # (5% of `fees_exc_vat`), NOT the sale's VAT, so booking it as well would
        # count the VAT twice.
        commission = NoonClient._signed_commission_from(row)
        candidates: list[tuple[str, str, str | None, Decimal | None]] = [
            (
                "net_payable",
                "settlement",
                None,
                _num(_first(row, "net_payable", "netPayable")),
            ),
            (
                "gross_sales",
                "sale",
                None,
                _num(_first(row, "order_value", "orderValue", "item_value")),
            ),
            (
                "commission",
                "fee",
                "commission",
                commission,
            ),
        ]
        # Signed as noon books them: a charge is negative, a credit positive.
        # Taking the magnitude turned a reversal into a second charge: in Oct
        # 2026 a cancelled order billed its fees on one weekly statement had the
        # cancellation fee handed back on the next (a positive cancellation_fee
        # and net_payable), and the line was booked as a second charge.
        for snake, camel, category, keep_zero in NoonClient._ORDER_FEE_LINES:
            fee = _fee_incl_vat(_num(_first(row, snake, camel)))
            if fee is None or (fee == 0 and not keep_zero):
                continue
            candidates.append((category, "fee", category, fee))
        lines: list[StandardStatementLine] = []
        for label, line_type, fee_category, amount in candidates:
            if amount is None:
                continue
            lines.append(
                StandardStatementLine(
                    source_key=f"noon:{statement_id}:{order_id}:{label}",
                    statement_id=statement_id,
                    external_order_id=order_id,
                    line_date=line_date_iso,
                    line_type=line_type,
                    fee_category=fee_category,
                    description=None,
                    amount=amount,
                    currency=currency,
                )
            )
        return lines


#: The module-level singleton, matching the other providers — stateless (the
#: session is passed in per call), so sharing it is free.
provider = NoonClient()
