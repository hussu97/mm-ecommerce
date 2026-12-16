"""Careem Now, as its partner console's private API answers.

The cleanest of the five: plain REST under `partners.careem.com/api/saturn-ext`,
a `Bearer` on every call, and no bot wall (Dynatrace RUM only), so a captured
session replays over `httpx` without impersonation. Endpoints and shapes here
were taken from the live console:

- Scope: `GET /v2/admin/merchants/user/scope?attributes[]=area` → the
  company/brand/merchant tree with each merchant's area, which is how a Careem
  outlet id is tied to one of our branches (Barsha 1067984, Silicon Oasis/DSO
  1069463, Al Majaz/Sharjah 1087801 — the last `statusId=3`, i.e. shut).
- Sales: the per-outlet
  `/v1/careem/{city}/company/{c}/brand/{b}/outlet/{o}/partner-orders-minimal`
  lists the ids in the window (id/status/date/total only), then
  `GET /v2/admin/orders/{id}?all_localizations=true` — the console's order popup —
  fills each with items, modifiers, category, the captain (name + mobile), the
  customer dropoff address and the full delivery status timeline. (The minimal
  feed alone is why Careem once looked "thin"; the detail endpoint is not.)
- Payouts: `POST /v1/billing/payoutRequests/list` with a date window — the
  endpoint exists and is called with the same billing accounts as the Tax
  Invoice list, but the portal returns no payout-request rows. Careem settles
  via the monthly Tax Invoice only; an empty fetch is a channel limit, not a
  scraper gap.
- Balances: `POST /v1/billing/billingAccounts/earnings` (a balance snapshot).
- Invoices: `POST /v1/billing/billingReports/list` (reportType=INVOICE) lists the
  monthly Tax Invoices, and `GET /v1/billing/billingReports/{id}/download?
  billableId&billableType&tenant=FOOD` hands back a `{"fileUrl": <pre-signed S3>}`
  for the PDF, which `fetch_statements` archives as the VAT document.
- Per-order fees: `POST /v1/billing/billingEntries/list` (entryType=FOOD_ORDER)
  returns one entry per order with a `transactions` breakdown — gross basket,
  platform (commission) fee, processing fee and Careem Plus fee, each with its own
  VAT line. The order feed carries none of this, so `fetch_finance` reads it and
  (a) patches the fees onto the stored order and (b) emits itemised statement
  lines keeping the VAT-on-fees distinct. Available near-real-time, not only on
  the monthly invoice.

The billing calls need the account's `billableId`/`billableType` triple, which
comes from the scope tree, so `fetch_finance` resolves scope first.

Response field extraction is deliberately defensive: it reads the ids and dates
it is sure of and leaves money null (unknown, not zero) where a key is not
confirmed, and every record keeps its `raw`, so the mapping is refined against
real payloads without re-fetching. The account had no open orders/payouts in the
windows sampled at build time.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from app.models.aggregator import CHANNEL_CAREEM
from app.services.aggregators.normalized import (
    FinanceResult,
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
from app.services.providers._agg_parse import DUBAI_TZ as _DUBAI
from app.services.providers._agg_parse import first_present as _first
from app.services.providers._agg_parse import parse_money as _num
from app.services.providers.aggregator_base import (
    AggregatorAuthError,
    AggregatorUnavailableError,
    BaseAggregatorClient,
)

logger = logging.getLogger(__name__)

_API = "https://partners.careem.com/api/saturn-ext"
#: Careem hosts uploaded product images on its own media CDN. `upload_product_image`
#: returns `{id: "<name>-<merchantId>.jpg"}`; the served URL is this host +
#: `/catalogs/<id>` (verified live 2026-09-05 — GET 200 image/jpeg; note the CDN
#: rejects HEAD, so probe with GET). This is the only URL `update_product(image_url=)`
#: will actually serve, because Careem never fetches a foreign remote URL.
_MEDIA_HOST = "https://careem-catalog-media.media.careem.com/catalogs"
_TENANT = "FOOD"
_PAGE_SIZE = 50
#: Careem scopes the per-outlet orders endpoint by city id (1 = Dubai). The live
#: value is read off the session (`tokens["city_id"]`, injected from
#: `aggregator_account.extras` by `session_store.enrich_session`); this is the
#: fallback when the account carries none, so behaviour is unchanged until an
#: operator sets it. NOTE: a *per-outlet* city ultimately belongs on
#: `aggregator_branch_map` (an outlet, not an account, has a city) — account-level
#: `extras["city_id"]` is the pragmatic single-brand step until an outlet spans
#: more than one city.
_DEFAULT_CITY_ID = "1"
#: Hard ceiling on payout pages so a bad/stuck `totalRecords` (or a session that
#: has quietly expired into a redirect) cannot spin the loop forever against the
#: live console — mirrors talabat's `_MAX_FINANCE_PAGES` guard.
_MAX_PAYOUT_PAGES = 200
#: `billingEntries/list` entry type for a food order, and the transaction-type
#: words each entry itemises (captured live 2026-09-13). Fee values arrive
#: negative and VAT-exclusive; each has a matching `_TAX` line for its VAT.
_ENTRY_TYPE = "FOOD_ORDER"
_TX_GROSS = "FOOD_GROSS_BASKET_AMOUNT"
_TX_PLATFORM = "BILLING_PLATFORM_FEE"
_TX_PLATFORM_TAX = "BILLING_PLATFORM_FEE_TAX"
_TX_PROCESSING = "BILLING_PROCESSING_FEE"
_TX_PROCESSING_TAX = "BILLING_PROCESSING_FEE_TAX"
_TX_CPLUS = "CPLUS_FEE"
_TX_CPLUS_TAX = "CPLUS_FEE_TAX"
#: Careem publishes a month's Tax Invoice ~a week after the month ends, so the
#: invoice discovery reaches back at least this far — a 1-day finance sweep would
#: otherwise never see the just-published prior-month invoice.
_INVOICE_LOOKBACK_DAYS = 62
#: Timeout for fetching the pre-signed S3 invoice PDF (a plain download, not the
#: Careem console).
_S3_TIMEOUT = 30.0
#: The rich per-order detail endpoint — the console's order popup. Unlike
#: `partner-orders-minimal` (id/status/date/total only) this carries items,
#: modifiers, the captain, the dropoff address and the delivery status timeline.
_ORDER_DETAIL = f"{_API}/v2/admin/orders"
#: Cap on per-order detail fetches in one sales pass, so a runaway window cannot
#: hammer the console. A daily pass is a few dozen orders; a wide backfill is
#: bounded and records the shortfall as a truncation note.
_MAX_DETAIL_FETCHES = 400


def _localized_en(value: Any) -> str | None:
    """The English string from a Careem `{ar, en}` localisation object."""
    if isinstance(value, dict):
        text = value.get("en") or value.get("default")
        return str(text) if text else None
    return None


def _careem_address(detail: dict[str, Any]) -> dict[str, Any] | None:
    """The customer's dropoff address, structured. Careem withholds the customer's
    name/phone (only a `user_id`), but the delivery address is exposed."""
    drop = detail.get("dropoff_address")
    if not isinstance(drop, dict):
        return None
    loc = drop.get("location") if isinstance(drop.get("location"), dict) else {}
    out = {
        "area": drop.get("area"),
        "building": drop.get("building"),
        "street": drop.get("street"),
        "number": drop.get("number"),
        "city": drop.get("city"),
        "nickname": drop.get("nickname"),
        "lat": loc.get("lat"),
        "lng": loc.get("lng"),
    }
    out = {k: v for k, v in out.items() if v not in (None, "")}
    return out or None


def _items_from_detail(external: str, items_raw: Any) -> list[StandardOrderItem]:
    """Per-line items + modifiers from the detail payload. The product name is on
    `menu_item.item`; each `groups[].options[]` is a chosen option (the priced
    variant or an add-on), carried as a `StandardModifier` and summed to the line
    price (Careem puts the price on the option, not the base item)."""
    items: list[StandardOrderItem] = []
    for idx, it in enumerate(items_raw or []):
        if not isinstance(it, dict):
            continue
        menu = it.get("menu_item") if isinstance(it.get("menu_item"), dict) else {}
        name = (
            _first(menu, "item")
            or _localized_en(menu.get("item_localized"))
            or _first(it, "name", "item_name", "title")
        )
        count = _num(_first(it, "count", "quantity", "qty")) or Decimal("1")
        # The line price is `item.price.total_with_options` (the item + its priced
        # options) — NOT the sum of the option prices, which are 0 for a box whose
        # contents are free (the box itself carries the price). Fall back to the
        # menu item's price when the line has no own price.
        item_price = it.get("price") if isinstance(it.get("price"), dict) else {}
        menu_price = menu.get("price") if isinstance(menu.get("price"), dict) else {}
        gross = _num(
            _first(item_price, "total_with_options", "total", "original")
        ) or _num(_first(menu_price, "total", "original"))
        unit = (gross / count) if (gross is not None and count) else None
        # Options are still captured as modifiers (the box contents / add-ons),
        # with their own prices (often 0), for the itemised record.
        modifiers: list[StandardModifier] = []
        for group in it.get("groups") or []:
            if not isinstance(group, dict):
                continue
            for opt in group.get("options") or []:
                if not isinstance(opt, dict):
                    continue
                oname = _first(opt, "name") or _localized_en(opt.get("name_localized"))
                # An option's `count` and `price.total` are for the WHOLE line
                # (count × count_per_item); a modifier is per unit, because
                # promote multiplies it by the line quantity. Reading `count`
                # first drew 2 × "3 Pieces" per unit on "2 × Nutella Cookies"
                # (12 cookies for 6 sold) and priced each unit's option at the
                # line's 90. `count_per_item` is the per-unit figure; without
                # it, divide the line figure by the line count.
                per_item = _num(_first(opt, "count_per_item"))
                line_count = _num(_first(opt, "count"))
                ocount = (
                    per_item
                    or (line_count / count if line_count and count else None)
                    or Decimal("1")
                )
                oprice = _num(_first(opt.get("price") or {}, "total", "original"))
                if oprice is not None and line_count:
                    oprice = oprice / line_count
                if oname:
                    modifiers.append(
                        StandardModifier(
                            name=str(oname), quantity=ocount, unit_price=oprice
                        )
                    )
        items.append(
            StandardOrderItem(
                source_key=f"{external}:{idx}",
                item_name=str(name) if name else None,
                category_name=_first(it, "category_name"),
                quantity=count,
                unit_price=unit,
                gross_sales=gross,
                amount_is_known=gross is not None,
                modifiers=modifiers,
            )
        )
    return items


def _status_events_from_detail(detail: dict[str, Any]) -> list[StandardStatusEvent]:
    """The order's lifecycle: the order-level timestamps plus the captain's
    delivery `status_log` (DRIVER_ASSIGNED → DRIVER_HERE → TRIP_STARTED →
    TRIP_ENDED). Careem timestamps are tz-aware, kept as-is."""
    events: list[StandardStatusEvent] = []
    seq = 0
    for field, word in (
        ("pending_at", "pending"),
        ("accepted_at", "accepted"),
        ("delivered_at", "delivered"),
        ("cancelled_at", "cancelled"),
    ):
        at = _parse_dt(detail.get(field))
        if at is not None:
            seq += 1
            events.append(StandardStatusEvent(status=word, at=at, sequence=seq))
    delivery = (
        detail.get("delivery") if isinstance(detail.get("delivery"), dict) else {}
    )
    for entry in delivery.get("status_log") or []:
        if not isinstance(entry, dict):
            continue
        at = _parse_dt(_first(entry, "created_at", "createdAt"))
        status = _first(entry, "status")
        if status and at is not None:
            seq += 1
            events.append(
                StandardStatusEvent(
                    status=str(status).lower(), at=at, sequence=seq, raw=entry
                )
            )
    return events


def _currency_code(value: Any) -> str:
    """The 3-letter code from Careem's `currency`, which is an object
    (`{code: "AED", …}`) on the orders endpoint but may be a bare string
    elsewhere. Defaults to AED."""
    if isinstance(value, dict):
        code = _first(value, "code", "currency_code", "iso_code")
        return str(code) if code else "AED"
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "AED"


class CareemClient(BaseAggregatorClient):
    channel = CHANNEL_CAREEM
    # Careem's partner API sits behind Cloudflare and rejects a plain-httpx TLS
    # ClientHello with a bare 401 (not a challenge page) even with a valid bearer
    # + cookies — verified live: the identical request via curl_cffi impersonating
    # Chrome returns 200. So it needs TLS impersonation like Talabat/Noon.
    uses_tls_impersonation = True
    impersonate_target = "chrome"

    @staticmethod
    def _city_id(session: LoadedSession) -> str:
        """The city id the per-outlet orders endpoint is scoped by.

        Read from `tokens["city_id"]` (injected from `aggregator_account.extras`
        by `session_store.enrich_session`), falling back to `_DEFAULT_CITY_ID`
        (Dubai) when the account carries none — so the request is identical to
        before until an operator sets it.
        """
        value = (session.tokens or {}).get("city_id")
        if value not in (None, "", 0):
            return str(value)
        return _DEFAULT_CITY_ID

    # ── scope / outlet discovery ────────────────────────────────────────────
    async def discover_outlets(self, session: LoadedSession) -> list[dict[str, Any]]:
        """The merchant tree, flattened to one dict per outlet.

        Feeds the seed/mapping: each row carries the ids the `aggregator_branch_map`
        needs plus the human `area_name` to match to a branch and the `active`
        flag (Careem `statusId != 1` — 3 is shut, which is Sharjah today).
        """
        data = await self.request_json(
            session,
            "GET",
            f"{_API}/v2/admin/merchants/user/scope",
            params={"attributes[]": "area"},
        )
        outlets: list[dict[str, Any]] = []
        for company in data.get("companies", []) or []:
            for brand in company.get("brands", []) or []:
                for merchant in brand.get("merchants", []) or []:
                    status_id = _first(merchant, "statusId", "status_id")
                    outlets.append(
                        {
                            "external_outlet_id": str(merchant.get("id")),
                            "external_brand_id": str(brand.get("id")),
                            "external_company_id": str(company.get("id")),
                            "area_name": merchant.get("areaName"),
                            "name": merchant.get("name"),
                            "status_id": status_id,
                            "active": status_id == 1,
                        }
                    )
        return outlets

    # ── catalog / hours (catalog sync) ───────────────────────────────────────
    # Endpoints + response shapes confirmed live from the partner portal
    # (captured 2026-08-31, verified 2026-09-01), city id = 1 = Dubai. Read flow
    # is three steps, all under {_API}/v1/careem/1/company/{c}/brand/{b}/outlet/{o}:
    #   catalog-catalogs                -> [{id, name:"Catalog", ...}]
    #   catalog-categories/{catalogId}  -> {subCategories:[{id, name}]}
    #   catalog-products?categoryId={cat}&page=1&limit=100
    #       -> {products:[{id, name, status:"ACTIVE"|"INACTIVE", defaultPrice,
    #                      prices, customizationGroups}], pagination}
    # Same bearer session the sales ingest replays.

    def _outlet_base(self, company: str, brand: str, outlet: str) -> str:
        return f"{_API}/v1/careem/1/company/{company}/brand/{brand}/outlet/{outlet}"

    async def list_catalogs(
        self, session: LoadedSession, company: str, brand: str, outlet: str
    ) -> Any:
        """The outlet's catalog(s) — an array; `[0].id` is the catalog id.

        `catalog-catalogs` requires the `merchantId` query param (the outlet id);
        without it the endpoint 400s (`MerchantID … failed on the 'required' tag`),
        confirmed live 2026-09-01.
        """
        return await self.request_json(
            session,
            "GET",
            f"{self._outlet_base(company, brand, outlet)}/catalog-catalogs",
            params={"merchantId": outlet},
        )

    async def list_categories(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        catalog_id: str,
    ) -> Any:
        """A catalog's category tree (`{subCategories:[{id, name}]}`).

        The catalog id goes in the `catalogId` query param, NOT the path: the path
        form `catalog-categories/{id}` 404s ("unable to find entity, category ID")
        for every outlet — it reads the id as a category. Verified live 2026-09-05
        on both DSO and Barsha; the query form returns the subcategories for both.
        """
        return await self.request_json(
            session,
            "GET",
            f"{self._outlet_base(company, brand, outlet)}/catalog-categories",
            params={"catalogId": catalog_id},
        )

    async def list_catalog_products(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        category_id: str,
    ) -> Any:
        """One category's products, first 100."""
        return await self.request_json(
            session,
            "GET",
            f"{self._outlet_base(company, brand, outlet)}/catalog-products",
            params={"categoryId": category_id, "page": 1, "limit": 100},
        )

    async def get_operational_hours(
        self, session: LoadedSession, company: str, brand: str, outlet: str
    ) -> Any:
        """The outlet's operational (delivery) hours."""
        return await self.request_json(
            session,
            "GET",
            f"{self._outlet_base(company, brand, outlet)}/food-outlet-operational-hours",
        )

    async def save_operational_hours(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        rows: Any,
    ) -> Any:
        """Write the outlet's weekly operational hours.

        The PUT body is the object `{"operational_hours": [<day rows>]}` — NOT the
        bare array the GET returns. Verified live 2026-09-05: a bare array 400s
        ("cannot unmarshal array into dto.UpdateOperationalHoursRequest"), and the
        wrapper key is snake_case `operational_hours` (camelCase `operationalHours`
        fails the DTO's `required` validation); each row stays the GET's snake shape
        `{day, active, shifts:[{start_time, end_time}]}`. Returns 204. Live writes
        are behind `CATALOG_SYNC_ENABLED` and default dry-run.
        """
        return await self.request_raw(
            session,
            "PUT",
            f"{self._outlet_base(company, brand, outlet)}/food-outlet-operational-hours",
            json_body={"operational_hours": rows},
        )

    # ── create / delete (catalog sync writer, non-Foodics outlets) ───────────
    # The create/delete surface, confirmed by a controlled create-then-delete on a
    # live outlet 2026-09-01 (created INACTIVE so never customer-visible, deleted,
    # and the delete verified by re-read):
    #   POST   {base}/catalog-products  {name, nameLocalized:{en,ar}, defaultPrice,
    #          status:"INACTIVE"|"ACTIVE", catalogId, categories:[<categoryId int>]}
    #          -> 201 {id, name, groups:[]}
    #   DELETE {base}/catalog-products/{productId}  -> 204
    # `categories` is a list of integer category ids (NOT objects — the API 400s on
    # `{id: …}` with "cannot unmarshal object … of type int64"). Only reached behind
    # `CATALOG_SYNC_ENABLED`.

    async def create_product(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        *,
        name: str,
        price: Any,
        catalog_id: int,
        category_id: int,
        name_ar: str | None = None,
        active: bool = False,
    ) -> Any:
        """Create one product on a Careem outlet's catalog. Defaults to INACTIVE so
        a sync never makes an item live before it has been reviewed."""
        payload = {
            "name": name,
            "nameLocalized": {"en": name, "ar": name_ar or name},
            # float at the wire boundary: json can't serialise a Decimal.
            "defaultPrice": float(price),
            "status": "ACTIVE" if active else "INACTIVE",
            "catalogId": catalog_id,
            "categories": [category_id],
        }
        return await self.request_json(
            session,
            "POST",
            f"{self._outlet_base(company, brand, outlet)}/catalog-products",
            json_body=payload,
        )

    async def delete_product(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        product_id: Any,
    ) -> Any:
        """Delete one product from a Careem outlet's catalog (204, no body)."""
        return await self.request_raw(
            session,
            "DELETE",
            f"{self._outlet_base(company, brand, outlet)}/catalog-products/{product_id}",
        )

    async def update_product(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        product_id: Any,
        *,
        name: str | None = None,
        name_ar: str | None = None,
        description: str | None = None,
        description_ar: str | None = None,
        price: Any | None = None,
        image_url: str | None = None,
        status: str | None = None,
    ) -> Any:
        """Patch one product on a Careem outlet — verified live 2026-09-05.

        The route is **PUT** `catalog-products/{id}` (PATCH 404s; the response is a
        non-JSON body, so this uses `request_raw`). Only the passed fields are sent;
        each localised field carries `{en, ar}`. Used for renames (name/name_ar),
        description (description/description_ar), price (`defaultPrice`), and
        `status` ("ACTIVE"/"INACTIVE") — the last is how an item is
        activated/deactivated on Careem.

        IMAGES: `image_url` writes `images:[{url}]` and REPLACES the images array.
        Careem never fetches a foreign remote URL, so `image_url` must already point
        at Careem's own media host (`_MEDIA_HOST`). The full, verified flow is
        two-step and lives in `set_product_image`: `upload_product_image` (multipart)
        hosts the bytes and returns the media URL, then this PUT associates it. A PUT
        here merges (only the passed fields change), verified live 2026-09-05.
        """
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
            payload["nameLocalized"] = {"en": name, "ar": name_ar or name}
        if description is not None:
            payload["description"] = description
            payload["descriptionLocalized"] = {
                "en": description,
                "ar": description_ar or description,
            }
        if price is not None:
            payload["defaultPrice"] = float(price)
        if status is not None:
            payload["status"] = status
        if image_url is not None:
            payload["images"] = [{"url": image_url}]
        return await self.request_raw(
            session,
            "PUT",
            f"{self._outlet_base(company, brand, outlet)}/catalog-products/{product_id}",
            json_body=payload,
        )

    async def create_category(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        *,
        name: str,
        catalog_id: Any,
        name_ar: str | None = None,
    ) -> Any:
        """Create a subcategory on the outlet's catalog (verified live 2026-09-05):
        POST `catalog-categories` `{name, nameLocalized:{en,ar}, catalogId}` -> the
        new category (with `id`). Starts **INACTIVE** ("offline"); call
        `set_category_status(..., active=True)` to bring it online."""
        return await self.request_json(
            session,
            "POST",
            f"{self._outlet_base(company, brand, outlet)}/catalog-categories",
            json_body={
                "name": name,
                "nameLocalized": {"en": name, "ar": name_ar or name},
                "catalogId": catalog_id,
            },
        )

    async def set_category_status(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        category_id: Any,
        *,
        active: bool,
        name: str | None = None,
        name_ar: str | None = None,
    ) -> Any:
        """Bring a category online/offline, or rename it — PUT `catalog-categories/
        {id}`. A category's online state IS its `status` ("ACTIVE"/"INACTIVE",
        verified live 2026-09-05: an "(Offline)" category is `INACTIVE`). Optionally
        rename via `name`/`name_ar` in the same call. Non-JSON response -> raw."""
        payload: dict[str, Any] = {"status": "ACTIVE" if active else "INACTIVE"}
        if name is not None:
            payload["name"] = name
            payload["nameLocalized"] = {"en": name, "ar": name_ar or name}
        return await self.request_raw(
            session,
            "PUT",
            f"{self._outlet_base(company, brand, outlet)}/catalog-categories/{category_id}",
            json_body=payload,
        )

    async def upload_product_image(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        product_id: Any,
        *,
        image_bytes: bytes,
        filename: str = "image.jpg",
        content_type: str = "image/jpeg",
        field_name: str = "file",
    ) -> Any:
        """Upload a real product image (multipart) — the ONLY way to set a Careem
        image (a remote URL via `update_product` is never fetched, see there).

        Endpoint captured live 2026-09-05: POST `catalog-product/{id}/
        catalog-products-images` (note the singular `catalog-product` segment before
        the id, unlike the plural `catalog-products` used elsewhere), body is
        `multipart/form-data` with the image file -> 201 `{"id": "<name>-<merchantId>
        .jpg"}`. The bytes are hosted on Careem's media CDN immediately, but the
        upload does NOT attach the image to the product — that needs the follow-up
        PUT in `set_product_image`. Returns the served media URL (`_MEDIA_HOST/<id>`),
        or the raw 201 body if the id can't be parsed."""
        url = (
            f"{self._outlet_base(company, brand, outlet)}"
            f"/catalog-product/{product_id}/catalog-products-images"
        )
        resp = await self.request_raw(
            session,
            "POST",
            url,
            files={field_name: (filename, image_bytes, content_type)},
        )
        try:
            body = resp.json()
            image_id = body.get("id") if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001 - fall back to the raw response
            image_id = None
        return f"{_MEDIA_HOST}/{image_id}" if image_id else resp

    async def set_product_image(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        product_id: Any,
        *,
        image_bytes: bytes,
        filename: str = "image.jpg",
        content_type: str = "image/jpeg",
    ) -> str:
        """Upload image bytes AND attach them to the product — the full, verified
        (2026-09-05) way to set a Careem product image. Uploads via
        `upload_product_image` (multipart -> media CDN), then `update_product` with
        the returned media URL to associate it. Returns the media URL. Use a
        distinctive `filename` per product (Careem names the media
        `<filename-stem>-<merchantId>.jpg`, so a shared stem collides)."""
        media_url = await self.upload_product_image(
            session,
            company,
            brand,
            outlet,
            product_id,
            image_bytes=image_bytes,
            filename=filename,
            content_type=content_type,
        )
        if not isinstance(media_url, str):
            raise AggregatorUnavailableError(
                f"{self.channel}: image upload returned no media id for {product_id}"
            )
        await self.update_product(
            session, company, brand, outlet, product_id, image_url=media_url
        )
        return media_url

    async def list_customization_groups(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        product_id: Any,
        *,
        with_options: bool = False,
    ) -> Any:
        """A product's customization (modifier) groups — GET
        `catalog-customization-groups?productId={id}` (the `productId` param is
        required, verified live 2026-09-05). Returns a list of groups, each
        `{id, name, nameLocalized, status, priority, attributes:{selection:{min,max,
        multiSelect}}, products:[{productId}], options:[{id, ...}]}`. The group's
        min/max lives in `attributes.selection`.

        By default each option reads back with an EMPTY name (the real data lives
        in its option-product, which is not fetchable). Pass `with_options=True`
        to add `&options=true` — the param the console uses to expand every option
        to its full `{id, name, nameLocalized:{en,ar}, price, status}` (verified
        live 2026-09-05 by capturing the Customizations tab's own request). This is
        the only way to read Careem option names/prices."""
        params: dict[str, Any] = {"productId": product_id}
        if with_options:
            params["options"] = "true"
        return await self.request_json(
            session,
            "GET",
            f"{self._outlet_base(company, brand, outlet)}/catalog-customization-groups",
            params=params,
        )

    async def create_customization_group(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        product_id: Any,
        *,
        catalog_id: Any,
        name: str,
        options: list[dict[str, Any]],
        name_ar: str | None = None,
        min_select: int = 1,
        max_select: int = 1,
    ) -> Any:
        """Create a customization (modifier) group on a product — verified live
        2026-09-05.

        Careem models modifier OPTIONS as products: each `options[i]` becomes a
        hidden option-product that Careem creates from the definition given here.
        The group links to the parent via `products:[{productId}]` (note the key is
        `productId`, NOT `id` — `id` makes the server resolve product 0 and 404).

        `options` is a list of `{"name", "price", "name_ar", "status"?}` dicts
        (display order = list order; `status` defaults to "ACTIVE" — pass
        "INACTIVE" to create a size that is listed but not orderable, e.g. a size
        held out of stock in MM). Each is expanded to the required Careem shape (`catalogId`,
        `status:"ACTIVE"`, `priority`, `nameLocalized`). The option `price` DOES
        stick — for a price-carrying quantity group (base-0 item) that is the item's
        real price; for a flavour group the options are price 0.

        IMPORTANT: the create call does NOT honour min/max — the group lands with
        `selection {min:0,max:0}` regardless. This method follows the POST with a PUT
        to `catalog-customization-groups/{id}` writing `attributes.selection`
        ({min, max, multiSelect}) so `min_select`/`max_select` actually take effect.
        `multiSelect` is set true when `max_select > 1` (pick several, e.g. a
        box-of-6 flavour group) and false for a single choice (quantity picker).
        """
        expanded = [
            {
                "name": o["name"],
                "price": o.get("price", 0),
                "catalogId": catalog_id,
                "priority": i + 1,
                "status": o.get("status") or "ACTIVE",
                "nameLocalized": {"en": o["name"], "ar": o.get("name_ar") or o["name"]},
            }
            for i, o in enumerate(options)
        ]
        created = await self.request_json(
            session,
            "POST",
            f"{self._outlet_base(company, brand, outlet)}/catalog-customization-groups",
            json_body={
                "name": name,
                "nameLocalized": {"en": name, "ar": name_ar or name},
                "catalogId": catalog_id,
                "status": "ACTIVE",
                "priority": 1,
                "products": [{"productId": product_id}],
                "options": expanded,
            },
        )
        group_id = created.get("id") if isinstance(created, dict) else None
        if group_id is not None:
            await self.set_customization_group_selection(
                session,
                company,
                brand,
                outlet,
                group_id,
                min_select=min_select,
                max_select=max_select,
            )
        return created

    async def set_customization_group_selection(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        group_id: Any,
        *,
        min_select: int,
        max_select: int,
    ) -> Any:
        """Set a customization group's min/max selection — PUT
        `catalog-customization-groups/{id}` with `attributes.selection`
        ({min, max, multiSelect}). This is the ONLY field that changes min/max; the
        top-level minQuantity/maxQuantity on create are ignored (verified live
        2026-09-05). Non-JSON response -> raw."""
        return await self.request_raw(
            session,
            "PUT",
            f"{self._outlet_base(company, brand, outlet)}"
            f"/catalog-customization-groups/{group_id}",
            json_body={
                "attributes": {
                    "selection": {
                        "min": min_select,
                        "max": max_select,
                        "multiSelect": max_select > 1,
                    }
                }
            },
        )

    async def set_customization_option_statuses(
        self,
        session: LoadedSession,
        company: str,
        brand: str,
        outlet: str,
        group: dict[str, Any],
        statuses: dict[str, str],
    ) -> Any:
        """Set the status ("ACTIVE"/"INACTIVE") of options in one customization
        group — PUT `catalog-customization-groups/{id}` echoing the group's own
        options (as `list_customization_groups(with_options=True)` returned them)
        with only `status` changed for the ids in `statuses`.

        NOT YET VERIFIED LIVE. The group PUT is verified for
        `attributes.selection` only (`set_customization_group_selection`); that an
        `options` array on the same PUT updates option status in place, rather
        than being ignored or re-creating the options, is the assumption here.
        `portal_availability` keeps this write dry-run until `careem:options` is
        listed in `PORTAL_AVAILABILITY_LIVE_CHANNELS` — verify it on one size
        first (and read the group back) before listing it."""
        options = []
        for o in group.get("options") or []:
            if not isinstance(o, dict) or o.get("id") is None:
                continue
            row = {
                k: o[k]
                for k in (
                    "id",
                    "name",
                    "nameLocalized",
                    "price",
                    "priority",
                    "catalogId",
                )
                if k in o
            }
            row["status"] = statuses.get(str(o["id"]), o.get("status") or "ACTIVE")
            options.append(row)
        return await self.request_raw(
            session,
            "PUT",
            f"{self._outlet_base(company, brand, outlet)}"
            f"/catalog-customization-groups/{group['id']}",
            json_body={"options": options},
        )

    def _billing_accounts(self, outlets: list[dict[str, Any]]) -> list[dict[str, str]]:
        """The `billableId`/`billableType` list the billing endpoints expect —
        the company, the brand, and every merchant, deduped."""
        accounts: dict[tuple[str, str], dict[str, str]] = {}
        for o in outlets:
            for bid, btype in (
                (o["external_company_id"], "COMPANY"),
                (o["external_brand_id"], "BRAND"),
                (o["external_outlet_id"], "MERCHANT"),
            ):
                if bid and bid != "None":
                    accounts[(bid, btype)] = {
                        "billableId": int(bid) if bid.isdigit() else bid,
                        "billableType": btype,
                    }
        return list(accounts.values())

    # ── sales ───────────────────────────────────────────────────────────────
    async def fetch_sales(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> SalesResult:
        """Two-step: `partner-orders-minimal` lists the ids in the window, then the
        `v2/admin/orders/{id}` detail (the console's order popup) fills each one
        with its items, modifiers, captain, dropoff address and status timeline —
        none of which the minimal feed carries. Detail is best-effort per order: a
        failed detail falls back to the minimal row so the order is never lost."""
        outlets = await self.discover_outlets(session)
        city_id = self._city_id(session)
        orders: list[StandardOrder] = []
        seen: set[str] = set()
        detail_failures = 0
        capped = False
        for outlet in outlets:
            if not outlet["active"]:
                continue
            payload = await self.request_json(
                session,
                "GET",
                f"{_API}/v1/careem/{city_id}/company/{outlet['external_company_id']}"
                f"/brand/{outlet['external_brand_id']}"
                f"/outlet/{outlet['external_outlet_id']}/partner-orders-minimal",
                params={
                    "all_localizations": "true",
                    "startDate": since.strftime("%Y-%m-%d"),
                    "endDate": until.strftime("%Y-%m-%d"),
                },
            )
            for row in _first(payload, "orders", "data") or []:
                minimal = self._order_from(row, outlet["external_outlet_id"])
                if minimal is None:
                    continue
                # `partner-orders-minimal` ignores startDate/endDate (rolling
                # window) AND returns every outlet's orders on each outlet call, so
                # honour the requested range by Dubai business date and dedupe.
                bdate = _dubai_date(minimal.placed_at)
                if not (bdate is None or since.date() <= bdate <= until.date()):
                    continue
                if minimal.external_order_id in seen:
                    continue
                seen.add(minimal.external_order_id)

                if len(seen) > _MAX_DETAIL_FETCHES:
                    capped = True
                    orders.append(minimal)
                    continue
                detail = None
                try:
                    detail = await self._fetch_detail(
                        session, minimal.external_order_id
                    )
                except AggregatorAuthError:
                    raise  # a dead session must stop the pass, not be swallowed
                except Exception:  # noqa: BLE001 — one bad detail must not lose the run
                    logger.exception(
                        "careem order %s detail failed", minimal.external_order_id
                    )
                    detail_failures += 1
                orders.append(
                    self._order_from_detail(detail, minimal)
                    if detail is not None
                    else minimal
                )
        # `partner-orders-minimal` is a rolling window, so a range older than it
        # (a backfill after the session was down, 2026-12-09) silently lists
        # nothing. The billing feed honours the dates and names every order it
        # billed, and the detail endpoint answers for any id, so the orders the
        # window dropped are recovered from there.
        recovered, recover_note = await self._orders_missing_from_window(
            session, outlets, seen, since=since, until=until
        )
        orders.extend(recovered)

        notes = []
        if detail_failures:
            notes.append(f"{detail_failures} order detail(s) unavailable")
        if capped:
            notes.append(f"detail fetch capped at {_MAX_DETAIL_FETCHES}")
        if recover_note:
            notes.append(recover_note)
        return SalesResult(orders=orders, truncation_note="; ".join(notes) or None)

    async def _orders_missing_from_window(
        self,
        session: LoadedSession,
        outlets: list[dict[str, Any]],
        seen: set[str],
        *,
        since: datetime,
        until: datetime,
    ) -> tuple[list[StandardOrder], str | None]:
        """Orders the billing feed has for the window that the rolling order feed
        did not list, each built from its `v2/admin/orders/{id}` detail.

        Only an order whose detail comes back is returned: a billing entry alone
        has no items, time or status, and a thin order would stay that way. Auth
        failures propagate; anything else is a note, never a lost sales pass.
        """
        active = {str(o["external_outlet_id"]) for o in outlets if o.get("active")}
        try:
            entries = await self._billing_entries(session, since=since, until=until)
        except AggregatorAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 — the window's orders still stand
            logger.exception("careem billing-entry gap fill failed")
            return [], f"billing gap fill failed: {exc}"
        missing: dict[str, str] = {}
        for entry in entries:
            ref, outlet = entry.get("referenceId"), entry.get("billableId")
            if not ref or outlet is None or entry.get("billableType") != "MERCHANT":
                continue
            ref, outlet = str(ref), str(outlet)
            if ref in seen or outlet not in active:
                continue
            missing.setdefault(ref, outlet)
        recovered: list[StandardOrder] = []
        failed = 0
        for ref, outlet in missing.items():
            if len(seen) >= _MAX_DETAIL_FETCHES:
                break
            seen.add(ref)
            try:
                detail = await self._fetch_detail(session, ref)
            except AggregatorAuthError:
                raise
            except Exception:  # noqa: BLE001 — one bad detail must not lose the run
                logger.exception("careem recovered order %s detail failed", ref)
                detail = None
            if detail is None:
                failed += 1
                continue
            stub = StandardOrder(external_order_id=ref, external_outlet_id=outlet)
            recovered.append(self._order_from_detail(detail, stub))
        if not missing:
            return recovered, None
        logger.info(
            "careem: recovered %d order(s) from billing beyond the order window"
            " (%d without detail)",
            len(recovered),
            failed,
        )
        note = (
            f"{len(recovered)} order(s) recovered from billing beyond the order window"
        )
        if failed:
            note += f", {failed} without detail"
        return recovered, note

    async def _fetch_detail(
        self, session: LoadedSession, order_id: str
    ) -> dict[str, Any] | None:
        """The rich order detail (`v2/admin/orders/{id}`), or None if it has no
        body. Auth failures propagate; other errors are the caller's to handle."""
        payload = await self.request_json(
            session, "GET", f"{_ORDER_DETAIL}/{order_id}?all_localizations=true"
        )
        if not isinstance(payload, dict):
            return None
        root = payload.get("data", payload)
        return root if isinstance(root, dict) else None

    def _order_from_detail(
        self, detail: dict[str, Any], minimal: StandardOrder
    ) -> StandardOrder:
        """Build the full order from the detail payload, keeping the minimal row's
        outlet/date resolution as the fallback."""
        external = str(_first(detail, "id") or minimal.external_order_id)
        placed_at = _parse_dt(_first(detail, "created_at", "createdAt")) or (
            minimal.placed_at
        )
        bdate = _dubai_date(placed_at)
        price = detail.get("price") if isinstance(detail.get("price"), dict) else {}
        # The shop's sale is the MENU value of the goods — `price.total` /
        # `price.original` (equal on every Careem order seen, and equal to the sum
        # of the item prices and to the settlement statement's gross line). NOT
        # `total_price` / `charge_amount`, which are what the customer was charged
        # WITH Careem's CPlus markup on top and are not the shop's revenue.
        #
        # `sub_total` is deliberately NOT preferred: on a CPlus order Careem reports
        # a sub_total BELOW the menu value (e.g. 93.75 on a 125 menu the customer
        # actually paid 125 for), a Careem-internal figure that understated our
        # gross — and its commission is billed on the full 125. `total`/`original`
        # is the goods value; `sub_total` is only a last-resort fallback. Tax is 0
        # for this (non-tax-registered) merchant.
        gross = _num(_first(price, "total", "original", "sub_total"))
        if gross is None:
            gross = minimal.gross_sales
        merchant = (
            detail.get("merchant") if isinstance(detail.get("merchant"), dict) else {}
        )
        delivery = (
            detail.get("delivery") if isinstance(detail.get("delivery"), dict) else {}
        )
        captain = (
            delivery.get("captain") if isinstance(delivery.get("captain"), dict) else {}
        )
        currency = _currency_code(_first(merchant.get("currency") or {}, "code"))
        return StandardOrder(
            external_order_id=external,
            external_outlet_id=str(
                _first(merchant, "id") or minimal.external_outlet_id
            ),
            business_date=bdate.isoformat() if bdate else minimal.business_date,
            placed_at=placed_at,
            accepted_at=_parse_dt(detail.get("accepted_at")),
            delivered_at=_parse_dt(detail.get("delivered_at")),
            cancelled_at=_parse_dt(detail.get("cancelled_at")),
            status=_first(detail, "status", "state") or minimal.status,
            currency=currency or minimal.currency or "AED",
            customer_address=_careem_address(detail),
            driver_name=_first(captain, "name") or None,
            driver_phone=_first(captain, "mobile", "phone") or None,
            driver_status=_first(delivery, "status") or None,
            status_events=_status_events_from_detail(detail),
            gross_sales=gross if gross is not None else minimal.gross_sales,
            vat_amount=_num(_first(price, "tax")),
            items=_items_from_detail(external, detail.get("items")),
            raw=detail,
        )

    def _order_from(self, row: dict[str, Any], outlet_id: str) -> StandardOrder | None:
        external = _first(row, "id", "orderId", "order_id", "reference")
        if external is None:
            return None
        placed_raw = _first(row, "created_at", "createdAt", "placedAt", "date")
        placed_at = _parse_dt(placed_raw)
        # `partner-orders-minimal` nests the order value under `price.total` and the
        # currency under a `currency` OBJECT (`{code: "AED", …}`), not a string.
        price = _first(row, "price", "totals", "amount")
        price = price if isinstance(price, dict) else {}
        gross = _num(_first(row, "total", "grand_total", "totalAmount"))
        if gross is None:
            gross = _num(_first(price, "total", "grand_total", "amount"))
        items = [
            StandardOrderItem(
                source_key=f"{external}:{idx}",
                item_name=_first(it, "name", "item_name", "title"),
                quantity=_num(_first(it, "quantity", "qty", "count")),
                unit_price=_num(_first(it, "unit_price", "price", "unitPrice")),
                gross_sales=_num(_first(it, "total", "total_price", "amount")),
                amount_is_known=_first(it, "total", "total_price", "amount")
                is not None,
            )
            for idx, it in enumerate(
                _first(row, "items", "orderItems", "lineItems") or []
            )
        ]
        # Attribute the order to the outlet it actually belongs to via its own
        # `merchant.id` — the per-outlet orders endpoint returns every outlet's
        # orders on each call, so the loop's `outlet_id` is not reliable and all
        # orders would collapse onto one branch. Fall back to the loop id.
        merchant = row.get("merchant")
        merchant_id = _first(merchant, "id") if isinstance(merchant, dict) else None
        bdate = _dubai_date(placed_at)
        return StandardOrder(
            external_order_id=str(external),
            external_outlet_id=str(merchant_id or outlet_id),
            business_date=bdate.isoformat() if bdate else None,
            placed_at=placed_at,
            status=_first(row, "status", "state", "orderStatus"),
            currency=_currency_code(_first(row, "currency", "currencyCode")),
            gross_sales=gross,
            commission_amount=_num(_first(row, "commission", "commissionAmount")),
            delivery_fee=_num(_first(row, "delivery_fee", "deliveryFee")),
            vat_amount=_num(_first(row, "tax", "vat", "taxAmount")),
            items=items,
            raw=row,
        )

    # ── finance ─────────────────────────────────────────────────────────────
    async def _invoice_reports(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        """The monthly Tax-Invoice reports whose period falls in the window.

        `billingReports/list` (reportType=INVOICE) is what the console's Finances
        → Invoices tab calls; each row is one billable account's invoice for one
        calendar month, `{id, referenceId, billableId, billableType, startDate,
        endDate}`. Careem publishes an invoice ~a week AFTER the month it covers,
        so the window is widened to at least `_INVOICE_LOOKBACK_DAYS` — a 1-day
        finance sweep would otherwise always miss the just-published prior month.
        """
        outlets = await self.discover_outlets(session)
        accounts = self._billing_accounts(outlets)
        start = min(since, until - timedelta(days=_INVOICE_LOOKBACK_DAYS))
        reports: list[dict[str, Any]] = []
        page = 0
        for _ in range(_MAX_PAYOUT_PAGES):
            body = {
                "tenant": _TENANT,
                "billingAccounts": accounts,
                "startDate": start.strftime("%Y-%m-%dT00:00:00"),
                "endDate": until.strftime("%Y-%m-%dT23:59:59"),
                "entryType": "FOOD_ORDER",
                "reportType": "INVOICE",
                "pageNumber": page,
                "pageSize": _PAGE_SIZE,
            }
            data = await self.request_json(
                session,
                "POST",
                f"{_API}/v1/billing/billingReports/list",
                json_body=body,
            )
            rows = data.get("reports", []) or []
            reports.extend(r for r in rows if str(r.get("status")) == "SUCCESS")
            info = data.get("paginationInfo") or {}
            total = info.get("totalRecords", 0)
            page += 1
            if not rows or page * _PAGE_SIZE >= total:
                break
        return reports

    async def _download_invoice_pdf(
        self, session: LoadedSession, report: dict[str, Any]
    ) -> tuple[bytes, str] | None:
        """Resolve a report's pre-signed PDF URL and fetch the bytes.

        The download endpoint returns `{"fileUrl": "<S3 pre-signed URL>"}` (valid
        ~7 days); the S3 URL itself is public (the signature is the auth), so it is
        fetched with a plain client, not the Careem session.
        """
        rid = report.get("id")
        billable_id = report.get("billableId")
        billable_type = report.get("billableType")
        if rid is None or billable_id is None or not billable_type:
            return None
        meta = await self.request_json(
            session,
            "GET",
            f"{_API}/v1/billing/billingReports/{rid}/download",
            params={
                "billableId": str(billable_id),
                "billableType": str(billable_type),
                "tenant": _TENANT,
            },
        )
        file_url = meta.get("fileUrl") if isinstance(meta, dict) else None
        if not file_url:
            return None
        async with httpx.AsyncClient(timeout=_S3_TIMEOUT) as client:
            resp = await client.get(file_url)
        if resp.status_code != 200 or not resp.content:
            return None
        filename = file_url.split("?", 1)[0].rsplit("/", 1)[-1] or f"careem-{rid}.pdf"
        return resp.content, filename

    async def fetch_statements(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> StatementsResult:
        """Careem's monthly Tax Invoices — the VAT documents finance claims against.

        There is no per-order settlement statement (the order feed carries no
        fees), but Careem issues one Tax Invoice PDF per billable account per
        month with the platform / processing / CPlus fee breakdown. This
        enumerates them and archives each PDF, keyed on its invoice number, so a
        rerun re-links rather than duplicates. Best-effort per invoice: a download
        that fails still yields the statement metadata (period + invoice number),
        so the row exists and a later pass can attach the document.
        """
        try:
            reports = await self._invoice_reports(session, since=since, until=until)
        except Exception as exc:  # noqa: BLE001 — surface, don't crash the sweep
            return StatementsResult(
                statements=[], truncation_note=f"careem invoice list failed: {exc}"
            )
        statements: list[StandardStatement] = []
        for report in reports:
            ref = report.get("referenceId")
            rid = report.get("id")
            statement_id = str(ref or f"CAREEM_INVOICE_{rid}")
            stmt = StandardStatement(
                statement_id=statement_id,
                period_start=_date_str(report.get("startDate")),
                period_end=_date_str(report.get("endDate")),
                currency="AED",
                external_outlet_id=(
                    str(report.get("billableId"))
                    if report.get("billableId") is not None
                    else None
                ),
                raw=report,
            )
            try:
                pdf = await self._download_invoice_pdf(session, report)
            except Exception:  # noqa: BLE001 — one bad download must not drop the row
                pdf = None
                logger.exception("careem invoice %s download failed", statement_id)
            if pdf is not None:
                body, filename = pdf
                # Blocking GCS upload — off the event loop.
                stored = await asyncio.to_thread(
                    store_statement_invoice,
                    channel=self.channel,
                    statement_id=statement_id,
                    filename=filename,
                    body=body,
                    content_type="application/pdf",
                )
                if stored is not None:
                    stmt = replace(
                        stmt,
                        invoice_object_key=stored.object_key,
                        invoice_content_type=stored.content_type,
                        invoice_original_filename=stored.original_filename,
                        invoice_fetched_at=stored.fetched_at,
                    )
            statements.append(stmt)
        return StatementsResult(statements=statements)

    async def fetch_finance(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> FinanceResult:
        """Careem finance: the monthly Tax-Invoice PDFs, the payout feed, AND the
        per-order billing entries.

        Careem is the one channel whose per-order economics (commission, payment
        fee, CPlus fee, and their VAT) are absent from the order feed — they live
        on the billing settlement, reachable near-real-time via `billingEntries`.
        This overrides the base statements-then-payouts wrapper to also read those
        entries, so each is turned into (a) a fee patch applied to the stored order
        and (b) itemised statement lines carrying the VAT-on-fees distinctly.
        """
        statements_res = await self.fetch_statements(session, since=since, until=until)
        payouts_res = await self.fetch_payouts(session, since=since, until=until)
        try:
            entries = await self._billing_entries(session, since=since, until=until)
            entry_statements, order_fee_updates, entries_note = (
                self._finance_from_entries(entries)
            )
        except AggregatorAuthError:
            raise
        except Exception as exc:  # noqa: BLE001 — surface, don't crash the sweep
            entry_statements, order_fee_updates = [], []
            entries_note = f"careem billing entries failed: {exc}"
        notes = [
            n
            for n in (
                statements_res.truncation_note,
                payouts_res.truncation_note,
                entries_note,
            )
            if n
        ]
        return FinanceResult(
            statements=statements_res.statements + entry_statements,
            payouts=payouts_res.payouts,
            order_fee_updates=order_fee_updates,
            truncation_note=" | ".join(notes) if notes else None,
        )

    async def _billing_entries(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> list[dict[str, Any]]:
        """Every per-order billing entry in the window, paginated. Same auth and
        billing-account scope as the payout feed."""
        outlets = await self.discover_outlets(session)
        accounts = self._billing_accounts(outlets)
        entries: list[dict[str, Any]] = []
        page = 0
        for _ in range(_MAX_PAYOUT_PAGES):
            data = await self.request_json(
                session,
                "POST",
                f"{_API}/v1/billing/billingEntries/list",
                json_body={
                    "tenant": _TENANT,
                    "billingAccounts": accounts,
                    "startDate": since.strftime("%Y-%m-%dT00:00:00"),
                    "endDate": until.strftime("%Y-%m-%dT23:59:59"),
                    "entryType": _ENTRY_TYPE,
                    "pageNumber": page,
                    "pageSize": _PAGE_SIZE,
                },
            )
            rows = data.get("billingEntries", []) or []
            entries.extend(rows)
            info = data.get("paginationInfo") or {}
            total = info.get("totalRecords", 0)
            page += 1
            if not rows or page * _PAGE_SIZE >= total:
                break
        else:
            logger.warning(
                "careem billing entries hit the %d-page cap (%d rows so far)",
                _MAX_PAYOUT_PAGES,
                len(entries),
            )
        return entries

    def _finance_from_entries(
        self, entries: list[dict[str, Any]]
    ) -> tuple[list[StandardStatement], list[StandardOrder], str | None]:
        """Turn per-order billing entries into fee patches + itemised statements.

        Fees are booked VAT-INCLUSIVE on the order (so `gross - commission -
        payment - marketing == payout`, the invariant every channel's economics
        rests on), while the statement lines keep each fee and its VAT as separate
        rows so the VAT-on-fees is tracked distinctly. Statements are grouped one
        per outlet per calendar month, so a re-run over any window converges on the
        same rows (line `source_key` is stable per order+category).
        """
        order_fee_updates: list[StandardOrder] = []
        # (outlet, YYYYMM) -> {"lines": [...], "period_start", "period_end"}
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        skipped = 0
        for entry in entries:
            ref = entry.get("referenceId")
            outlet = entry.get("billableId")
            if not ref or outlet is None or entry.get("billableType") != "MERCHANT":
                skipped += 1
                continue
            ref, outlet = str(ref), str(outlet)
            biz_date = _dubai_date(_parse_dt(entry.get("transactionDate")))
            line_date = biz_date.isoformat() if biz_date else None

            tx: dict[str, Decimal] = {}
            for t in entry.get("transactions", []) or []:
                val = _num(t.get("transactionValue"))
                if val is not None:
                    tx[t.get("transactionType")] = val

            def _mag(key: str) -> Decimal:
                return abs(tx.get(key, Decimal("0")))

            gross = _mag(_TX_GROSS) or _num(entry.get("totalAmount")) or Decimal("0")
            platform, platform_vat = _mag(_TX_PLATFORM), _mag(_TX_PLATFORM_TAX)
            processing, processing_vat = _mag(_TX_PROCESSING), _mag(_TX_PROCESSING_TAX)
            cplus, cplus_vat = _mag(_TX_CPLUS), _mag(_TX_CPLUS_TAX)
            net = _num(entry.get("totalPayoutAmount"))

            order_fee_updates.append(
                StandardOrder(
                    external_order_id=ref,
                    external_outlet_id=outlet,
                    gross_sales=gross or None,
                    # VAT-inclusive fee totals, so the net invariant holds.
                    commission_amount=platform + platform_vat,
                    payment_fee=processing + processing_vat,
                    marketing_fee=cplus + cplus_vat,
                    net_payable=net,
                )
            )

            month = line_date[:7].replace("-", "") if line_date else "unknown"
            statement_id = f"CAREEM-ENTRIES-{outlet}-{month}"
            group = groups.setdefault(
                (outlet, month),
                {"statement_id": statement_id, "lines": [], "dates": set()},
            )
            if line_date:
                group["dates"].add(line_date)
            specs = [
                ("gross_sales", "gross_sales", gross),
                ("fee", "commission", -platform),
                ("vat", "commission_vat", -platform_vat),
                ("fee", "payment_handling", -processing),
                ("vat", "payment_handling_vat", -processing_vat),
                ("fee", "cplus_fee", -cplus),
                ("vat", "cplus_vat", -cplus_vat),
                ("net_payable", "net_payable", net or Decimal("0")),
            ]
            for line_type, fee_category, amount in specs:
                if amount == Decimal("0"):
                    continue
                group["lines"].append(
                    StandardStatementLine(
                        source_key=f"{statement_id}:{ref}:{fee_category}",
                        statement_id=statement_id,
                        external_order_id=ref,
                        line_date=line_date,
                        line_type=line_type,
                        fee_category=fee_category,
                        description=f"Careem billing entry {fee_category.replace('_', ' ')}",
                        amount=amount,
                        currency="AED",
                    )
                )

        statements: list[StandardStatement] = []
        for (outlet, _month), group in groups.items():
            dates = sorted(group["dates"])
            statements.append(
                StandardStatement(
                    statement_id=group["statement_id"],
                    period_start=dates[0] if dates else None,
                    period_end=dates[-1] if dates else None,
                    currency="AED",
                    external_outlet_id=outlet,
                    lines=group["lines"],
                )
            )
        note = (
            f"{skipped} billing entr(y/ies) skipped (not a merchant order)"
            if skipped
            else None
        )
        return statements, order_fee_updates, note

    async def fetch_payouts(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> PayoutsResult:
        outlets = await self.discover_outlets(session)
        accounts = self._billing_accounts(outlets)
        payouts: list[StandardPayout] = []
        page = 0
        for _ in range(_MAX_PAYOUT_PAGES):
            body = {
                "tenant": _TENANT,
                "billingAccounts": accounts,
                "startDate": since.strftime("%Y-%m-%dT00:00:00"),
                "endDate": until.strftime("%Y-%m-%dT23:59:59"),
                "pageNumber": page,
                "pageSize": _PAGE_SIZE,
            }
            data = await self.request_json(
                session,
                "POST",
                f"{_API}/v1/billing/payoutRequests/list",
                json_body=body,
            )
            rows = data.get("payoutRequests", []) or []
            for row in rows:
                payouts.append(self._payout_from(row))
            info = data.get("paginationInfo") or {}
            total = info.get("totalRecords", 0)
            page += 1
            if not rows or page * _PAGE_SIZE >= total:
                break
        else:
            # The loop exhausted the cap without a natural stop — a bad/absent
            # `totalRecords` that never satisfies the break. Stop rather than
            # hammer the console; the payouts gathered so far are still returned.
            logger.warning(
                "%s payout pagination hit the %d-page cap (%d rows so far); "
                "results may be truncated",
                self.channel,
                _MAX_PAYOUT_PAGES,
                len(payouts),
            )
        note = None
        if not payouts:
            # The endpoint exists and is called with the same billing accounts
            # that successfully list Tax Invoices. An empty list is the portal's
            # answer, not a fetch bug: Careem settles via the monthly Tax Invoice
            # (`billingReports/list`), not a payout-request feed. Documented in
            # `docs/integrators-and-aggregators.md` — do not invent a scraper.
            note = (
                "Careem has no payout-request feed beyond the monthly Tax Invoice "
                "(billingReports/list). payoutRequests/list returned no rows."
            )
        return PayoutsResult(payouts=payouts, truncation_note=note)

    def _payout_from(self, row: dict[str, Any]) -> StandardPayout:
        amount = _first(row, "amount", "payoutAmount", "transferAmount")
        return StandardPayout(
            transfer_id=str(_first(row, "id", "payoutId", "reference", "transferId")),
            transfer_date=_date_str(_first(row, "createdAt", "date", "payoutDate")),
            payment_due_date=_date_str(_first(row, "dueDate", "expectedDate")),
            transfer_amount=_num(amount),
            transfer_status=_first(row, "status", "state"),
            payment_reference=_first(row, "reference", "referenceNumber"),
            currency=(amount.get("currency") if isinstance(amount, dict) else None)
            or "AED",
        )


def _parse_dt(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _dubai_date(dt: datetime | None) -> date | None:
    """The Dubai calendar date of an instant (assume UTC if naive) — the business
    day the order belongs to, matching the ingest's Dubai-aligned range window."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_DUBAI).date()


def _date_str(value: Any) -> str | None:
    dt = _parse_dt(value)
    if dt:
        return dt.strftime("%Y-%m-%d")
    return value if isinstance(value, str) and len(value) == 10 else None


#: The module-level singleton, matching the grubops/foodics providers — it is
#: stateless (the session is passed in per call), so sharing it is free.
provider = CareemClient()
