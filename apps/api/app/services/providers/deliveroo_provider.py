"""Deliveroo Partner Hub console API, as the SPA calls it.

Deliveroo publishes no partner API this shop is on. The Partner Hub login is
`POST /api/session` with the stored email/password; that returns an
`access_token` JWT (identity.deliveroo.com, `amr=pwd`). The SPA stores it as
the `token` cookie *and* sends `Authorization: Bearer`. Cookie-only replay of
an expired Chrome capture is why earlier VM sweeps 401'd; Bearer + a fresh
JWT is what `/api/session` and the restaurant/invoice endpoints accept.

Two data paths, confirmed against the live hub from the production VM:

- **Sales** — `GET /api/restaurants/{id}/orders?start_date&end_date` lists the
  window (one row per order: number, status, fils amount, placed_at). Line
  items come from `GET /api/orders/{order_id}`. Restaurant ids are the same
  outlet ids seeded in `aggregator_branch_map` (693359 / 693360 / 693361).

- **Finance** — `GET /api/invoices?org_id=` returns the published statements
  (totals, period, due date, download links). Per-order settlement lines still
  come from `statement_csv` when Cloudflare lets the download through; a 403
  on the file is truncation, not a dead session.

The reconstructed `POST /api/reporting_platform/reports` path 404/401s; the
hub never served reports that way to this token.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import logging
import uuid
from contextvars import ContextVar
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionFactory
from app.core.money import money_or_none
from app.models.aggregator import (
    CHANNEL_DELIVEROO,
    GRAIN_LINE,
    SESSION_LIVE,
    AggregatorBranchMap,
)
from app.models.base import utcnow
from app.services.aggregators.modifiers import expand_modifiers
from app.services.aggregators.normalized import (
    PayoutsResult,
    SalesResult,
    StandardOrder,
    StandardOrderItem,
    StandardPayout,
    StandardStatement,
    StandardStatementLine,
    StandardStatusEvent,
    StatementsResult,
)
from app.services.aggregators.session_store import LoadedSession
from app.services.aggregators.statement_docs import (
    StoredStatementInvoice,
    store_statement_invoice,
)
from app.services.providers._agg_parse import DUBAI_TZ as _BUSINESS_TZ
from app.services.providers._agg_parse import first_present as _first
from app.services.providers._agg_parse import parse_money as _num
from app.services.providers.aggregator_base import (
    _HAS_CURL_CFFI,
    AggregatorAuthError,
    AggregatorUnavailableError,
    BaseAggregatorClient,
)

logger = logging.getLogger(__name__)

_HUB = "https://partner-hub.deliveroo.com"
_API = f"{_HUB}/api"
_LOGIN_URL = f"{_API}/session"
_REFRESH_URL = f"{_API}/session/refresh"

#: The self-serve Menu Manager API — a DIFFERENT host from the hub, reached with
#: the same `token` JWT as `Authorization: Bearer` (verified live 2026-09-15: the
#: session's `token` cookie authenticates it over httpx, so menu WRITES need no
#: headed worker, unlike the webrom READ menu). Whole-draft model: GET a draft,
#: mutate its `menu`, PATCH it back, POST publish. One draft per org for the
#: self-serve (non-Foodics) outlets; `branch_drn_ids` says which outlets it serves.
_SELFSERVE = "https://restaurant-hub-api.deliveroo.net/api/menus_api/selfserve"

#: The Live Orders ("web ROM") host: the Hub's Live orders → "Menu items" tab,
#: where staff mark an item In stock / Sold out today / Off the menu. That is
#: the ONLY availability Deliveroo has — the self-serve draft carries none
#: (`availability` is null on every draft item) — and it applies to the live
#: menu at once, with no draft publish. Reached server-side (verified on the VM
#: 2026-12-18): `POST {_HUB}/api-gw/webrom/logon-pass {restaurant_id: <branch
#: DRN>}` (the numeric id → 400 "Invalid restaurant_id") mints a one-time pass,
#: `POST {_WEBROM}/logon-with-pass {pass}` trades it for a `token`, and every
#: webrom call carries `x-session-auth: <numeric id>:<token>`.
_WEBROM = "https://api.webrom.restaurants.deliveroo.com"
_WEBROM_CLIENT = {"X-Roo-Restaurant-Manager-Client": "web-rom"}

#: Webrom item statuses: in stock, "Sold out today", "Off the menu".
WEBROM_ACTIVE = "ACTIVE"
WEBROM_UNAVAILABLE = "UNAVAILABLE"
WEBROM_NOT_OFFERED = "NOT_OFFERED"

#: The org and outlet ids are read from the DB ONLY — the org from
#: `aggregator_account.extras.org_id`, the outlets from the `aggregator_branch_map`
#: rows for this channel. There are deliberately NO hard-coded fallbacks: the old
#: `_DEFAULT_ORG_ID`/`_DEFAULT_RESTAURANT_IDS` duplicated DB data, went stale (they
#: never had the Karama outlet), and silently masked missing config as a wrong-scope
#: 200-but-empty pull. When the DB genuinely lacks this config the provider raises
#: `AggregatorUnavailableError` (loud, retry-later) instead of guessing.

#: Re-login this far before JWT `exp` so a sweep never presents an expired
#: Bearer. The identity token this login mints lasts under an hour.
_REFRESH_SKEW = timedelta(minutes=5)

#: Whether this sweep has already re-minted after a stale-token 401, so a second
#: 401 in the same sweep does not drive a second full login. A `ContextVar`, not
#: an attribute on the module-singleton provider (F-AGG-13): the two overlapping
#: Deliveroo sweeps (`_SALES_LOCK`/`_RANGE_LOCK`) run as separate asyncio tasks
#: with separate contexts, so an instance flag let one sweep's remint suppress
#: the other's, or one sweep's `prepare_session` reset the flag out from under a
#: mid-flight remint. Per-context, each sweep re-mints at most once, independently.
_remint_attempted: ContextVar[bool] = ContextVar(
    "deliveroo_remint_attempted", default=False
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _fils(value: Any) -> Decimal | None:
    """Partner Hub money: `{fractional: 4000}` is AED 40.00 (fils / 100)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict):
        fractional = value.get("fractional")
        if fractional is None:
            return _num(value.get("formatted") or value.get("amount"))
        return money_or_none(Decimal(str(fractional)) / Decimal(100))
    return money_or_none(value)


def _as_list(payload: Any, *keys: str) -> list[Any]:
    """A list out of a payload that is either a bare list or wraps one under a
    known key (`reports`, `invoices`, `data`)."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _raw_modifiers(item: dict[str, Any]) -> list[Any]:
    """Flatten Deliveroo's modifier/option payload to a list of option dicts.

    Two shapes are observed on the Partner Hub:

    1. Nested groups — ``item.modifiers = [{name, options: [{id, name, qty, price}]}]``
    2. Flat list  — ``item.options`` / ``item.addons`` / ``item.modifier_items``

    In either case the result is a flat list of individual option objects that
    ``expand_modifiers`` can digest.  The modifier-group name is intentionally
    discarded here; it is decorative for analytics and adding it would invent a
    second "option" row for the group itself.
    """
    groups = item.get("modifiers")
    if isinstance(groups, list) and groups:
        flat: list[Any] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            inner = (
                group.get("options")
                or group.get("modifier_items")
                or group.get("items")
            )
            if isinstance(inner, list):
                flat.extend(inner)
            else:
                # Group entry has no sub-list — treat it as the option itself.
                flat.append(group)
        if flat:
            return flat
    for key in ("options", "addons", "modifier_items"):
        candidates = item.get(key)
        if isinstance(candidates, list) and candidates:
            return candidates
    return []


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_date(value: Any) -> date | None:
    """A `date` from an ISO string, a Deliveroo `Wed 3 Sep 2025` label, or a
    datetime — else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%a %d %b %Y", "%d %b %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _utc_to_business(value: str | None) -> datetime | None:
    """Deliveroo's statement CSV states delivery time in UTC; the shop books it
    to the Dubai (UTC+4) business day, so an evening order is not shunted a day
    back."""
    if not value or not value.strip():
        return None
    try:
        naive = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return _parse_dt(value)
    return naive.replace(tzinfo=timezone.utc).astimezone(_BUSINESS_TZ)


def _jwt_exp(token: str) -> datetime | None:
    try:
        payload = token.split(".")[1]
        pad = "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload + pad))
        exp = data.get("exp")
        if exp is None:
            return None
        return datetime.fromtimestamp(int(exp), tz=timezone.utc)
    except Exception:  # noqa: BLE001 — a malformed JWT is "no expiry", not a crash
        return None


def _restaurant_ids_from_login(body: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for company in body.get("restaurant_companies") or []:
        if not isinstance(company, dict):
            continue
        for row in company.get("restaurants") or []:
            if isinstance(row, dict) and row.get("id"):
                ids.append(str(row["id"]))
    return ids


def _restaurant_records_from_login(body: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Map each outlet's numeric id -> `{"drn_id", "status"}`.

    The numeric id scopes the sales `GET /api/restaurants/{id}/orders` read; the
    opening-hours WRITE wants the `drn_id` instead. Verified live 2026-09-05: a
    `PUT /api/restaurants/{numericId}/opening_hours` returns 204 but does NOT
    persist (read-back empty — the old "vestigial" symptom), while the same PUT to
    `/restaurants/{drnId}/opening_hours` with a bare-array body does persist — but
    ONLY for a restaurant whose `status` is `OPEN`. A `READY_TO_OPEN` / `CLOSED`
    outlet answers the PUT 204 and silently drops it, so the write path checks the
    status first. Both ids and the status live side by side on each
    `restaurant_companies[].restaurants[]` row of the login / `GET /api/session`
    body."""
    out: dict[str, dict[str, str]] = {}
    for company in body.get("restaurant_companies") or []:
        if not isinstance(company, dict):
            continue
        for row in company.get("restaurants") or []:
            if isinstance(row, dict) and row.get("id") and row.get("drn_id"):
                out[str(row["id"])] = {
                    "drn_id": str(row["drn_id"]),
                    "status": str(row.get("status") or ""),
                }
    return out


def _outlet_ids_in(tokens: dict) -> bool:
    """Whether a token blob already carries this account's outlet ids."""
    raw = tokens.get("restaurant_ids") or tokens.get("restaurantIds")
    if isinstance(raw, list) and raw:
        return True
    if isinstance(raw, str) and raw.strip():
        return True
    extras = tokens.get("restaurants")
    return isinstance(extras, list) and bool(extras)


async def _outlet_ids_from_map(db: AsyncSession) -> list[str]:
    """This account's Deliveroo outlet ids from `aggregator_branch_map` — the DB
    row that already holds them, so the sweep does not depend on a code constant
    that (by construction) never had the Karama outlet."""
    rows = await db.scalars(
        select(AggregatorBranchMap.external_outlet_id).where(
            AggregatorBranchMap.channel == CHANNEL_DELIVEROO,
            AggregatorBranchMap.is_active.is_(True),
            AggregatorBranchMap.external_outlet_id.is_not(None),
        )
    )
    return [str(x) for x in rows if x]


#: Deliveroo's order-detail `timeline`, in lifecycle order, paired with the
#: normalized status word each key maps to. `_merge_order_detail` walks this to
#: build `StandardOrder.status_events`: a key whose timestamp is present emits one
#: tz-aware event, sequenced by its position here; an absent/null timestamp is a
#: step that has not happened yet, so it emits nothing. Deliveroo exposes the
#: richest per-order lifecycle of any channel, so it is captured in full (the
#: terminal delivered/cancelled step is appended separately, timed by its own
#: `delivered_at` / `cancelled_at`).
_TIMELINE_STEPS: tuple[tuple[str, str], ...] = (
    ("placed_at", "placed"),
    ("accepted_at", "accepted"),
    ("confirmed_at", "confirmed"),
    ("prepare_for", "prepare_for"),
    ("delivery_picked_up_at", "picked_up"),
)

#: Terminal status words that close the lifecycle; the appended terminal event
#: uses the order's own `status` word, so only these emit a final step.
_TERMINAL_STATUSES = frozenset({"delivered", "cancelled", "canceled", "rejected"})


class DeliverooClient(BaseAggregatorClient):
    channel = CHANNEL_DELIVEROO
    # Partner Hub is Cloudflare-fronted. The JSON API tolerates plain httpx, but
    # the invoice FILE download (`/invoices/{id}/download`) answers httpx with a
    # Cloudflare 403 HTML interstitial — verified live: the identical request via
    # curl_cffi impersonating Chrome + the session's cf_clearance cookie returns
    # the real CSV/PDF (200). So impersonate, which the whole provider then uses.
    uses_tls_impersonation = True

    def __init__(self, *, timeout: float | None = None) -> None:
        super().__init__(timeout=timeout)
        # The in-band re-mint is guarded to one attempt per sweep by the
        # module-level `_remint_attempted` ContextVar, NOT by an attribute here.
        # Note what is also NOT here any more: a stashed `AsyncSession`.
        # `prepare_session` used to keep the caller's session on `self` so a
        # mid-sweep 401 could re-mint through it, and the reasoning
        # ("leader-locked, one caller at a time") was about concurrency when the
        # problem was LIFETIME. This is a module-level singleton, so the handle
        # outlived the `async with AsyncSessionFactory()` block it came from, and
        # the re-mint's write opened a transaction inside a scope that had already
        # exited — nobody left to commit or roll it back. On 2026-09-06 one of
        # those sat open for three hours holding a row lock on `aggregator_session`;
        # nine backends queued behind it and the API 503'd. A per-instance remint
        # flag was the same class of bug (shared singleton state across the two
        # concurrent sweeps), which is why the flag is a ContextVar now (F-AGG-13).

    def build_headers(
        self, session: LoadedSession, extra: dict[str, str] | None = None
    ) -> dict[str, str]:
        """Cookie `token` plus `Authorization: Bearer` — the SPA sends both.

        `/api/session` and `/api/invoices` accept the JWT as the `token` cookie;
        some routes only accept the Bearer. Sending both matches the browser.
        """
        headers = super().build_headers(session, extra)
        token = (session.tokens or {}).get("access_token") or (
            session.cookies or {}
        ).get("token")
        if token:
            # The session token is the ONE source of truth for the Bearer. A
            # captured `authorization` can ride in via `header_profile` — the headed
            # worker snapshots its request headers, Bearer included — and it goes
            # stale ~47 min after capture (the identity JWT's life). Deferring to it
            # made every server-side httpx re-mint replay that dead Bearer while the
            # data endpoints 401'd, even though `_login` had just minted a good token
            # (the 2026-09-20 outage: sales sweeps green for days, then 401 from 10:58
            # the first hour after a 09:12 headed relogin poisoned the profile). So
            # always overwrite: drop any inherited authorization, set the fresh one.
            for key in [k for k in headers if k.lower() == "authorization"]:
                del headers[key]
            headers["Authorization"] = f"Bearer {token}"
        org = self._org_id(session)
        headers.setdefault("X-Roo-Org-Id", org)
        headers.setdefault("X-Hub-Api-Caller", "partner-hub")
        headers.setdefault("Origin", _HUB)
        headers.setdefault("Referer", f"{_HUB}/analytics?orgId={org}")
        headers.setdefault("Accept", "application/json, text/plain, */*")
        return headers

    def _org_id(self, session: LoadedSession) -> str:
        """The `orgId` / `org_id` every call is scoped to.

        Resolved by `_augment_from_db` before the sweep, so by the time this runs
        it is present. If it is genuinely missing (no session token, no account
        `extras.org_id`) the channel cannot be scoped — raise rather than guess a
        stale default that returns a wrong-scope 401.
        """
        for source in (session.tokens or {}, session.header_profile or {}):
            value = _first(
                source, "org_id", "orgId", "organisation_id", "organization_id"
            )
            if value:
                return str(value)
        raise AggregatorUnavailableError(
            "deliveroo: no org_id (set aggregator_account.extras.org_id)"
        )

    def _restaurant_ids(self, session: LoadedSession) -> list[str]:
        tokens = session.tokens or {}
        raw = tokens.get("restaurant_ids") or tokens.get("restaurantIds")
        if isinstance(raw, list) and raw:
            return [str(x) for x in raw if x]
        if isinstance(raw, str) and raw.strip():
            return [part.strip() for part in raw.split(",") if part.strip()]
        extras = tokens.get("restaurants")
        if isinstance(extras, list) and extras:
            return [str(x) for x in extras if x]
        raise AggregatorUnavailableError(
            "deliveroo: no outlet ids (seed aggregator_branch_map for deliveroo)"
        )

    async def get_opening_hours(self, session: LoadedSession, outlet_id: str) -> Any:
        """One outlet's weekly opening hours, read server-side (no headed worker).

        `GET /api/restaurants/{id}/opening_hours` -> `{hours:[{day_of_week,
        local_start_time, local_end_time}]}`. The Partner Hub SPA stopped *firing*
        this on page load (it was restructured onto an /api-gw/ gateway, 2026-09),
        so the passive page-capture returned nothing — but the endpoint itself is
        live and replays fine over the TLS-impersonating transport with the session's
        cf_clearance (verified on the VM: 200 for all three MM outlets). So hours are
        a direct read like Careem/Noon, not a worker push. The menu still needs the
        headed worker: its webrom host wants a `logon-pass` token the SPA mints with
        context this server call cannot reproduce (`403 Invalid access check`)."""
        return await self.request_json(
            session, "GET", f"{_API}/restaurants/{outlet_id}/opening_hours"
        )

    async def _restaurant_record(
        self, session: LoadedSession, outlet_id: str
    ) -> dict[str, str]:
        """The `{"drn_id", "status"}` record for a numeric outlet id. From the
        session's cached map (built at login), else a live `GET /api/session`; the
        result is cached back onto the in-memory session for the rest of the sweep.
        Raises if the outlet is not found."""
        tokens = session.tokens or {}
        recs = tokens.get("restaurant_records")
        if isinstance(recs, dict) and isinstance(recs.get(str(outlet_id)), dict):
            return recs[str(outlet_id)]
        body = await self.request_json(session, "GET", _LOGIN_URL)
        fresh = _restaurant_records_from_login(body if isinstance(body, dict) else {})
        if isinstance(fresh.get(str(outlet_id)), dict):
            session.tokens = {
                **tokens,
                "restaurant_records": {**(recs or {}), **fresh},
            }
            return fresh[str(outlet_id)]
        raise AggregatorUnavailableError(
            f"deliveroo: no restaurant record for outlet {outlet_id} "
            "(GET /api/session returned none)"
        )

    async def restaurant_drn(self, session: LoadedSession, outlet_id: str) -> str:
        """The `drn_id` (restaurant UUID) for a numeric outlet id — the id the
        opening-hours WRITE must address."""
        drn = (await self._restaurant_record(session, outlet_id)).get("drn_id")
        if not drn:
            raise AggregatorUnavailableError(
                f"deliveroo: no drn_id for outlet {outlet_id}"
            )
        return drn

    async def restaurant_status(self, session: LoadedSession, outlet_id: str) -> str:
        """The marketplace `status` for a numeric outlet id (e.g. `OPEN`,
        `READY_TO_OPEN`, `CLOSED`). An opening-hours PUT only persists when this is
        `OPEN` — the hours writer checks it before a live write."""
        return (await self._restaurant_record(session, outlet_id)).get("status") or ""

    async def put_opening_hours(
        self, session: LoadedSession, outlet_id: str, hours: list[dict[str, Any]]
    ) -> Any:
        """Write one outlet's weekly opening hours.

        `PUT /api/restaurants/{drn_id}/opening_hours` with a **bare array** body of
        `{day_of_week, local_start_time, local_end_time}` rows (day_of_week 0=Sunday,
        matching MM's weekday numbering). Full-replace: any weekday absent from the
        array is closed. `outlet_id` is the caller's numeric id; the path id is its
        `drn_id` (UUID), resolved via `restaurant_drn` — verified live 2026-09-05
        that the numeric-id PUT + `{hours:[...]}` wrapper returns 204 but does not
        persist, while the drn-id PUT + bare array does. Dry-run writers never reach
        here; a live write is behind `CATALOG_SYNC_ENABLED`.

        Returns **204 No Content** on success, so this uses `request_raw`, not
        `request_json` — the empty body is the success, and parsing it as JSON was
        mis-recording a successful write as a failure.
        """
        drn = await self.restaurant_drn(session, outlet_id)
        return await self.request_raw(
            session,
            "PUT",
            f"{_API}/restaurants/{drn}/opening_hours",
            json_body=hours,
        )

    # ── Self-serve Menu Manager (catalog-sync writer) ─────────────────────────
    # The non-Foodics outlets (DSO) are edited through the self-serve draft model
    # on `restaurant-hub-api.deliveroo.net`, authenticated by the session's `token`
    # JWT as a Bearer — no headed worker. The token is short-lived, so these ride
    # the same `_remint_after_stale_token` recovery as every other call. A live
    # write is only ever reached behind `CATALOG_SYNC_ENABLED`.

    def _org_drn(self, session: LoadedSession) -> str:
        """The org's DRN (a UUID), distinct from the numeric `orgId` — the
        self-serve API scopes drafts by it. Stored on the account's extras
        (`org_drn_id`) since it is not in the JWT."""
        for source in (session.tokens or {}, session.header_profile or {}):
            value = _first(source, "org_drn_id", "org_drn", "organisation_drn_id")
            if value:
                return str(value)
        raise AggregatorUnavailableError(
            "deliveroo: no org_drn_id (set aggregator_account.extras.org_drn_id)"
        )

    async def selfserve_list_drafts(self, session: LoadedSession) -> list[dict]:
        """The org's self-serve menu drafts (one per non-Foodics menu). Each row:
        `{drn_id, name, branch_drn_ids, external_id, published_at, images}`."""
        body = await self.request_json(
            session,
            "GET",
            f"{_SELFSERVE}/drafts",
            params={"org_drn_id": self._org_drn(session)},
        )
        return body if isinstance(body, list) else (body or {}).get("drafts", [])

    async def selfserve_get_draft(self, session: LoadedSession, draft_id: str) -> dict:
        """One draft in full — `{drn_id, org_drn_id, name, menu:{items, categories,
        mealtimes, …}}`. The `menu` is what a PATCH replaces wholesale."""
        return await self.request_json(
            session, "GET", f"{_SELFSERVE}/drafts/{draft_id}"
        )

    async def selfserve_patch_draft(
        self, session: LoadedSession, draft_id: str, body: dict[str, Any]
    ) -> Any:
        """Replace a draft's menu — `{last_updated_at, name, menu:{…}}` (the shape
        the console PATCHes). Read-modify-write: never send a partial `menu`."""
        return await self.request_json(
            session, "PATCH", f"{_SELFSERVE}/drafts/{draft_id}", json_body=body
        )

    async def selfserve_publish_draft(
        self,
        session: LoadedSession,
        draft_id: str,
        *,
        branch_drn_ids: list[str] | None = None,
        last_updated_at: str | None = None,
    ) -> Any:
        """Publish a draft live — `POST /drafts/{id}/publish`.

        Body **must** carry `branch_drn_ids` (the outlets to publish to — an empty
        body → 400 "a menu should be published to at least one branch") and
        `last_updated_at` (the draft's current `updated_at`; without it → 400 "draft
        is out of date"). Verified live 2026-09-16 (200 → `{published_menu_drn_id,
        last_published_at}`). When either is omitted here it is read from the draft.
        The endpoint is rate-limited to 1 call / minute per draft (429 otherwise).
        """
        if branch_drn_ids is None or last_updated_at is None:
            draft = await self.selfserve_get_draft(session, draft_id)
            branch_drn_ids = branch_drn_ids or (draft.get("branch_drn_ids") or [])
            last_updated_at = last_updated_at or draft.get("updated_at")
        import json as _json

        return await self.request_raw(
            session,
            "POST",
            f"{_SELFSERVE}/drafts/{draft_id}/publish",
            headers={"Content-Type": "application/json"},
            data=_json.dumps(
                {"branch_drn_ids": branch_drn_ids, "last_updated_at": last_updated_at}
            ),
        )

    async def selfserve_enhance_image(
        self,
        session: LoadedSession,
        *,
        draft_id: str,
        image_s3_key: str,
        entry_point: str = "bulk_upload",
        platform: str = "desktop",
    ) -> dict[str, Any]:
        """Run Deliveroo's AI photo enhancement on an uploaded image and return the
        enhanced `{cdn_url, s3key, status}`.

        Deliveroo's upload QA rejects some genuinely good photos (e.g. a busy/︁non-white
        background → `reject_reasons: ["background"]`); the Menu Manager's "Enhance
        photo" fixes them. Captured live 2026-09-16: `POST /organizations/{org}/
        enhance_image` (JSON, header `featureFlag: true`) body
        `{image_s3_key, entry_point, platform, draft_drn_id}` → `{enhanced_image_url,
        image_s3_key, status}` (status "approved" on success). Pass the `image_s3_key`
        the upload returned (present even when the upload was rejected).
        """
        org = self._org_drn(session)
        import json as _json

        resp = await self.request_raw(
            session,
            "POST",
            f"{_SELFSERVE}/organizations/{org}/enhance_image",
            headers={
                "X-Hub-Api-Caller": "https://menus.deliveroo.com",
                "featureFlag": "true",
                "Content-Type": "application/json",
            },
            data=_json.dumps(
                {
                    "image_s3_key": image_s3_key,
                    "entry_point": entry_point,
                    "platform": platform,
                    "draft_drn_id": draft_id,
                }
            ),
        )
        status = getattr(resp, "status_code", 0)
        if status >= 400:
            raise AggregatorUnavailableError(
                f"deliveroo enhance_image failed {status}: "
                f"{getattr(resp, 'text', '')[:200]}"
            )
        body = resp.json()
        return {
            "cdn_url": body.get("enhanced_image_url"),
            "s3key": body.get("image_s3_key"),
            "status": body.get("status"),
        }

    async def selfserve_upload_image(
        self,
        session: LoadedSession,
        *,
        draft_id: str,
        image_bytes: bytes,
        filename: str,
        content_type: str = "image/jpeg",
    ) -> dict[str, Any]:
        """Upload one product photo to a self-serve draft; return `{cdn_url, s3key,
        status}`.

        Captured live 2026-09-15 from the Menu Manager bulk-photo Save:
        ``POST /organizations/{org_drn}/upload_image`` as **multipart/form-data** with
        fields ``file`` (the image), ``source="ai_media_moderation"``,
        ``entry_point="bulk_upload"``, ``platform="desktop"`` and ``draft_drn_id``.
        Returns ``{image_s3_key, cdn_url, status, reject_reasons?}``.

        **Deliveroo runs automated photo QA on upload** and returns a `status` of
        ``approved`` or ``rejected`` (with ``reject_reasons``) — but ALWAYS an
        ``image_s3_key`` and a preview ``cdn_url``, even for a reject. So the caller
        MUST check ``status``: a rejected image cannot be attached, but its
        ``s3key`` can be fed to `selfserve_enhance_image` to get an approved one.
        Only reached behind ``CATALOG_SYNC_ENABLED``.
        """
        org = self._org_drn(session)
        # curl_cffi (impersonation path) wants a CurlMime; httpx wants `files=`. The
        # base's request_raw already branches on the transport, so hand it `files=`
        # for httpx and let it translate. Deliveroo has no bot wall, so httpx is fine.
        files = {"file": (filename, image_bytes, content_type)}
        data = {
            "source": "ai_media_moderation",
            "entry_point": "bulk_upload",
            "platform": "desktop",
            "draft_drn_id": draft_id,
        }
        resp = await self.request_raw(
            session,
            "POST",
            f"{_SELFSERVE}/organizations/{org}/upload_image",
            headers={"X-Hub-Api-Caller": "https://menus.deliveroo.com"},
            data=data,
            files=files,
        )
        status_code = getattr(resp, "status_code", 0)
        if status_code >= 400:
            raise AggregatorUnavailableError(
                f"deliveroo upload_image failed {status_code}: "
                f"{getattr(resp, 'text', '')[:200]}"
            )
        try:
            body = resp.json()
        except Exception as exc:  # noqa: BLE001 — a non-JSON 200 is a provider fault
            raise AggregatorUnavailableError(
                "deliveroo upload_image returned non-JSON"
            ) from exc
        data_obj = body.get("data") if isinstance(body, dict) else None
        img = data_obj if isinstance(data_obj, dict) else (body or {})
        cdn = img.get("cdn_url") or img.get("cdnUrl")
        # The canonical field is `image_s3_key` (present on both approved and rejected
        # uploads); the others are defensive.
        s3key = (
            img.get("image_s3_key")
            or img.get("s3_key")
            or img.get("s3key")
            or img.get("key")
        )
        return {
            "cdn_url": cdn,
            "s3key": s3key,
            "status": img.get("status"),
            "reject_reasons": img.get("reject_reasons"),
        }

    async def selfserve_draft_for_branch(
        self, session: LoadedSession, branch_drn: str | None = None
    ) -> dict | None:
        """The draft serving `branch_drn` (or the only draft when the org has one).
        Returns the FULL draft (via `selfserve_get_draft`), or None."""
        drafts = await self.selfserve_list_drafts(session)
        if not drafts:
            return None
        chosen = None
        if branch_drn:
            chosen = next(
                (d for d in drafts if branch_drn in (d.get("branch_drn_ids") or [])),
                None,
            )
        chosen = chosen or (drafts[0] if len(drafts) == 1 else None)
        if chosen is None:
            return None
        return await self.selfserve_get_draft(session, chosen["drn_id"])

    @staticmethod
    def _norm_name(value: Any) -> str:
        """Lower/space-collapsed name for matching (handles a plain string or a
        `{en, ar}` localised dict)."""
        if isinstance(value, dict):
            value = value.get("en") or value.get("ar") or ""
        return " ".join(str(value or "").strip().lower().split())

    async def selfserve_upsert_item(
        self,
        session: LoadedSession,
        *,
        draft: dict[str, Any],
        name_en: str,
        name_ar: str | None = None,
        description_en: str | None = None,
        description_ar: str | None = None,
        price: Decimal | None = None,
        plu: str | None = None,
        image_cdn_url: str | None = None,
        image_s3key: str | None = None,
        category_name: str | None = None,
        category_name_ar: str | None = None,
        publish: bool = False,
        modifier_groups: list[dict[str, Any]] | None = None,
        new_item_price_minor: bool = False,
    ) -> dict[str, Any]:
        """Create-or-update ONE item in a self-serve draft, then PATCH the WHOLE draft
        back and (optionally) publish.

        Deliveroo's self-serve model replaces the entire menu on a PATCH, so this is
        a strict read-modify-write: it mutates only the one target item (and, for a
        new item, the one category link) inside the draft the caller already read,
        and sends the rest back untouched. It never publishes unless asked — the
        draft stays staged for review, the same hold every other channel uses.

        Item shape (captured live 2026-09-15):
        ``{id, name:{en,ar}, operational_name, description:{en,ar},
        price_info:{price,…}, plu, ian, barcodes, image:{cdn_url}}``. The match is by
        ``plu``==sku first, else by English name.

        **Price safety.** ``price_info.price`` is in the menu's minor units, and the
        scale is *inferred* from the matched item's existing value against the MM
        price (×100 vs ×1) rather than assumed — a wrong unit would turn 40.00 into
        0.40, a money bug. On a NEW item the scale is unknown, so price is left for
        the reviewer (an unset price is safe; a wrong one is not).

        **Create is best-effort / verify-live.** The draft's category-item link shape
        is read from the live draft (``item_ids`` vs ``items``) rather than hardcoded,
        and the new item id is a UUID; both are unverified against a live create
        (captured shape covers update). The update path — the ongoing "a product
        changed, flow it out" case — is fully known and safe.
        """
        menu = draft.get("menu") or {}
        items = menu.get("items")
        if not isinstance(items, list):
            raise AggregatorUnavailableError(
                "deliveroo draft has no menu.items list to upsert into"
            )
        target = None
        if plu:
            target = next(
                (it for it in items if str(it.get("plu") or "") == str(plu)), None
            )
        if target is None:
            target = next(
                (
                    it
                    for it in items
                    if self._norm_name(it.get("name")) == self._norm_name(name_en)
                ),
                None,
            )
        is_new = target is None
        if is_new:
            # Deliveroo mints short base36 item ids (e.g. "mks94r8szs"), never UUIDs;
            # a fresh 11-char base36 id matches that shape. The rest of the fields are
            # the item schema the draft PATCH round-trips (captured live 2026-09-15) —
            # omitting `type`/`product_type` makes the item render as an empty row.
            target = {
                "id": _new_b36_id(),
                "plu": str(plu or ""),
                "ian": "",
                "barcodes": [],
                "type": "ITEM",
                "product_type": "FRESH_FOOD",
                "tax_rate": "0",
                "price_info": {"price": 0, "overrides": [], "fees": []},
                "modifier_ids": [],
                "allergies": [],
                "diets": [],
                "classifications": [],
                "contains_alcohol": False,
                "availability": None,
                "nutritional_info": {},
            }
            items.append(target)

        # Names / descriptions are localised dicts; overlay only what was given.
        name = target.get("name") if isinstance(target.get("name"), dict) else {}
        name["en"] = name_en
        name["ar"] = name_ar or name.get("ar") or name_en
        target["name"] = name
        target.setdefault("operational_name", name_en)
        if description_en is not None or description_ar is not None:
            desc = (
                target.get("description")
                if isinstance(target.get("description"), dict)
                else {}
            )
            if description_en is not None:
                desc["en"] = description_en
            if description_ar is not None:
                desc["ar"] = description_ar
            target["description"] = desc
        if image_cdn_url:
            image = target.get("image") if isinstance(target.get("image"), dict) else {}
            image["cdn_url"] = image_cdn_url
            # The item image carries both the CDN url and its s3key; upload_image
            # returns both and the draft round-trips both.
            if image_s3key:
                image["s3key"] = image_s3key
            target["image"] = image

        # Price: infer the minor-unit scale from the item's current value; never
        # guess on a new item.
        price_status = "unchanged"
        if price is not None:
            existing = (target.get("price_info") or {}).get("price")
            mm = float(price)
            if isinstance(existing, (int, float)) and existing > 0:
                # minor units if the existing value tracks mm×100 more closely
                minor = abs(existing - mm * 100) <= abs(existing - mm)
                new_price = int(round(mm * 100)) if minor else mm
                pi = (
                    target.get("price_info")
                    if isinstance(target.get("price_info"), dict)
                    else {}
                )
                pi["price"] = new_price
                target["price_info"] = pi
                price_status = f"updated ({'minor' if minor else 'major'} units)"
            elif is_new and new_item_price_minor:
                # The caller vouches for the unit (AED menus are minor units,
                # verified live: 4000 = AED 40). A sized item is 0 here anyway —
                # its price lives on its sizes.
                pi = target.get("price_info") or {}
                pi["price"] = int(round(float(price) * 100))
                target["price_info"] = pi
                price_status = "set (minor units, new item)"
            else:
                price_status = "skipped (unit unknown on new/priceless item)"

        modifiers_status: dict[str, Any] = {}
        if modifier_groups:
            modifiers_status = _upsert_size_modifiers(menu, target, modifier_groups)

        # No sellable size → off the menu. The draft has no availability field we
        # can write, so a sold-out size is left off its group; when that empties a
        # required group the item would be left with no group at price 0 — AED 0
        # once published (FG0151 on the DSO draft, 2026-12-17). Such an item is
        # kept out of every category (deliveroo drops an item no category lists),
        # and a later sync with a size back in stock links it again below.
        # `modifier_groups is not None` = the caller described the item's groups,
        # so a 0 price with no size to pick is known to be wrong, not just unset.
        dropped = _drop_empty_required_groups(menu, target)
        unsellable = _unsellable_reason(
            menu, target, dropped=dropped, check_price=modifier_groups is not None
        )
        category_status = "n/a (existing item)"
        if unsellable:
            unlinked = _unlink_items(menu, {target["id"]})
            if is_new:
                # Never created: take back the item and the groups minted for it.
                for mid in list(target.get("modifier_ids") or []):
                    _detach_modifier(menu, target, mid)
                items.remove(target)
            category_status = (
                f"unlinked: {unsellable}" if unlinked else f"not linked: {unsellable}"
            )
            category_name = None  # nothing below may link it

        # Link the item into its category, adapting to the draft's own link shape.
        # A new item is linked; an existing item already in its category is left
        # alone; an existing item that sits only in OTHER categories has been moved
        # in MM (its integrator L1 group changed), so it is unlinked from those and
        # linked into the new one — the move a whole-draft PATCH carries.
        moving = False
        moved_from: list[str] = []

        def _holds(c: dict[str, Any]) -> bool:
            return target["id"] in (c.get("item_ids") or []) or target["id"] in [
                x.get("id") if isinstance(x, dict) else x for x in c.get("items") or []
            ]

        cats = menu.get("categories") or []
        cat = (
            next(
                (
                    c
                    for c in cats
                    if self._norm_name(c.get("name")) == self._norm_name(category_name)
                ),
                None,
            )
            if category_name
            else None
        )
        linked = any(_holds(c) for c in cats)
        if category_name and linked and cat is not None and _holds(cat):
            category_status = "already linked"
        elif category_name and linked:
            moved_from = [
                self._norm_name(c.get("name"))
                for c in cats
                if c is not cat and _holds(c)
            ]
            can_link = (
                cat is None and bool(cats) and isinstance(cats[0].get("item_ids"), list)
            ) or (
                cat is not None
                and (
                    isinstance(cat.get("item_ids"), list)
                    or isinstance(cat.get("items"), list)
                )
            )
            if not can_link:
                # Nowhere known to move it to: leave it where it is rather than
                # unlink it into no category (deliveroo drops an unlisted item).
                category_status = (
                    f"warning: not moved, no linkable category {category_name!r}"
                )
            else:
                _unlink_items(menu, {target["id"]})
                moving, linked = True, False
        if category_name and not linked:
            if cat is None and cats and isinstance(cats[0].get("item_ids"), list):
                # A new marketplace category (Christmas): add it to the draft in
                # the shape its categories already have, holding this item, the
                # way the console's "Add category" does. Staged like the item.
                cats.append(
                    {
                        "id": _new_b36_id(),
                        "name": {
                            "en": category_name,
                            "ar": category_name_ar or category_name,
                        },
                        "description": {"en": "", "ar": ""},
                        "item_ids": [target["id"]],
                    }
                )
                menu["categories"] = cats
                category_status = f"created category {category_name!r}"
            elif cat is None:
                category_status = f"warning: no category matching {category_name!r}"
            elif isinstance(cat.get("item_ids"), list):
                cat["item_ids"].append(target["id"])
                category_status = "linked (item_ids)"
            elif isinstance(cat.get("items"), list):
                # a list of id strings, or of {id} objects — match the existing shape
                sample = cat["items"][0] if cat["items"] else None
                cat["items"].append(
                    {"id": target["id"]} if isinstance(sample, dict) else target["id"]
                )
                category_status = "linked (items)"
            else:
                category_status = "warning: category has no known item-link field"
            if moving:
                category_status = f"moved from {moved_from}; {category_status}"

        # The PATCH's `last_updated_at` is the optimistic-concurrency token, and it is
        # the GET's `updated_at` (a nanosecond-string version) — NOT a field named
        # last_updated_at on the draft. Sending the wrong value → 400 conflict "draft
        # menu is out of date". Verified live 2026-09-15.
        body = {
            "last_updated_at": draft.get("updated_at") or draft.get("last_updated_at"),
            "name": draft.get("name"),
            "menu": menu,
        }
        draft_id = draft.get("drn_id") or draft.get("id")
        if not draft_id:
            raise AggregatorUnavailableError("deliveroo draft has no drn_id to PATCH")
        patched = await self.selfserve_patch_draft(session, str(draft_id), body)
        published = False
        if publish:
            await self.selfserve_publish_draft(session, str(draft_id))
            published = True
        return {
            "action": (
                "skipped (no sellable size)"
                if is_new and unsellable
                else "create"
                if is_new
                else "update"
            ),
            "item_id": target["id"],
            "price": price_status,
            "category": category_status,
            "category_moved": moving,
            "sellable": unsellable is None,
            "unsellable_reason": unsellable,
            "published": published,
            "patch_ok": bool(patched) or patched is None,
            "modifiers": modifiers_status,
        }

    async def selfserve_remove_items(
        self, session: LoadedSession, *, draft: dict[str, Any], item_ids: list[str]
    ) -> dict[str, Any]:
        """Take items off a self-serve draft menu (staged; publish separately).

        Unlinks them from every category; the draft then drops an item no category
        lists (observed live 2026-11-30), so this is how an item is retired from
        the DSO menu. Shared CHOICE items and other items are untouched."""
        menu = draft.get("menu") or {}
        removed = _unlink_items(menu, set(item_ids))
        body = {
            "last_updated_at": draft.get("updated_at") or draft.get("last_updated_at"),
            "name": draft.get("name"),
            "menu": menu,
        }
        await self.selfserve_patch_draft(session, str(draft.get("drn_id")), body)
        return {"unlinked": removed}

    # ── Live item availability (webrom) ──────────────────────────────────────

    async def webrom_logon(
        self, session: LoadedSession, outlet_id: str
    ) -> tuple[str, str, str]:
        """A webrom token for one outlet: `(numeric id, branch DRN, token)`.

        The pass is asked for by the outlet's branch DRN; the token comes back
        with the numeric id and DRN it is good for, which are checked against
        the outlet asked for so a token is never used on the wrong outlet."""
        drn = await self.restaurant_drn(session, outlet_id)
        minted = await self.request_json(
            session,
            "POST",
            f"{_HUB}/api-gw/webrom/logon-pass",
            json_body={"restaurant_id": drn},
        )
        one_time = (minted or {}).get("pass") if isinstance(minted, dict) else None
        if not one_time:
            raise AggregatorUnavailableError(
                "deliveroo: webrom logon-pass gave no pass"
            )
        body = await self._webrom_call(
            session,
            "POST",
            "/logon-with-pass",
            headers={"Content-Type": "application/json"},
            data=json.dumps({"pass": one_time}),
        )
        token = (body or {}).get("token") if isinstance(body, dict) else None
        rid = str((body or {}).get("restaurant_id") or "")
        if not token or rid != str(outlet_id):
            raise AggregatorUnavailableError(
                f"deliveroo: webrom logon for {outlet_id} came back for {rid or '?'}"
            )
        return rid, str(body.get("restaurant_drn_id") or drn), str(token)

    async def webrom_menu(
        self, session: LoadedSession, restaurant_id: str, token: str
    ) -> dict[str, Any]:
        """The live menu with each item's status — `{categories:[{id, name,
        top_level, items:[{id, drn_id, name, price, status}]}]}`. Sizes and
        other choices sit, flat, in the one category that is not `top_level`
        ("Modifiers"); which product offers which choice is not in it."""
        body = await self._webrom_call(
            session,
            "GET",
            f"/rom/{restaurant_id}/menu",
            headers={"x-session-auth": f"{restaurant_id}:{token}"},
        )
        if not isinstance(body, dict):
            raise AggregatorUnavailableError("deliveroo: webrom menu is not an object")
        return body

    async def webrom_set_unavailable(
        self,
        session: LoadedSession,
        restaurant_id: str,
        token: str,
        *,
        unavailable: list[str],
        not_offered: list[str],
    ) -> None:
        """Set the outlet's WHOLE unavailable list — `PUT /rom/{id}/unavailable_items
        {menu_items: [Sold out today ids], not_offered_items: [Off the menu ids]}`.

        It is a replacement, not a delta: the Hub's own "Menu items" tab sends
        every item currently in each state with one changed (read from its
        bundle, 2026-12-18), and every id left out is back in stock. So the
        caller passes the full sets, built on a fresh read."""
        await self._webrom_call(
            session,
            "PUT",
            f"/rom/{restaurant_id}/unavailable_items",
            headers={
                "x-session-auth": f"{restaurant_id}:{token}",
                "Content-Type": "application/json",
            },
            data=json.dumps(
                {"menu_items": unavailable, "not_offered_items": not_offered}
            ),
        )

    async def _webrom_call(
        self,
        session: LoadedSession,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        data: str | None = None,
    ) -> Any:
        """One webrom call. Deliberately the base transport, not this class's
        `request_raw`: a webrom 401 is about the webrom token, and the hub
        remint that wrapper fires on a 401 would log the whole account in
        again for nothing."""
        resp = await super().request_raw(
            session,
            method,
            f"{_WEBROM}{path}",
            headers={**_WEBROM_CLIENT, **headers},
            data=data,
        )
        status = int(getattr(resp, "status_code", 0) or 0)
        if status >= 400:
            text = str(getattr(resp, "text", "") or "")[:200]
            raise AggregatorUnavailableError(
                f"deliveroo webrom {method} {path.split('/')[-1]} → {status}: {text}"
            )
        if status == 204 or not getattr(resp, "content", b""):
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    async def request_raw(
        self,
        session: LoadedSession,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: Any | None = None,
        files: Any | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Replay a raw Deliveroo call and remint once if it is rejected.

        Hours writes return 204, so they deliberately bypass ``request_json``.
        Keeping the stale-token recovery only in the JSON helper left that write
        path as the one place a healthy browser bootstrap could not repair.
        """
        response = await super().request_raw(
            session,
            method,
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            data=data,
            files=files,
            timeout=timeout,
        )
        if not self._is_auth_failure(response):
            return response
        reminted = await self._remint_after_stale_token(session)
        if reminted is None:
            return response
        return await super().request_raw(
            reminted,
            method,
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            data=data,
            files=files,
            timeout=timeout,
        )

    async def request_json(
        self,
        session: LoadedSession,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: Any | None = None,
        timeout: float | None = None,
    ) -> Any:
        """One authenticated JSON call, reminting in-band on a stale-but-unexpired JWT.

        `_token_is_fresh` trusts the JWT `exp`. Marketplace-invalidated tokens
        still have a future exp, so the first data call 401s. On that
        `AggregatorAuthError`, mint via `_login` once (never `/api/session/refresh`,
        which persists a dead token) and retry the same request. A second 401
        propagates so ingest flips `needs_bootstrap`.
        """
        try:
            return await super().request_json(
                session,
                method,
                url,
                headers=headers,
                params=params,
                json_body=json_body,
                data=data,
                timeout=timeout,
            )
        except AggregatorAuthError:
            reminted = await self._remint_after_stale_token(session)
            if reminted is None:
                raise
            return await super().request_json(
                reminted,
                method,
                url,
                headers=headers,
                params=params,
                json_body=json_body,
                data=data,
                timeout=timeout,
            )

    async def _remint_after_stale_token(
        self, session: LoadedSession
    ) -> LoadedSession | None:
        """Full `_login` once after a 401 on a token `_token_is_fresh` still trusted.

        Overlays the minted cookies/tokens onto `session` so later calls in the
        same sweep (which hold the original object) send the new Bearer.

        Runs on its own session because there is no caller transaction to join —
        this fires deep inside an arbitrary request, and the handle it used to
        borrow was a stale one (see `__init__`). The minted token itself is durable
        regardless: `_login` persists it through `_persist_minted`, which owns its
        own committed session.
        """
        if _remint_attempted.get():
            return None
        _remint_attempted.set(True)
        logger.info(
            "deliveroo: 401 with a still-unexpired token; reminting via _login "
            "(not /api/session/refresh)"
        )
        async with AsyncSessionFactory() as db:
            fresh = await self._login(db, session)
            if fresh is not None:
                fresh = await self._augment_from_db(db, fresh)
            # Commit regardless of the augment's result: `_login` has already stored
            # the token durably, and anything the augment wrote belongs with it.
            await db.commit()
        if fresh is None:
            return None
        session.cookies = dict(fresh.cookies or {})
        session.tokens = dict(fresh.tokens or {})
        session.header_profile = dict(fresh.header_profile or {})
        session.token_expires_at = fresh.token_expires_at
        session.cookie_expires_at = fresh.cookie_expires_at
        session.status = fresh.status
        return session

    def _token_is_fresh(self, session: LoadedSession) -> bool:
        exp = session.token_expires_at
        if exp is None:
            return False
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return exp > utcnow() + _REFRESH_SKEW

    async def prepare_session(
        self, db: AsyncSession, session: LoadedSession | None
    ) -> LoadedSession | None:
        """Mint or refresh a Partner Hub JWT from `aggregator_account`.

        Called by ingest before a sweep so Deliveroo does not depend on a
        headed Chrome capture. Email/password only — no OTP on this channel.
        The prepared session is then augmented with the org and outlet ids from
        the DB (account `extras` + `aggregator_branch_map`) so the sweep never
        relies on the stale hard-coded fallbacks.
        """
        _remint_attempted.set(False)
        prepared = await self._resolve_session(db, session)
        return await self._augment_from_db(db, prepared)

    async def _resolve_session(
        self, db: AsyncSession, session: LoadedSession | None
    ) -> LoadedSession | None:
        if (
            session is not None
            and session.status == SESSION_LIVE
            and self._token_is_fresh(session)
        ):
            return session
        # A stale token: mint a fresh one with the stored email/password. We do NOT
        # use `/api/session/refresh` here: verified live 2026-09-02, it returns a token
        # with a fresh `exp` that the data endpoints still 401, and worse it persists
        # that dead token so the next load reads it as "fresh" and every call 401s.
        # A full `_login` is proven to authenticate (200 on the same request), there is
        # no OTP on this channel, and it runs at most once per ~hour token life, so it
        # is both cheaper in failures and simpler than validating a refresh result.
        return await self._login(db, session)

    async def _augment_from_db(
        self, db: AsyncSession, session: LoadedSession | None
    ) -> LoadedSession | None:
        """Fill the session's `org_id` / `restaurant_ids` from the DB when the
        session itself does not carry them — so a Chrome-captured session (which
        has neither) resolves outlets from `aggregator_branch_map` and the org
        from the account, not from the stale module constants."""
        if session is None:
            return None
        tokens = dict(session.tokens or {})
        if not _first(tokens, "org_id", "orgId", "organisation_id", "organization_id"):
            org = await self._org_from_account(db)
            if not org:
                raise AggregatorUnavailableError(
                    "deliveroo: no org_id in session or account extras "
                    "(set aggregator_account.extras.org_id)"
                )
            tokens["org_id"] = org
        # org_drn_id (self-serve Menu Manager scope) is not in the JWT and only some
        # accounts carry it; backfill from extras when present, never raise (finance
        # does not need it — only the catalog self-serve writer does).
        if not _first(tokens, "org_drn_id", "org_drn", "organisation_drn_id"):
            drn = await self._org_drn_from_account(db)
            if drn:
                tokens["org_drn_id"] = drn
        if not _outlet_ids_in(tokens):
            outlets = await _outlet_ids_from_map(db)
            if not outlets:
                raise AggregatorUnavailableError(
                    "deliveroo: no outlet ids in session or aggregator_branch_map "
                    "(seed the deliveroo branch map)"
                )
            tokens["restaurant_ids"] = outlets
        session.tokens = tokens
        return session

    async def _org_from_account(self, db: AsyncSession) -> str | None:
        from app.services.aggregators import account_store

        account = await account_store.load(db, self.channel)
        if account is not None and account.extras:
            value = _first(account.extras, "org_id", "orgId")
            if value:
                return str(value)
        return None

    async def _org_drn_from_account(self, db: AsyncSession) -> str | None:
        from app.services.aggregators import account_store

        account = await account_store.load(db, self.channel)
        if account is not None and account.extras:
            value = _first(
                account.extras, "org_drn_id", "org_drn", "organisation_drn_id"
            )
            if value:
                return str(value)
        return None

    async def _persist_minted(
        self,
        *,
        cookies: dict[str, str],
        tokens: dict,
        header_profile: dict[str, str],
        expires_at: datetime | None,
    ) -> LoadedSession | None:
        """Store a freshly minted token on its OWN session, committed here.

        Every Deliveroo login lands through this, and it deliberately does NOT use
        the caller's session. Deliveroo hands out a real token, and the moment it
        does, whatever we held before is dead — so this write has to survive the
        caller no matter what the caller decides to do (canon rule 2: a side-write
        that must outlive a rollback goes on a dedicated session, like
        `webhook_log_service.Recorder`).

        It did not, and that was the underlying Deliveroo failure. `_session_for`
        runs `prepare_session`, which for this channel performs a real login and
        wrote through the caller's session; every path that then declined to keep
        that session threw the token away:

        - `_sweep_channel` rolled back before the reauth wait, on the documented but
          (for this channel) false premise that "`_session_for` only read";
        - `_await_reauth`'s poll loop and the coverage backfill left their
          `async with AsyncSessionFactory()` block without committing;
        - the in-band re-mint wrote through a session whose scope had already exited.

        So Deliveroo authenticated over and over while the database kept the dead
        token, and every following call 401'd — five logins in one burst, then
        "session dead — deliveroo returned 401". Persisting here, once, fixes all of
        those call sites at the same time, because none of them can lose it any more.
        """
        from app.services.aggregators import session_store

        async with AsyncSessionFactory() as db:
            await session_store.upsert_bootstrap(
                db,
                channel=self.channel,
                cookies=cookies,
                tokens=tokens,
                header_profile=header_profile,
                token_expires_at=expires_at,
                cookie_expires_at=expires_at,
            )
            await db.commit()
            return await session_store.load(db, self.channel)

    async def _post_login(
        self, previous: LoadedSession | None, payload: dict[str, str]
    ) -> Any:
        """POST the credential mint through the SAME transport the rest of the
        provider uses, carrying the prior session's anti-bot cookies.

        Partner Hub is Cloudflare-fronted (`uses_tls_impersonation`); a plain
        `httpx` POST with no cookies reaches `/api/session` with a non-browser TLS
        fingerprint and no `cf_clearance`, which Cloudflare intermittently 403s. That
        left the server-side re-mint unable to self-heal a server-invalidated token,
        so the headed worker was the only recovery and every hours sweep that raced
        ahead of its heal recorded a "deliveroo returned 401" failure (~hourly). Mint
        over the impersonating transport with the carried cookies — the same way
        `_curl_request` replays every other call, and the way the browser logs in.
        """
        headers = {
            "User-Agent": _BROWSER_UA,
            "Accept": "application/json",
            "Accept-Language": "en-GB,en;q=0.9,ar;q=0.8",
            "Origin": _HUB,
            "Referer": f"{_HUB}/login",
            "Content-Type": "application/json",
        }
        cookies = dict((previous.cookies if previous else None) or {})
        if self.uses_tls_impersonation and _HAS_CURL_CFFI:
            cookie = self.cookie_header(cookies)
            if cookie:
                headers["Cookie"] = cookie
            return await self._curl_request(
                "POST", _LOGIN_URL, headers, None, payload, None, timeout=self._timeout
            )
        async with httpx.AsyncClient(timeout=self._timeout, http2=True) as client:
            return await client.post(
                _LOGIN_URL, headers=headers, json=payload, cookies=cookies or None
            )

    async def _login(
        self, db: AsyncSession, previous: LoadedSession | None
    ) -> LoadedSession | None:
        from app.services.aggregators import account_store

        account = await account_store.load(db, self.channel)
        if account is None or not account.email or not account.password:
            # No credentials to mint with — the httpx path can't help and neither
            # can the worker (same account). Return None so the sweep flags the
            # channel needs_bootstrap (visible) rather than proceeding on a stale
            # token that will 401 anyway.
            logger.warning("deliveroo: no stored email/password; cannot HTTP-login")
            return None
        response = await self._post_login(
            previous, {"email": account.email, "password": account.password}
        )
        if response.status_code >= 400:
            # A hard login failure is a dead credential, not a transient blip.
            # Returning the *previous* (stale) session here is exactly what made
            # the sweep 401 forever: it proceeded on an expired Bearer. Return None
            # so the reauth path takes over and the channel is flagged, visible.
            logger.warning("deliveroo login returned %s", response.status_code)
            return None
        body = response.json()
        token = body.get("access_token") or ""
        if not token:
            logger.warning("deliveroo login returned no access_token")
            return None
        # Org id: the ACCOUNT's org (extras.org_id) is authoritative, then the
        # login body. Do NOT overwrite it with restaurant_companies[0].id — that is
        # the restaurant *company* id, a different entity, and scoping every request
        # to it returned a 401 one second after a "successful" login (the autonomous
        # symptom). `_augment_from_db` backfills from the account if both are absent.
        org_id = str(
            (account.extras or {}).get("org_id")
            or _first(body, "org_id", "orgId")
            or ""
        )
        # Outlets from the login body, else the branch map. No hard-coded fallback —
        # `_augment_from_db` raises loudly if neither yields ids.
        restaurant_ids = _restaurant_ids_from_login(body) or await _outlet_ids_from_map(
            db
        )
        exp = _jwt_exp(token)
        header_profile = dict(previous.header_profile or {}) if previous else {}
        # Never carry a captured Bearer forward. It belongs to the token we are
        # replacing right now, so persisting it would shadow the fresh token in
        # `build_headers` on the next load (the 2026-09-20 stale-Bearer outage).
        for key in [k for k in header_profile if k.lower() == "authorization"]:
            del header_profile[key]
        header_profile.setdefault("user-agent", _BROWSER_UA)
        header_profile.setdefault("accept-language", "en-GB,en;q=0.9,ar;q=0.8")
        # Preserve the browser-captured anti-bot cookies (cf_clearance et al.) from
        # the prior session — the mint returns only the JWT, and dropping the rest
        # left the Cloudflare-fronted data endpoint without the cookie it needs, so
        # the minted Bearer 401'd. Carry them forward; overlay the fresh token.
        cookies = dict((previous.cookies if previous else None) or {})
        cookies["token"] = token
        tokens = {
            "access_token": token,
            "session_id": body.get("session_id"),
            "restaurant_ids": restaurant_ids,
        }
        restaurant_records = _restaurant_records_from_login(body)
        if restaurant_records:
            tokens["restaurant_records"] = restaurant_records
        if org_id:
            tokens["org_id"] = org_id
        stored = await self._persist_minted(
            cookies=cookies,
            tokens=tokens,
            header_profile=header_profile,
            expires_at=exp,
        )
        logger.info(
            "deliveroo HTTP login ok; org=%s, %s outlet(s), carried cookies=%s, "
            "token exp %s",
            org_id or "(from account)",
            len(restaurant_ids),
            sorted(cookies.keys()),
            exp.isoformat() if exp else "unknown",
        )
        return stored

    async def _refresh(
        self, db: AsyncSession, session: LoadedSession
    ) -> LoadedSession | None:

        try:
            data = await self.request_json(session, "POST", _REFRESH_URL, json_body={})
        except Exception:  # noqa: BLE001 — fall through to a full login
            logger.info("deliveroo token refresh failed; will re-login")
            return None
        token = ""
        if isinstance(data, dict):
            token = str(data.get("access_token") or data.get("accessToken") or "")
        if not token:
            return None
        exp = _jwt_exp(token)
        tokens = dict(session.tokens or {})
        tokens["access_token"] = token
        cookies = dict(session.cookies or {})
        cookies["token"] = token
        header_profile = dict(session.header_profile or {})
        # Drop any stale captured Bearer — the fresh token above is authoritative
        # (see build_headers / _login: the 2026-09-20 stale-Bearer outage).
        for key in [k for k in header_profile if k.lower() == "authorization"]:
            del header_profile[key]
        return await self._persist_minted(
            cookies=cookies,
            tokens=tokens,
            header_profile=header_profile,
            expires_at=exp,
        )

    # ── sales ────────────────────────────────────────────────────────────────
    async def fetch_sales(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> SalesResult:
        start = since.date().isoformat()
        # Deliveroo's `end_date` is EXCLUSIVE (an end of the 27th returns up to the
        # 26th), while `until` here is the LAST day to include — so advance it a day.
        # Without this a single-day "yesterday" window (start == until.date()) is an
        # empty range and the outlet returns no orders (verified: the 27th's order
        # was silently dropped until end_date became the 28th).
        end = (until.date() + timedelta(days=1)).isoformat()
        orders: list[StandardOrder] = []
        gaps: list[str] = []
        for restaurant_id in self._restaurant_ids(session):
            listing = await self.request_json(
                session,
                "GET",
                f"{_API}/restaurants/{restaurant_id}/orders",
                params={"start_date": start, "end_date": end},
            )
            rows = _as_list(listing, "orders", "data")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                order_id = str(row.get("order_id") or row.get("id") or "")
                parsed = self._parse_list_order(row, restaurant_id)
                if parsed is None:
                    continue
                if order_id:
                    try:
                        detail = await self.request_json(
                            session, "GET", f"{_API}/orders/{order_id}"
                        )
                    except AggregatorAuthError:
                        # A session that dies mid-detail is dead for the whole
                        # sweep — let it propagate so ingest flips the session to
                        # needs_bootstrap instead of silently dropping items and
                        # recording every remaining order as a per-order "gap".
                        raise
                    except AggregatorUnavailableError:  # keep the list row
                        detail = None
                        gaps.append(order_id)
                    if isinstance(detail, dict):
                        parsed = self._merge_order_detail(parsed, detail, restaurant_id)
                orders.append(parsed)
        return SalesResult(
            orders=orders,
            truncation_note=(
                "Deliveroo order detail missing for: " + ", ".join(gaps)
                if gaps
                else None
            ),
        )

    def _parse_list_order(
        self, row: dict[str, Any], restaurant_id: str
    ) -> StandardOrder | None:
        order_id = str(row.get("order_id") or row.get("id") or "").strip()
        order_number = str(row.get("order_number") or "").strip()
        external_id = order_id or order_number
        if not external_id:
            return None
        timeline = row.get("timeline") if isinstance(row.get("timeline"), dict) else {}
        placed_at = _parse_dt(
            timeline.get("placed_at") if timeline else None
        ) or _parse_dt(row.get("placed_at"))
        business_date = None
        if placed_at is not None:
            local = (
                placed_at.astimezone(_BUSINESS_TZ) if placed_at.tzinfo else placed_at
            )
            business_date = local.date().isoformat()
        gross = _fils(row.get("amount"))
        status = (row.get("status") or "").strip() or None
        return StandardOrder(
            external_order_id=external_id,
            # The short human order number (`5254`) is the shared key with the
            # GrubOps/Foodics order on a GrubOps branch — Foodics stores it as the
            # order's `external_id`. Our own `external_order_id` is Deliveroo's
            # UUID, which Foodics never sees, so WITHOUT this the promotion could
            # not converge onto the GrubOps order and filed a standalone duplicate
            # on Barsha/Sharjah (Deliveroo's `display_ref` was NULL). Setting it
            # lets `_find_mm_order` match `display_ref` → `grubops_order_map.external_id`.
            display_ref=order_number or None,
            external_outlet_id=restaurant_id,
            business_date=business_date,
            placed_at=placed_at,
            status=status,
            currency="AED",
            gross_sales=gross,
            net_sales=gross,
            raw=dict(row),
        )

    def _merge_order_detail(
        self, order: StandardOrder, detail: dict[str, Any], restaurant_id: str
    ) -> StandardOrder:
        # Lines come from the per-order detail (`GET /api/orders/{order_id}`):
        # `detail.items = [{name, quantity, modifiers, unit_price:{fractional},
        # total_price:{fractional}, category_name}]`. A cancelled order still
        # lists its items here, so every order with a detail keeps its lines;
        # only an order whose detail lookup was gated (detail is None) has none.
        items: list[StandardOrderItem] = []
        for index, item in enumerate(_as_list(detail, "items", "order_items"), start=1):
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or item.get("item_name") or "").strip()
            category = (item.get("category_name") or item.get("category") or "").strip()
            qty = item.get("quantity")
            unit = _fils(item.get("unit_price") or item.get("price"))
            total = _fils(
                item.get("total_price") or item.get("total") or item.get("amount")
            )
            raw_mods = _raw_modifiers(item)
            parsed_mods = expand_modifiers(raw_mods) if raw_mods else []
            mods_text: str | None = None
            if raw_mods:
                try:
                    mods_text = json.dumps(raw_mods)
                except (TypeError, ValueError):
                    mods_text = str(raw_mods)
            items.append(
                StandardOrderItem(
                    source_key=f"{order.external_order_id}:{index}",
                    grain=GRAIN_LINE,
                    item_name=name or None,
                    category_name=category or None,
                    quantity=Decimal(str(qty)) if qty is not None else None,
                    unit_price=unit,
                    gross_sales=total,
                    net_sales=total,
                    amount_is_known=total is not None,
                    modifiers=parsed_mods,
                    modifiers_text=mods_text,
                    business_date=order.business_date,
                )
            )

        # Timeline — accepted / delivered / cancelled timestamps.
        detail_timeline = detail.get("timeline")
        if not isinstance(detail_timeline, dict):
            detail_timeline = {}
        accepted_at = _parse_dt(
            _first(
                detail_timeline,
                "accepted_at",
                "acceptedAt",
                "confirmed_at",
                "confirmedAt",
            )
        )
        delivered_at = _parse_dt(
            _first(
                detail_timeline,
                "delivered_at",
                "deliveredAt",
                "completed_at",
                "completedAt",
            )
        )
        cancelled_at = _parse_dt(
            _first(
                detail_timeline,
                "cancelled_at",
                "cancelledAt",
                "cancellation_at",
                "cancellationAt",
            )
        )

        # Status history — the full lifecycle from `detail.timeline`, one tz-aware
        # event per step whose timestamp is present (see `_TIMELINE_STEPS`), plus
        # the terminal delivered/cancelled step timed by its own timestamp. ISO
        # values here are tz-aware (+04:00); `_parse_dt` keeps them aware.
        status_events: list[StandardStatusEvent] = []
        for sequence, (key, word) in enumerate(_TIMELINE_STEPS):
            at = _parse_dt(detail_timeline.get(key))
            if at is None:
                continue
            status_events.append(
                StandardStatusEvent(status=word, at=at, sequence=sequence)
            )
        terminal_word = str(detail.get("status") or order.status or "").strip().lower()
        terminal_at = delivered_at or cancelled_at
        if terminal_word in _TERMINAL_STATUSES and terminal_at is not None:
            status_events.append(
                StandardStatusEvent(
                    status=terminal_word,
                    at=terminal_at,
                    sequence=len(_TIMELINE_STEPS),
                )
            )

        # Customer — name and phone when the detail exposes them.
        customer = detail.get("customer")
        if not isinstance(customer, dict):
            customer = {}
        customer_name = (
            str(
                _first(customer, "name", "full_name", "fullName")
                or _first(detail, "customer_name", "customerName")
                or ""
            ).strip()
            or None
        )
        # Deliveroo withholds customer name/phone from the Partner Hub — the order
        # detail exposes only a stable numeric consumer id ({"customer": {"id": N}}).
        # That id is not PII, but it IS consistent across a consumer's orders, so
        # storing it as a pseudonymous name lets the shop see repeat customers even
        # though it can never see who they are. A real name (should Deliveroo ever
        # start returning one) always wins over the id.
        if customer_name is None:
            customer_id = _first(
                customer, "id", "customer_id", "customerId", "consumer_id", "consumerId"
            ) or _first(
                detail, "customer_id", "customerId", "consumer_id", "consumerId"
            )
            if customer_id is not None:
                customer_name = f"Deliveroo customer {customer_id}"
        customer_phone = (
            str(
                _first(customer, "phone", "phone_number", "phoneNumber", "mobile")
                or _first(detail, "customer_phone", "customerPhone", "customer_mobile")
                or ""
            ).strip()
            or None
        )

        raw = dict(order.raw or {})
        raw["detail"] = detail
        return StandardOrder(
            external_order_id=order.external_order_id,
            display_ref=order.display_ref,  # carry the short order number (GrubOps convergence key)
            external_outlet_id=order.external_outlet_id or restaurant_id,
            business_date=order.business_date,
            placed_at=order.placed_at,
            accepted_at=accepted_at or order.accepted_at,
            delivered_at=delivered_at or order.delivered_at,
            cancelled_at=cancelled_at or order.cancelled_at,
            status=order.status or (detail.get("status") or None),
            currency=order.currency,
            customer_name=customer_name or order.customer_name,
            customer_phone=customer_phone or order.customer_phone,
            status_events=status_events or order.status_events,
            gross_sales=order.gross_sales
            or _fils(detail.get("amount") or detail.get("total")),
            net_sales=order.net_sales
            or _fils(detail.get("amount") or detail.get("total")),
            commission_amount=order.commission_amount,
            vat_amount=order.vat_amount,
            net_payable=order.net_payable,
            items=items or order.items,
            raw=raw,
        )

    # ── finance (statements from invoices; payouts only when distinct) ───────
    async def fetch_statements(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> StatementsResult:
        org_id = self._org_id(session)
        from_date, to_date = since.date(), until.date()
        statements: list[StandardStatement] = []
        gaps: list[str] = []
        for invoice in await self._list_invoices(session, org_id):
            period_start = _parse_date(
                _first(invoice, "period_start", "start_date", "from", "billing_start")
            )
            period_end = _parse_date(
                _first(invoice, "period_end", "end_date", "to", "billing_end")
            )
            if period_end and period_end < from_date:
                continue
            if period_start and period_start > to_date:
                continue
            invoice_id = _first(invoice, "id", "invoice_id", "reference", "number")
            if invoice_id is None:
                continue
            statement_id = str(invoice_id)
            due_date = _parse_date(
                _first(
                    invoice,
                    "payment_due_date",
                    "due_date",
                    "due_at",
                    "paid_at",
                    "pay_date",
                )
            )
            net_payable = _fils(invoice.get("total")) or _num(
                _first(invoice, "net_payable", "amount", "amount_due")
            )
            currency = _first(invoice, "currency", "currency_code") or "AED"

            lines: list[StandardStatementLine] = []
            csv_text, csv_bytes = await self._invoice_csv(session, org_id, statement_id)
            if csv_text is None:
                gaps.append(statement_id)
            else:
                lines = self._statement_lines(statement_id, csv_text)

            invoice_archive = await self._archive_invoice(
                session, org_id, statement_id, csv_bytes
            )

            statements.append(
                StandardStatement(
                    statement_id=statement_id,
                    period_start=_iso(period_start),
                    period_end=_iso(period_end),
                    payment_due_date=_iso(due_date),
                    net_payable=net_payable,
                    currency=currency,
                    lines=lines,
                    invoice_object_key=(
                        invoice_archive.object_key if invoice_archive else None
                    ),
                    invoice_content_type=(
                        invoice_archive.content_type if invoice_archive else None
                    ),
                    invoice_original_filename=(
                        invoice_archive.original_filename if invoice_archive else None
                    ),
                    invoice_fetched_at=(
                        invoice_archive.fetched_at if invoice_archive else None
                    ),
                    invoice_attachments=(
                        invoice_archive.attachments if invoice_archive else None
                    ),
                    raw=invoice if isinstance(invoice, dict) else None,
                )
            )
        return StatementsResult(
            statements=statements,
            truncation_note=(
                "Deliveroo statement/invoice downloads blocked (Cloudflare "
                "challenge or IP-bound cf_clearance) for invoices: "
                + ", ".join(gaps)
                + " — per-order lines and VAT PDFs need an in-page/clearance "
                "capture path, not httpx from the ingest host."
                if gaps
                else None
            ),
        )

    async def _archive_invoice(
        self,
        session: LoadedSession,
        org_id: str,
        statement_id: str,
        csv_bytes: bytes | None,
    ) -> StoredStatementInvoice | None:
        """Persist the settlement VAT document to private R2, best-effort.

        Prefers the statement PDF (the document finance claims VAT from); falls
        back to the statement CSV bytes we already fetched. Returns None when
        every download is gated (Cloudflare) or R2 is unconfigured — the finance
        sweep still records the statement summary. Never raises: an archive
        failure must not fail the sweep.
        """
        # `pdf` / `invoice_pdf` are the real file_types (the invoice's own
        # download_links use them); `statement_pdf` 500s "failed to get download url".
        pdf_bytes = await self._invoice_file(session, statement_id, "pdf")
        if pdf_bytes is None:
            pdf_bytes = await self._invoice_file(session, statement_id, "invoice_pdf")
        try:
            # Blocking GCS upload — off the event loop.
            if pdf_bytes:
                return await asyncio.to_thread(
                    store_statement_invoice,
                    channel=self.channel,
                    statement_id=statement_id,
                    filename=f"{statement_id}.pdf",
                    body=pdf_bytes,
                    content_type="application/pdf",
                    extra_files=(
                        [(f"{statement_id}.csv", csv_bytes, "text/csv")]
                        if csv_bytes
                        else None
                    ),
                )
            if csv_bytes:
                return await asyncio.to_thread(
                    store_statement_invoice,
                    channel=self.channel,
                    statement_id=statement_id,
                    filename=f"{statement_id}.csv",
                    body=csv_bytes,
                    content_type="text/csv",
                )
        except Exception:  # noqa: BLE001 — archival is best-effort
            logger.exception("deliveroo invoice archive failed for %s", statement_id)
        return None

    async def _invoice_file(
        self, session: LoadedSession, invoice_id: str, file_type: str
    ) -> bytes | None:
        """Raw bytes of one invoice file_type, or None on a gate/HTML/non-200."""
        try:
            response = await self.request_raw(
                session,
                "GET",
                f"{_API}/invoices/{invoice_id}/download",
                params={
                    "file_type": file_type,
                    "invoice_origin": "restaurant-payments",
                },
            )
        except AggregatorUnavailableError:
            return None
        status = getattr(response, "status_code", 0)
        ctype = ""
        resp_headers = getattr(response, "headers", None)
        if resp_headers is not None:
            ctype = str(resp_headers.get("content-type") or "")
        raw_content = getattr(response, "content", None)
        if (
            status != 200
            or "text/html" in ctype
            or not isinstance(raw_content, (bytes, bytearray))
        ):
            return None
        body = bytes(raw_content)
        # A Cloudflare interstitial can come back 200 with an HTML body.
        if body[:15].lstrip().startswith(b"<!"):
            return None
        return body

    async def fetch_payouts(
        self, session: LoadedSession, *, since: datetime, until: datetime
    ) -> PayoutsResult:
        """One derived payout per invoice — Deliveroo settles each 1:1.

        Partner Hub exposes settlement as invoices, not a separate bank-transfer
        feed: each invoice IS the payment (its `total` is transferred on its
        `due_at`). So a payout is derived per invoice, keyed on the same id as the
        statement (`transfer_id = statement_id`) and marked `transfer_status
        = "derived"` so it is never mistaken for a bank-feed row — this is what
        lets the statement↔payout back-link (`link_statements_to_payouts`) close
        the payments leg for Deliveroo like the other channels, and it is honest
        because for Deliveroo the invoice and the transfer are the same event.
        """
        org_id = self._org_id(session)
        from_date, to_date = since.date(), until.date()
        payouts: list[StandardPayout] = []
        for invoice in await self._list_invoices(session, org_id):
            period_start = _parse_date(
                _first(invoice, "period_start", "start_date", "from", "billing_start")
            )
            period_end = _parse_date(
                _first(invoice, "period_end", "end_date", "to", "billing_end")
            )
            if period_end and period_end < from_date:
                continue
            if period_start and period_start > to_date:
                continue
            invoice_id = _first(invoice, "id", "invoice_id", "reference", "number")
            if invoice_id is None:
                continue
            statement_id = str(invoice_id)
            due_date = _parse_date(
                _first(invoice, "payment_due_date", "due_date", "due_at", "paid_at")
            )
            payouts.append(
                StandardPayout(
                    transfer_id=statement_id,
                    statement_id=statement_id,
                    transfer_date=_iso(due_date),
                    payment_due_date=_iso(due_date),
                    transfer_amount=_fils(invoice.get("total"))
                    or _num(_first(invoice, "net_payable", "amount", "amount_due")),
                    transfer_status="derived",
                    payment_reference=str(
                        _first(invoice, "reference", "number") or statement_id
                    ),
                    currency=_first(invoice, "currency", "currency_code") or "AED",
                )
            )
        return PayoutsResult(payouts=payouts)

    async def _list_invoices(
        self, session: LoadedSession, org_id: str
    ) -> list[dict[str, Any]]:
        listing = await self.request_json(
            session, "GET", f"{_API}/invoices", params={"org_id": org_id}
        )
        return [
            row
            for row in _as_list(listing, "invoices", "data")
            if isinstance(row, dict)
        ]

    async def _invoice_csv(
        self, session: LoadedSession, org_id: str, invoice_id: str
    ) -> tuple[str | None, bytes | None]:
        """Download a statement CSV, returning `(text, raw_bytes)`.

        Returns `(None, None)` on a 403 / HTML gate-page — callers treat that as
        a missing statement rather than a hard error. `raw_bytes` is the verbatim
        response body used for archival; the text is the decoded CSV for parsing.
        """
        response = await self.request_raw(
            session,
            "GET",
            f"{_API}/invoices/{invoice_id}/download",
            params={
                # `csv`, not `statement_csv` — the real file_type the invoice's own
                # download_links use ("failed to get download url" otherwise).
                "file_type": "csv",
                "invoice_origin": "restaurant-payments",
            },
        )
        status = getattr(response, "status_code", 0)
        ctype = ""
        resp_headers = getattr(response, "headers", None)
        if resp_headers is not None:
            ctype = str(resp_headers.get("content-type") or "")
        raw_content = getattr(response, "content", None)
        if isinstance(raw_content, (bytes, bytearray)):
            raw_bytes: bytes | None = bytes(raw_content)
            text = raw_bytes.decode("utf-8-sig", errors="replace")
        else:
            raw_bytes = None
            text = getattr(response, "text", None) or ""
        if status != 200 or "text/html" in ctype or text.lstrip().startswith("<!"):
            return None, None
        return text, (raw_bytes if raw_bytes else text.encode())

    def _statement_lines(
        self, statement_id: str, text: str
    ) -> list[StandardStatementLine]:
        """The per-order settlement lines behind one invoice.

        Ported from `normalize_deliveroo_statement_lines`: the CSV has a preamble,
        so the header row is found by its `Restaurant Name` / `Order ID` shape,
        and each data row emits up to five non-zero lines (order value, an
        activity adjustment, commission, its VAT, and the net payable).

        One order can have several rows — a cancelled order Deliveroo still pays
        for is a "Cancelled order value" row (+40.00, payable +40.00) and a
        "Deliveroo commission on cancelled order" row (−12.40, VAT −0.62,
        payable −13.02). Lines are keyed per order and category, so the rows'
        amounts are SUMMED into one line per category. Keying them per row and
        letting the last one win kept only −13.02 for 7ebbf9a3 on 16 Sep, and
        the P&L booked a 13.02 charge on an order that netted +26.98.

        Live Partner Hub CSVs carry both `Order Number` (a long numeric, e.g.
        ``51135384652``) and `Order ID` (a v4 UUID). `Order ID` is the sales
        detail `drn_id` — not list `order_id` (a different v3 UUID) and not the
        short `order_number` / `display_ref` (e.g. ``9170``). Line
        `external_order_id` is therefore the CSV `Order ID`.
        """
        reader = csv.reader(io.StringIO(text))
        headers: list[str] | None = None
        lines: dict[str, StandardStatementLine] = {}
        row_number = 0
        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            if len(row) == 1:
                continue
            if row[0].strip() == "Restaurant Name" and "Order ID" in row:
                headers = [cell.strip() for cell in row]
                continue
            if not headers:
                continue
            row_number += 1
            data = dict(zip(headers, row, strict=False))
            external_order_id = (data.get("Order ID") or "").strip() or None
            activity = (data.get("Activity") or "").strip()
            note = (data.get("Note") or "").strip() or None
            line_date = _iso(
                dt.date()
                if (dt := _utc_to_business(data.get("Delivery Date & Time (UTC)")))
                else None
            )
            base_key = external_order_id or f"{statement_id}:{row_number}"
            values = (
                ("gross_sales", "gross_sales", _num(data.get("Order Value (د.إ)"))),
                (
                    "adjustment",
                    activity.lower().replace(" ", "_") or "adjustment",
                    _num(data.get("Adjustment Net (د.إ)")),
                ),
                ("fee", "commission", _num(data.get("Deliveroo Commission (د.إ)"))),
                (
                    "vat",
                    "commission_vat",
                    _num(data.get("Commission / Adjustment VAT (د.إ)")),
                ),
                ("net_payable", "net_payable", _num(data.get("Total Payable"))),
            )
            for line_type, fee_category, amount in values:
                if amount is None or amount == 0:
                    continue
                source_key = f"{statement_id}:{base_key}:{fee_category}"
                existing = lines.get(source_key)
                if existing is not None:
                    lines[source_key] = replace(
                        existing, amount=(existing.amount or 0) + amount
                    )
                    continue
                lines[source_key] = StandardStatementLine(
                    source_key=source_key,
                    statement_id=statement_id,
                    external_order_id=external_order_id,
                    line_date=line_date,
                    line_type=line_type,
                    fee_category=fee_category,
                    description=note or activity or fee_category,
                    amount=amount,
                    currency="AED",
                )
        return list(lines.values())

    # ── in-page push path (invoice downloads fetched by the bootstrap worker) ──
    def parse_pushed_finance(self, payload: dict[str, Any]) -> StandardStatement | None:
        """Turn one in-page-fetched invoice payload into a StandardStatement.

        The invoice DOWNLOAD endpoint 403s over httpx behind Cloudflare, so the
        bootstrap worker fetches the statement CSV and PDF *in-page* (carrying
        the browser's `cf_clearance`) and pushes
        `{"invoice": <raw dict>, "statement_csv": <text|None>,
        "statement_pdf_b64": <b64|None>}`. This reconstructs the same
        `StandardStatement` `fetch_statements` builds — the invoice summary from
        the raw dict, per-order lines from the CSV via the shared
        `_statement_lines`, and the archived VAT PDF (with the CSV alongside) —
        so ingest stays thin. Returns None when the payload carries no keyable
        invoice.
        """
        invoice = payload.get("invoice")
        if not isinstance(invoice, dict):
            return None
        invoice_id = _first(invoice, "id", "invoice_id", "reference", "number")
        if invoice_id is None:
            return None
        statement_id = str(invoice_id)

        period_start = _parse_date(
            _first(invoice, "period_start", "start_date", "from", "billing_start")
        )
        period_end = _parse_date(
            _first(invoice, "period_end", "end_date", "to", "billing_end")
        )
        due_date = _parse_date(
            _first(
                invoice,
                "payment_due_date",
                "due_date",
                "due_at",
                "paid_at",
                "pay_date",
            )
        )
        net_payable = _fils(invoice.get("total")) or _num(
            _first(invoice, "net_payable", "amount", "amount_due")
        )
        currency = _first(invoice, "currency", "currency_code") or "AED"

        csv_text = payload.get("statement_csv")
        lines = (
            self._statement_lines(statement_id, csv_text)
            if isinstance(csv_text, str) and csv_text
            else []
        )
        csv_bytes = (
            csv_text.encode("utf-8") if isinstance(csv_text, str) and csv_text else None
        )

        pdf_bytes: bytes | None = None
        pdf_b64 = payload.get("statement_pdf_b64")
        if pdf_b64:
            try:
                pdf_bytes = base64.b64decode(pdf_b64)
            except Exception:  # noqa: BLE001 — a bad blob is "no PDF", not a crash
                logger.warning(
                    "deliveroo: invalid statement_pdf_b64 for %s", statement_id
                )

        invoice_archive = self._archive_pushed_invoice(
            statement_id, pdf_bytes, csv_bytes
        )

        return StandardStatement(
            statement_id=statement_id,
            period_start=_iso(period_start),
            period_end=_iso(period_end),
            payment_due_date=_iso(due_date),
            net_payable=net_payable,
            currency=currency,
            lines=lines,
            invoice_object_key=(
                invoice_archive.object_key if invoice_archive else None
            ),
            invoice_content_type=(
                invoice_archive.content_type if invoice_archive else None
            ),
            invoice_original_filename=(
                invoice_archive.original_filename if invoice_archive else None
            ),
            invoice_fetched_at=(
                invoice_archive.fetched_at if invoice_archive else None
            ),
            invoice_attachments=(
                invoice_archive.attachments if invoice_archive else None
            ),
            raw=invoice,
        )

    def _archive_pushed_invoice(
        self,
        statement_id: str,
        pdf_bytes: bytes | None,
        csv_bytes: bytes | None,
    ) -> StoredStatementInvoice | None:
        """Persist worker-fetched invoice bytes to private GCS, best-effort.

        Prefers the statement PDF (the VAT document) with the CSV alongside;
        falls back to the CSV alone. Never raises — an archive failure must not
        fail the ingest.
        """
        try:
            if pdf_bytes:
                return store_statement_invoice(
                    channel=self.channel,
                    statement_id=statement_id,
                    filename=f"{statement_id}.pdf",
                    body=pdf_bytes,
                    content_type="application/pdf",
                    extra_files=(
                        [(f"{statement_id}.csv", csv_bytes, "text/csv")]
                        if csv_bytes
                        else None
                    ),
                )
            if csv_bytes:
                return store_statement_invoice(
                    channel=self.channel,
                    statement_id=statement_id,
                    filename=f"{statement_id}.csv",
                    body=csv_bytes,
                    content_type="text/csv",
                )
        except Exception:  # noqa: BLE001 — archival is best-effort
            logger.exception(
                "deliveroo pushed invoice archive failed for %s", statement_id
            )
        return None


#: The module-level singleton, matching the careem/grubops/foodics providers —
#: stateless (the session is passed per call), so sharing it is free.
provider = DeliverooClient()


def _new_b36_id(length: int = 11) -> str:
    """A fresh Deliveroo-shaped id: short lowercase base36, like `mks94r8szs`."""
    n = uuid.uuid4().int
    out = ""
    while n and len(out) < length:
        n, r = divmod(n, 36)
        out = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + out
    return out or "0"


def _loc_en(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("en") or ""
    return " ".join(str(value or "").strip().lower().split())


def _upsert_size_modifiers(
    menu: dict[str, Any], item: dict[str, Any], groups: list[dict[str, Any]]
) -> dict[str, Any]:
    """Attach MM's modifier groups to one draft item, in place. Pure (no I/O).

    Deliveroo's self-serve model (read live from the DSO draft 2026-11-30):
    a group is a `menu.modifiers[]` row `{id, name:{en,ar}, description,
    min_selection, max_selection, repeatable, item_ids, type}` — a priced
    single-choice group is `type: "size-modification"` — and each option is a
    `type: "CHOICE"` row in `menu.items`, SHARED across groups, whose price per
    group is an override `{type:"MODIFIER", id:<modifier id>, price:<minor>,
    plu:"", context_id:""}` in its `price_info.overrides` (its own price stays 0).
    The item lists its groups in `modifier_ids`.

    Idempotent: a group already on the item under the same English name is
    updated (its options' overrides re-priced, missing options added), never
    duplicated; a CHOICE item of the same English name is reused (that is how
    the existing "3 Pieces" choices are shared across the brownie groups).

    `groups` = `[{name, name_ar, min, max, options:[{name, name_ar, price,
    sold_out}]}]` (`portal_options.groups_to_json`). A sold-out option is left
    OFF the group (and taken off a group an earlier sync listed it on): the
    self-serve draft has no per-choice availability field we have seen written
    (`availability` is null on every item), so listing it would make it
    orderable. A required group this leaves with no option is the caller's to
    handle — `selfserve_upsert_item` drops it and keeps the item off the menu.
    """
    items: list[dict[str, Any]] = menu.setdefault("items", [])
    mods: list[dict[str, Any]] = menu.setdefault("modifiers", [])
    by_id = {m.get("id"): m for m in mods}
    choice_template = next((i for i in items if i.get("type") == "CHOICE"), None)
    report: dict[str, Any] = {}
    item.setdefault("modifier_ids", [])
    for g in groups:
        attached = [by_id.get(mid) for mid in item["modifier_ids"]]
        mod = next(
            (m for m in attached if m and _loc_en(m.get("name")) == _loc_en(g["name"])),
            None,
        )
        created = mod is None
        if created:
            # Deliveroo's draft knows two group types (read live from the DSO
            # draft 2026-12-15): "size-modification", a required pick-one size,
            # and "product-variation", everything else — the mix-box flavour
            # groups the console built are product-variation. "add-on" is not a
            # type: a draft carrying one is refused whole ("invalid modifier
            # type"), which is how the Christmas sleeve first failed. An optional
            # pick-one group is not a size, so it is a product-variation.
            single = int(g.get("max") or 1) == 1 and int(g.get("min") or 0) >= 1
            mod = {
                "id": _new_b36_id(),
                "name": {"en": g["name"], "ar": g.get("name_ar") or g["name"]},
                "description": None,
                "min_selection": int(g.get("min") or 0),
                "max_selection": int(g.get("max") or 1),
                "repeatable": False,
                "item_ids": [],
                "type": "size-modification" if single else "product-variation",
            }
            mods.append(mod)
            by_id[mod["id"]] = mod
            item["modifier_ids"].append(mod["id"])
        listed, omitted = [], []
        for o in g.get("options") or []:
            if o.get("sold_out"):
                omitted.append(o["name"])
                # A size listed by an earlier sync that has since gone out comes
                # off the group too — "left off" must hold on update, not only on
                # create. Its price override stays for when it is back.
                out_ids = {
                    i.get("id")
                    for i in items
                    if i.get("type") == "CHOICE"
                    and _loc_en(i.get("name")) == _loc_en(o["name"])
                }
                mod["item_ids"] = [x for x in mod["item_ids"] if x not in out_ids]
                continue
            choice = next(
                (
                    i
                    for i in items
                    if i.get("type") == "CHOICE"
                    and _loc_en(i.get("name")) == _loc_en(o["name"])
                ),
                None,
            )
            if choice is None:
                choice = {
                    k: v
                    for k, v in (choice_template or {}).items()
                    if k not in ("id", "name", "operational_name", "price_info")
                }
                choice.update(
                    {
                        "id": _new_b36_id(),
                        "name": {"en": o["name"], "ar": o.get("name_ar") or o["name"]},
                        "operational_name": o["name"],
                        "price_info": {"price": 0, "overrides": []},
                        "type": "CHOICE",
                        "plu": "",
                        "modifier_ids": [],
                    }
                )
                choice.setdefault("image", {"is_ai_enhanced": False})
                items.append(choice)
            pi = choice.setdefault("price_info", {"price": 0, "overrides": []})
            overrides = pi.setdefault("overrides", [])
            minor = int(round(float(o["price"]) * 100))
            ov = next(
                (
                    x
                    for x in overrides
                    if x.get("type") == "MODIFIER" and x.get("id") == mod["id"]
                ),
                None,
            )
            if ov is None:
                overrides.append(
                    {
                        "type": "MODIFIER",
                        "id": mod["id"],
                        "price": minor,
                        "plu": "",
                        "context_id": "",
                    }
                )
            else:
                ov["price"] = minor
            if choice["id"] not in mod["item_ids"]:
                mod["item_ids"].append(choice["id"])
            listed.append(f"{o['name']}={minor}")
        report[g["name"]] = {
            "modifier_id": mod["id"],
            "created": created,
            "listed": listed,
            "omitted_sold_out": omitted,
        }
    return report


def _is_required(mod: dict[str, Any]) -> bool:
    return int(mod.get("min_selection") or 0) >= 1


def _detach_modifier(menu: dict[str, Any], item: dict[str, Any], mod_id: str) -> None:
    """Pure: take group `mod_id` off `item`; when no other item still uses it,
    delete the group and every CHOICE price override that points at it."""
    item["modifier_ids"] = [m for m in item.get("modifier_ids") or [] if m != mod_id]
    if any(mod_id in (i.get("modifier_ids") or []) for i in menu.get("items") or []):
        return
    menu["modifiers"] = [
        m for m in menu.get("modifiers") or [] if m.get("id") != mod_id
    ]
    for i in menu.get("items") or []:
        pi = i.get("price_info")
        if isinstance(pi, dict) and isinstance(pi.get("overrides"), list):
            pi["overrides"] = [
                ov
                for ov in pi["overrides"]
                if not (ov.get("type") == "MODIFIER" and ov.get("id") == mod_id)
            ]


def _drop_empty_required_groups(
    menu: dict[str, Any], item: dict[str, Any]
) -> list[str]:
    """Pure: detach every required group of `item` that has no option left, and
    return their names. A required group with zero options can never be
    satisfied, so it is never left on an item (and never left in the draft)."""
    by_id = {m.get("id"): m for m in menu.get("modifiers") or []}
    dropped: list[str] = []
    for mid in list(item.get("modifier_ids") or []):
        mod = by_id.get(mid)
        if mod is not None and _is_required(mod) and not mod.get("item_ids"):
            name = mod.get("name")
            dropped.append(
                str((name.get("en") if isinstance(name, dict) else name) or mid)
            )
            _detach_modifier(menu, item, mid)
    return dropped


def _unsellable_reason(
    menu: dict[str, Any],
    item: dict[str, Any],
    *,
    dropped: list[str],
    check_price: bool,
) -> str | None:
    """Pure: why `item` cannot be put on the menu, or None when it can.

    Unsellable when a required group lost every option (`dropped`, from
    `_drop_empty_required_groups`), or — with `check_price`, i.e. the caller
    described the item's groups — when it is priced 0 and has no required group
    left to price it: listed, it would sell for AED 0."""
    if dropped:
        return f"no sellable option in required group(s) {', '.join(dropped)}"
    if not check_price:
        return None
    if (item.get("price_info") or {}).get("price"):
        return None
    by_id = {m.get("id"): m for m in menu.get("modifiers") or []}
    priced_by_group = any(
        _is_required(m) and m.get("item_ids")
        for m in (by_id.get(mid) for mid in item.get("modifier_ids") or [])
        if m is not None
    )
    return None if priced_by_group else "priced 0 with no size to choose"


def _link_id(x: Any) -> Any:
    """A category's `items` entry is an id string or an `{id}` object."""
    return x.get("id") if isinstance(x, dict) else x


def _unlink_items(menu: dict[str, Any], item_ids: set[str]) -> list[str]:
    """Pure: drop `item_ids` from every category — its `item_ids`, or its
    `items` (id strings or `{id}` objects) — and return those removed."""
    removed: list[str] = []
    for cat in menu.get("categories") or []:
        ids = cat.get("item_ids")
        if isinstance(ids, list):
            removed.extend(i for i in ids if i in item_ids)
            cat["item_ids"] = [i for i in ids if i not in item_ids]
        links = cat.get("items")
        if isinstance(links, list):
            removed.extend(_link_id(x) for x in links if _link_id(x) in item_ids)
            cat["items"] = [x for x in links if _link_id(x) not in item_ids]
    return sorted(set(removed))
