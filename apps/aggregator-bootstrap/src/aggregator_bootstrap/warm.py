"""Capture and push a session — bootstrap, warm, and post-deploy hydrate.

Capturing from a logged-in `storage_state` and pushing is the same for a first
login and a periodic warm. The difference is only how the state got there: a
headed `login` writes it; a deploy/restart hydrates it from the API; a warm
reopens it, rotates the anti-bot cookie, and pushes the refresh back.

Keeta is the exception: it has no httpx sweep, so warming it also pulls its
orders (and best-effort finance) in-page (its `mtgsig` signing lives in the
page) and pushes the raw payloads to `/aggregators/keeta/orders` and
`/aggregators/keeta/finance`. Keeta pulls reopen the persistent `keeta.chrome`
profile login wrote — never a hydrated `storage_state` into a fresh Chrome,
which signs the merchant session out within minutes.
"""

from __future__ import annotations

import logging
from typing import Any

from . import observability
from .accounts import pull_account
from .browser import NeedsHumanLogin, NotLoggedInError, _storage_state_path
from .config import settings
from .deliveroo_pull import fetch_deliveroo_invoices
from .fingerprint import chrome_profile_dir
from .hydrate import hydrate_from_api
from .keeta_pull import fetch_keeta_finance, fetch_keeta_orders
from .push import (
    push_deliveroo_finance,
    push_keeta_finance,
    push_keeta_orders,
    push_session,
)
from .session_capture import capture, payload_from_probe

logger = logging.getLogger(__name__)


async def hydrate_then_warm(channel: str | None = None) -> dict[str, Any]:
    """Pull sessions from the API, then warm one channel or all of them.

    Called on every worker start so a new image with an empty volume resumes
    the previous session instead of looking logged-out.
    """
    try:
        restored = await hydrate_from_api()
        logger.info("hydrated channels from API: %s", restored or "(none)")
    except Exception:  # noqa: BLE001 — local files may still be good
        logger.exception(
            "hydrate from API failed; continuing with any local storage_state"
        )
    if channel:
        return await warm_channel(channel)
    return {"hydrated": True}


async def warm_channel(channel: str) -> dict[str, Any]:
    """Re-capture the channel's session from its stored state and push it.

    Keeta is the exception: it has no httpx replay path, so warming it means
    pulling its orders (and best-effort finance) in-page (mtgsig is signed
    there) and pushing those, rather than capturing a session fingerprint for
    the sweep to replay.
    """
    if channel == "keeta":
        # Full manual pull (this is what `warm-sessions --channel keeta` runs):
        # refresh the session + orders, then best-effort finance. The DAEMON does
        # NOT call this for its 3h job — it calls `warm_keeta_orders` so the slow
        # finance download stays a separate nightly KEETA_FINANCE job.
        result = await warm_keeta_orders()
        try:
            finance = await pull_keeta_finance_in_page()
            result = {**result, "keeta_finance": finance}
        except Exception:  # noqa: BLE001 — orders already pushed; finance is best-effort
            logger.exception("keeta in-page finance pull failed — orders still ok")
        return result
    payload = await capture(channel)
    result = await push_session(payload)
    logger.info("pushed %s session: %s", channel, result.get("status"))
    if channel == "deliveroo":
        # The invoice list replays over httpx, but the invoice DOWNLOAD 403s
        # behind Cloudflare — so pull it in-page here, after the session warm.
        # Best-effort: a download failure must not fail the session refresh.
        try:
            finance = await pull_deliveroo_invoices_in_page()
            result = {**result, "deliveroo_finance": finance}
        except Exception:  # noqa: BLE001 — the session warm already succeeded
            logger.exception(
                "deliveroo in-page invoice pull failed — session warm still ok"
            )
    return result


async def push_probe(channel: str, result) -> dict[str, Any]:
    """Push a session assembled from an already-open probe (headed login)."""
    payload = payload_from_probe(channel, result)
    pushed = await push_session(payload)
    logger.info("pushed %s session after login: %s", channel, pushed.get("status"))
    return pushed


async def warm_keeta_orders() -> dict[str, Any]:
    """Refresh the Keeta session cookies + pull ORDERS — the daemon's frequent job.

    This is the time-critical, quick half of the Keeta pull (finance is the separate
    nightly `pull_keeta_finance_in_page`). Recapturing the browser state keeps
    Keeta's session fresh in the DB every few hours, then orders are pulled in-page.
    """
    try:
        payload = await capture("keeta")
        await push_session(payload)
    except NeedsHumanLogin:
        logger.error("keeta needs a headed login; skipping in-page pull")
        raise
    return await pull_keeta_orders_in_page()


def _persistent_profile_or_raise(channel: str):
    """The live Chrome profile `login` wrote, or raise if it was never used.

    Keeta binds the merchant session to `keeta.chrome`. Hydrating cookies into a
    fresh Playwright `storage_state` context signs out within minutes
    (`LOGIN_ACCOUNTID` empty) even when the API session blob still looks live.
    Pulls must reopen that same profile. Deliveroo's menu `logon-pass` capture
    needs the persistent `deliveroo.chrome` profile for the same reason.
    """
    profile = chrome_profile_dir(settings.STORAGE_STATE_DIR, channel)
    if not profile.exists():
        raise NotLoggedInError(
            f"{channel} chrome profile missing at {profile}; "
            f"run: aggregator-bootstrap login --channel {channel}"
        )
    return profile


async def _open_persistent(pw, channel: str):
    """Open `channel`'s persistent Chrome profile — the same path headed login uses.

    Never `_open_storage_state_context`: that launches a fresh Chrome and hydrates
    cookies into it, which is the Keeta outage (session bound to keeta.chrome).
    """
    from .browser import _open_context

    _persistent_profile_or_raise(channel)
    return await _open_context(pw, channel, headed=not settings.HEADLESS)


async def pull_keeta_orders_in_page(*, months_back: int = 0) -> dict[str, Any]:
    """Fetch Keeta ORDERS in-page and push them. Finance is a SEPARATE nightly job
    (`pull_keeta_finance_in_page`) so its slow file downloads never block a heal or
    an orders pull behind them on the daemon's single consumer.

    Orders are the time-critical half: Keeta masks each order's customer
    name/phone/address to `***` a few hours after the order, so this runs every few
    hours to capture them first. Default lookback is the current month only —
    last-month history does not fit the daemon's 600s budget and is not what
    a 3-hourly unmask-PII pull is for. Playwright is imported lazily so this
    module imports without the browser lib.
    """
    from .engine import async_playwright

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            payloads = await fetch_keeta_orders(opened.context, months_back=months_back)
        finally:
            await opened.close()

    out: dict[str, Any] = {"ingested": 0, "payloads": 0}
    if payloads:
        result = await push_keeta_orders(payloads)
        logger.info("pushed %d keeta getOrders payloads: %s", len(payloads), result)
        out.update(result)
        out["payloads"] = len(payloads)
    else:
        logger.warning("keeta: no getOrders payloads fetched; nothing to push")
        observability.note_empty_capture("keeta", "orders")
    return out


async def pull_keeta_menu_in_page() -> dict[str, Any]:
    """Fetch the Keeta menu in-page and push it to the API (the catalog-sync feed).

    Mirrors `pull_keeta_orders_in_page`: open the persistent `keeta.chrome`
    profile, read the menu in-page (mtgsig-signed), push one payload per shop. The
    API stores it as the keeta menu snapshot that `menu_readers._read_keeta_menu`
    parses."""
    from .engine import async_playwright
    from .keeta_pull import fetch_keeta_menu
    from .push import push_keeta_menu

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            payloads = await fetch_keeta_menu(opened.context)
        finally:
            await opened.close()
    if not payloads:
        logger.warning("keeta: no menu payloads fetched; nothing to push")
        observability.note_empty_capture("keeta", "menu")
        return {"payloads": 0}
    result = await push_keeta_menu(payloads)
    logger.info("pushed %d keeta menu payload(s): %s", len(payloads), result)
    return {"payloads": len(payloads), **(result or {})}


async def pull_keeta_hours_in_page() -> list[dict[str, Any]]:
    """Read each Keeta shop's business status + today's hours in-page (signed).

    Keeta exposes only *today's* hours (SCM `shop/base/summary/list`), not a weekly
    schedule — so this is an audit/read, returning the raw per-shop
    `{shopId, businessStatus, todayBusinessHours:[{startTime,endTime}]}` (seconds
    from midnight). Reads SHOP_IDS off the menu route, then calls
    `fetch_keeta_today_hours`. Mirrors `pull_keeta_menu_in_page`'s context setup;
    the operator entry point is `fetch-keeta-hours`."""
    from .engine import async_playwright
    from .keeta_pull import (
        KEETA_MENU_ROUTE,
        _read_shop_ids,
        fetch_keeta_today_hours,
    )

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            page = await opened.context.new_page()
            await page.goto(
                KEETA_MENU_ROUTE, wait_until="domcontentloaded", timeout=60_000
            )
            await page.wait_for_timeout(6_000)  # let the SPA prime SHOP_IDS
            shop_ids = await _read_shop_ids(page)
            await page.close()
            if not shop_ids:
                logger.warning("keeta hours: no SHOP_IDS in sessionStorage")
                return []
            return await fetch_keeta_today_hours(opened.context, shop_ids)
        finally:
            await opened.close()


async def create_keeta_item_in_page(
    *,
    shop_id: str,
    name: str,
    category_id: str,
    price: str,
    active: bool = False,
    backend_category_id: str | None = None,
) -> dict[str, Any]:
    """Create one Keeta menu item in-page (mtgsig `saveSpu`) and return the raw
    response. Mirrors `pull_keeta_menu_in_page`'s context setup. Off-shelf by
    default. The backend category is resolved from `listConfig` unless supplied.
    The operator's entry point for the create (and the controlled create-then-delete
    verification) — a live storefront write, so it is a deliberate command, not part
    of any automatic sweep."""
    from .engine import async_playwright
    from .keeta_pull import create_keeta_spu

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await create_keeta_spu(
                opened.context,
                shop_id=shop_id,
                name=name,
                category_id=category_id,
                price=price,
                active=active,
                backend_category_id=backend_category_id,
            )
        finally:
            await opened.close()
    logger.info("keeta saveSpu result: %s", result)
    return result if isinstance(result, dict) else {"raw": result}


async def create_keeta_sized_item_in_page(
    *,
    shop_id: str,
    category_id: str,
    backend_category_id: str,
    item: dict[str, Any],
    active: bool = False,
) -> dict[str, Any]:
    """Create one sized Keeta item (choice groups + price-0 SPU) in-page. `item` is
    the API's `scripts.keeta_item_payload` JSON: `{name, name_ar, description,
    description_ar, groups:[…]}`. A live storefront write — deliberate command."""
    from .engine import async_playwright
    from .keeta_pull import create_keeta_sized_spu

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await create_keeta_sized_spu(
                opened.context,
                shop_id=shop_id,
                name=item["name"],
                name_ar=item.get("name_ar"),
                description=item.get("description"),
                description_ar=item.get("description_ar"),
                category_id=category_id,
                backend_category_id=backend_category_id,
                groups=item.get("groups") or [],
                active=active,
            )
        finally:
            await opened.close()
    logger.info("keeta sized create result: %s", result)
    return result


async def set_keeta_spu_status_in_page(
    *, shop_id: str, spu_ids: list[str], available: bool
) -> dict[str, Any]:
    """On/off-shelf Keeta SPUs in-page and read the status back. Deliberate command."""
    from .engine import async_playwright
    from .keeta_pull import set_keeta_spu_status

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await set_keeta_spu_status(
                opened.context, shop_id=shop_id, spu_ids=spu_ids, available=available
            )
        finally:
            await opened.close()
    logger.info("keeta spu status result: %s", result)
    return result


async def delete_keeta_item_in_page(*, shop_id: str, spu_id: str) -> dict[str, Any]:
    """Delete one Keeta menu item in-page (mtgsig `deleteSpu`) and return the raw
    response. The reverse of `create_keeta_item_in_page` — the second half of the
    controlled create-then-delete verification, and the operator's cleanup entry
    point. A live storefront write, so it is a deliberate command, never a sweep."""
    from .engine import async_playwright
    from .keeta_pull import delete_keeta_spu

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await delete_keeta_spu(
                opened.context, shop_id=shop_id, spu_id=spu_id
            )
        finally:
            await opened.close()
    logger.info("keeta deleteSpu result: %s", result)
    return result if isinstance(result, dict) else {"raw": result}


async def set_keeta_item_image_in_page(
    *, shop_id: str, spu_id: str, image_url: str
) -> dict[str, Any]:
    """Upload a product photo to Keeta's Venus store and attach it to one SPU
    in-page (mtgsig). Fetches the image bytes from `image_url` (the product's public
    GCS URL — the same source every other channel uses), so the VM does the whole
    thing headlessly. A live storefront write, deliberate, never part of a sweep."""
    import httpx

    from .engine import async_playwright
    from .keeta_pull import set_keeta_spu_image

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        resp = await client.get(image_url)
        resp.raise_for_status()
        image_bytes = resp.content
        content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0]
    ext = (content_type.split("/", 1)[-1] or "jpg").replace("jpeg", "jpg")

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await set_keeta_spu_image(
                opened.context,
                shop_id=shop_id,
                spu_id=spu_id,
                image_bytes=image_bytes,
                filename=f"item.{ext}",
                content_type=content_type,
            )
        finally:
            await opened.close()
    logger.info("keeta set-image result: %s", result)
    return result if isinstance(result, dict) else {"raw": result}


async def copy_keeta_menu_in_page(
    *, source_shop_id: str, target_shop_ids: list[str]
) -> dict[str, Any]:
    """Copy a Keeta store's FULL menu into other stores in-page (mtgsig
    `synchronizeMenu`) and return the raw response. The easy way to sync the
    non-Foodics Keeta branches: copy from a Foodics-synced source (Sharjah/Barsha)
    into the non-Foodics targets (Al Karama, DSO); it fully replaces each target's
    menu and runs as a server-side task over a few minutes (poll with
    `list_keeta_menu_copy_tasks_in_page`). A live storefront write — a deliberate
    command, never a sweep."""
    from .engine import async_playwright
    from .keeta_pull import copy_keeta_menu

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await copy_keeta_menu(
                opened.context,
                source_shop_id=source_shop_id,
                target_shop_ids=target_shop_ids,
            )
        finally:
            await opened.close()
    logger.info("keeta synchronizeMenu result: %s", result)
    return result if isinstance(result, dict) else {"raw": result}


async def list_keeta_menu_copy_tasks_in_page() -> dict[str, Any]:
    """List the Keeta menu-copy sync tasks in-page (the portal's "Task progress"
    tab) and return the raw response — poll this after a copy to see each task's
    status (running / success / partial failure)."""
    from .engine import async_playwright
    from .keeta_pull import list_keeta_menu_copy_tasks

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await list_keeta_menu_copy_tasks(opened.context)
        finally:
            await opened.close()
    return result if isinstance(result, dict) else {"raw": result}


async def pull_keeta_finance_in_page(
    *, months_back: int | None = None
) -> dict[str, Any]:
    """Fetch Keeta FINANCE (settled statement/billing files) in-page + httpx, push.

    Split from the orders pull: it re-downloads settled files and is slow, so the
    daemon runs it once nightly at the lowest priority. `months_back` bounds how far
    the newest-first LIST calls reach (default `WORKER_KEETA_FINANCE_MONTHS_BACK`) so
    it no longer re-downloads the entire history every run; ingest is idempotent so a
    re-fetch is only wasteful, never wrong.

    The Keeta account's `extras` (`shop_ids`, `customer_id`) are threaded in as
    *fallbacks* — the live V2 endpoint and sessionStorage still win, and an account
    with no extras behaves exactly as before.
    """
    from .engine import async_playwright

    if months_back is None:
        months_back = settings.WORKER_KEETA_FINANCE_MONTHS_BACK
    account = await pull_account("keeta")
    extras = (account.extras if account else None) or {}
    raw_shop_ids = extras.get("shop_ids")
    fallback_shop_ids = (
        [str(s) for s in raw_shop_ids if s] if isinstance(raw_shop_ids, list) else None
    ) or None
    customer_id = str(extras.get("customer_id") or "").strip() or None

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            finance_payloads, finance_note = await fetch_keeta_finance(
                opened.context,
                months_back=max(months_back, 2),
                fallback_shop_ids=fallback_shop_ids,
                customer_id=customer_id,
            )
        finally:
            await opened.close()

    out: dict[str, Any] = {}
    if finance_payloads:
        finance_result = await push_keeta_finance(finance_payloads)
        logger.info(
            "pushed %d keeta finance payloads: %s",
            len(finance_payloads),
            finance_result,
        )
        out["finance"] = finance_result
    elif finance_note:
        logger.warning("keeta finance: %s", finance_note)
        out["finance_truncation_note"] = finance_note
    return out


async def set_keeta_shop_status_in_page(
    commands: list[dict[str, Any]], *, dry_run: bool = False
) -> list[dict[str, Any]]:
    """Busy mode on Keeta: rest/open each commanded shop on the persistent
    profile (one Chrome, torn down after) and read each back."""
    from .engine import async_playwright
    from .keeta_pull import set_keeta_shop_status

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            results = await set_keeta_shop_status(
                opened.context, commands, dry_run=dry_run
            )
        finally:
            await opened.close()
    logger.info("keeta shop status: %s", results)
    return results


async def reconcile_keeta_availability_in_page(
    commands: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """MM's item + size availability onto each commanded Keeta shop, on the
    persistent profile (one Chrome, torn down after). The API plans each shop
    against this run's own read; dry-run is the API's call, per plan."""
    from .engine import async_playwright
    from .keeta_pull import reconcile_keeta_availability
    from .push import plan_keeta_availability

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            results = await reconcile_keeta_availability(
                opened.context, commands, plan_for=plan_keeta_availability
            )
        finally:
            await opened.close()
    logger.info(
        "keeta availability: %s",
        [{k: r.get(k) for k in ("id", "ok", "dry_run", "applied")} for r in results],
    )
    return results


async def write_keeta_hours_in_page(
    *,
    windows: list[dict[str, Any]] | None = None,
    wait_seconds: int = 8,
    persist: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write Keeta hours in-page on the persistent profile.

    The daemon's nightly `KEETA_HOURS` job pulls MM's weekly schedule from the
    API, passes it as `windows` (each `{shop_id, weekly}`) with `persist=True`,
    and `dry_run` echoing `BRANCH_HOURS_SYNC_LIVE`. `probe-keeta-hours-save`
    keeps `persist=False` so it only listens. One Chrome, torn down after.
    """
    from .engine import async_playwright
    from .keeta_pull import write_keeta_today_hours

    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "keeta")
        try:
            result = await write_keeta_today_hours(
                opened.context,
                windows=windows,
                wait_seconds=wait_seconds,
                persist=persist,
                dry_run=dry_run,
            )
        finally:
            await opened.close()
    logger.info("keeta hours write: %s", result)
    return result


async def pull_deliveroo_menu_in_page() -> dict[str, Any]:
    """Capture the Deliveroo menu in-page and push it (the catalog-sync feed).

    Opens the persistent `deliveroo.chrome` profile (headed under Xvfb so the
    `logon-pass` exchange clears Cloudflare). Hours are NOT captured here — the
    API reads them over httpx (`GET /api/restaurants/{id}/opening_hours`). The
    Opening-Hours page is still the sit-on surface because that is what fires
    the webrom menu + logon-pass; only the hours JSON is ignored.
    """
    from .deliveroo_pull import fetch_deliveroo_menu
    from .engine import async_playwright
    from .push import push_deliveroo_menu

    account = await pull_account("deliveroo")
    async with async_playwright() as pw:
        opened = await _open_persistent(pw, "deliveroo")
        try:
            # Refresh the browser token FIRST — the web session goes stale fast
            # and the hub redirects to /login (so the capture sees nothing).
            # Deliveroo has no OTP, so an email/password re-login mints a fresh
            # `token` cookie context-wide. Best-effort, exactly like the invoice pull.
            if account and account.email and account.password:
                try:
                    from .channels.login import login_deliveroo

                    await login_deliveroo(
                        opened.context,
                        email=account.email,
                        password=account.password,
                    )
                except Exception:  # noqa: BLE001 — try the capture with what we have
                    logger.warning(
                        "deliveroo: in-page re-login failed; attempting the "
                        "menu capture with the persistent session anyway"
                    )
            payloads = await fetch_deliveroo_menu(opened.context)
        finally:
            await opened.close()
    if not payloads:
        logger.warning("deliveroo: no menu captured; nothing to push")
        observability.note_empty_capture("deliveroo", "menu")
        return {"payloads": 0}
    result = await push_deliveroo_menu(payloads)
    logger.info("pushed %d deliveroo menu payload(s): %s", len(payloads), result)
    return {"payloads": len(payloads), **(result or {})}


async def pull_deliveroo_invoices_in_page(*, since_days: int = 45) -> dict[str, Any]:
    """Fetch Deliveroo invoices (CSV + PDF) in-page and push the payloads.

    Resolves the org id from the stored Deliveroo account `extras` (the same
    `org_id` the httpx provider reads), opens the hydrated storage_state context
    (headed real Chrome under Xvfb, which passes Cloudflare), downloads each
    in-window invoice's statement CSV and PDF in-page, and pushes them to the
    API's `/deliveroo/finance` endpoint. Playwright is imported lazily so this
    module imports without the browser lib.
    """
    from .browser import _open_storage_state_context
    from .engine import async_playwright

    account = await pull_account("deliveroo")
    org_id = str((account.extras.get("org_id") if account else None) or "").strip()
    if not org_id:
        logger.warning(
            "deliveroo: no org_id in account extras — skipping in-page invoice pull"
        )
        return {"skipped": "no org_id"}

    state = _storage_state_path("deliveroo")
    if not state.exists():
        raise NotLoggedInError(
            f"deliveroo session state missing at {state}; run a login/bootstrap first"
        )

    async with async_playwright() as pw:
        opened = await _open_storage_state_context(pw, "deliveroo")
        try:
            # Refresh the browser token FIRST. The hydrated storage_state's web
            # session goes stale quickly — the console redirects to /login and
            # the invoice DOWNLOAD then 401s (verified on the VM). Headed real
            # Chrome already clears Cloudflare on the download (the block is 401
            # auth, no longer a 403 interstitial), so all that is missing is a
            # fresh token: an email/password re-login (Deliveroo has no OTP) mints
            # a new `token` cookie context-wide, which the in-page download then
            # carries. Best-effort — a login failure still attempts the fetch, so
            # a transient login hiccup degrades to "list only", never a crash.
            if account and account.email and account.password:
                try:
                    from .channels.login import login_deliveroo

                    await login_deliveroo(
                        opened.context,
                        email=account.email,
                        password=account.password,
                    )
                except Exception:  # noqa: BLE001 — fall through to a best-effort fetch
                    logger.warning(
                        "deliveroo: in-page re-login failed; attempting the "
                        "invoice fetch with the hydrated session anyway"
                    )
            payloads, note = await fetch_deliveroo_invoices(
                opened.context, org_id=org_id, since_days=since_days
            )
        finally:
            await opened.close()

    out: dict[str, Any] = {"payloads": len(payloads)}
    if payloads:
        result = await push_deliveroo_finance(payloads)
        logger.info("pushed %d deliveroo invoice payloads: %s", len(payloads), result)
        out.update(result)
    else:
        logger.warning("deliveroo: no invoice payloads fetched; nothing to push")
        observability.note_empty_capture("deliveroo", "invoices")
    if note:
        logger.warning("deliveroo finance: %s", note)
        out["truncation_note"] = note
    return out


__all__ = [
    "warm_channel",
    "warm_keeta_orders",
    "pull_keeta_orders_in_page",
    "pull_keeta_finance_in_page",
    "write_keeta_hours_in_page",
    "pull_deliveroo_invoices_in_page",
    "pull_deliveroo_menu_in_page",
    "push_keeta_orders",
    "hydrate_then_warm",
    "push_probe",
]
