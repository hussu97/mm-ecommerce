"""Manage the catalogue + branch hours once in MM, reconcile them to the channels.

The write-side counterpart to the ingest. The **safe half** builds MM's desired
menu/schedule, compares it against each integrator's last read, and stores the
drift. Every write path is gated behind `CATALOG_SYNC_ENABLED` and defaults to
dry-run (`plan_push` always; `create_menu_item` / `hours_writers` unless the
caller passes `dry_run=False`).

Layers:
- `build_mm_menu` / `build_mm_hours` — MM's catalogue and a branch's weekly
  schedule, as the channel-neutral `NormalizedMenu` / `NormalizedHours` the diff
  eats. This is the "desired" side.
- `refresh_target` — read one integrator's live menu/hours (gated by
  `CATALOG_SYNC_READ_ENABLED`) via `menu_readers`, and upsert the snapshot.
- `compute_drift` — diff the desired side against the stored snapshot and persist
  the result on the snapshot, so the admin drift report is a read.
- `refresh_all` / `compute_drift_all` — the per-target-isolated sweep (one
  target failing never blocks the rest), the same shape `ingest._sweep_all` uses.
- `plan_push` — the write entry point: 503s unless `CATALOG_SYNC_ENABLED`, and
  returns a dry-run plan (the approved deltas it *would* apply). Live hours
  writes go through `hours_writers` (httpx) / the Keeta worker job; live menu
  create goes through `create_menu_item`.

Routing (from `docs/integrators-and-aggregators.md`): menu writes for the
two integrated branches target Foodics' `Grubtech` group + price tag; non-Foodics
outlets target the portal; hours fan out per portal for every outlet.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import advisory_lock
from app.core.config import settings
from app.core.database import (
    SchedulerSessionFactory as AsyncSessionFactory,  # noqa: N813 — scheduler pool, kept under this name for existing patch points
)
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ServiceUnavailableError,
)
from app.models.aggregator import AGGREGATOR_CHANNELS
from app.models.branch import Branch
from app.models.catalog_sync import (
    SNAPSHOT_ERROR,
    SNAPSHOT_HOURS,
    SNAPSHOT_MENU,
    SNAPSHOT_OK,
    SYNC_TARGETS,
    TARGET_FOODICS,
    AggregatorMenuSnapshot,
)
from app.models.external_item_map import METHOD_EXACT, METHOD_FUZZY, ExternalItemMap
from app.models.menu import MenuGroup, MenuGroupProduct
from app.models.modifier import Modifier, ProductModifier
from app.models.product import Product
from app.services import branch_hours_service
from app.services.aggregators import catalog_mapping, menu_readers, portal_options
from app.services.aggregators.catalog_diff import (
    ACTION_DELETE,
    K_ITEM_EXTRA,
    K_ITEM_MISSING,
    K_ITEM_PRICE,
    HoursDiff,
    MenuDiff,
    diff_hours,
    diff_menu,
)
from app.services.aggregators.menu_normalized import (
    NormalizedCategory,
    NormalizedHours,
    NormalizedItem,
    NormalizedMenu,
    NormalizedModifierGroup,
    NormalizedOption,
    NormalizedShift,
)
from app.services.catalog import aggregator_pricing, menu_group_service

logger = logging.getLogger(__name__)

# Advisory lock, extending the aggregator series (…4805–…480A) so the catalog
# sweep never overlaps itself across the blue/green slots.
_CATALOG_SYNC_LOCK_KEY = 0x6D6D_4241_5443_480B


def _product_i18n(product: Product) -> dict[str, Any]:
    """The full bilingual card MM holds for a product, in one shape every provider
    create/enrich pulls from — so a new item lands on the marketplaces with its
    English + Arabic name and description and its image, not just a bare name.

    Arabic lives in `product.translations["ar"]` (`{name, description}`); the
    English are the scalar `name`/`description`; the image is the first entry of
    `image_urls` (a public GCS URL). Missing pieces come back as None so a provider
    that cannot take one simply omits it.
    """
    tr = product.translations or {}
    ar = tr.get("ar") if isinstance(tr, dict) else {}
    ar = ar if isinstance(ar, dict) else {}
    images = product.image_urls or []
    return {
        "name": product.name,
        "name_ar": (ar.get("name") or None),
        "description": (product.description or None),
        "description_ar": (ar.get("description") or None),
        "image_url": (images[0] if images else None),
    }


async def _fetch_image_bytes(url: str) -> tuple[bytes, str] | None:
    """Download a product image (our public GCS URL) → (bytes, content_type), for
    the providers that host images on their own CDN (Careem) rather than fetching a
    foreign URL. Returns None on any failure — an image is enrichment, never a
    reason to fail the create."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0]
            return resp.content, ctype
    except Exception as exc:  # noqa: BLE001 — image is best-effort
        logger.warning("catalog-sync: image fetch failed for %s: %s", url, exc)
        return None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ── MM desired side ───────────────────────────────────────────────────────────


def _ar(row: Any, field: str) -> str | None:
    """The Arabic value of a translated field from a row's `translations` JSONB
    (`{"ar": {"name": ..., "description": ...}}`), or None. MM is the source of
    truth for localisation, so this feeds the desired side of the diff."""
    tr = getattr(row, "translations", None) or {}
    return (tr.get("ar") or {}).get(field)


def _product_to_item(product: Product) -> NormalizedItem:
    groups: list[NormalizedModifierGroup] = []
    for pm in sorted(
        portal_options.marketplace_links(product.product_modifiers),
        key=lambda p: p.display_order,
    ):
        mod = pm.modifier
        groups.append(
            NormalizedModifierGroup(
                name=mod.name,
                name_ar=_ar(mod, "name"),
                external_ref=mod.reference,
                min_options=pm.minimum_options,
                max_options=pm.maximum_options,
                options=[
                    NormalizedOption(
                        name=o.name,
                        name_ar=_ar(o, "name"),
                        external_ref=o.sku,
                        # The marketplace price — the aggregator price when
                        # one is set — because this is what the channels quote.
                        price=aggregator_pricing.option_price(o),
                        is_available=o.is_active,
                    )
                    for o in sorted(mod.options, key=lambda x: x.display_order)
                ],
            )
        )
    images = getattr(product, "image_urls", None) or []
    return NormalizedItem(
        name=product.name,
        name_ar=_ar(product, "name"),
        external_id=str(product.id),
        external_ref=product.sku,
        description=product.description,
        description_ar=_ar(product, "description"),
        image_url=images[0] if images else None,
        price=aggregator_pricing.product_price(product),
        is_available=product.is_active,
        category_ref=str(product.category_id) if product.category_id else None,
        modifier_groups=groups,
    )


async def build_mm_menu(
    db: AsyncSession, *, target: str, branch_id: Any = None
) -> NormalizedMenu:
    """MM's desired menu for one target — the integrator menu tree, as-laid-out.

    The desired menu is now the **integrator root**: its L1 groups are the
    categories, and each L1 group's member products are the items. This replaced
    the old `sync_to_aggregators` flag grouped by `Product.category` — "goes to
    the marketplaces" is now "is a member of the integrator tree", and the
    operator arranges the marketplace menu directly rather than through a hidden
    per-product switch. The tree is two deep by construction (the service refuses
    a third level), which is the shape Foodics' Grubtech menu wants.

    `target` no longer changes membership — the one integrator menu is the source
    for every marketplace; the target only decides where the diff/write lands.
    `branch_id`, when given, is the outlet the menu is for: a category limited to
    other branches (`MenuGroup.marketplace_branch_ids`) is left out, so that
    outlet's drift does not report the category as missing. Without it (Foodics,
    which is account-level) every live category is included.
    """
    root = await menu_group_service.integrator_root(db)
    if root is None:
        return NormalizedMenu(source="mm", categories=[])

    l1_groups = [
        group
        for group in (
            await db.execute(
                select(MenuGroup)
                .where(
                    MenuGroup.parent_id == root.id,
                    MenuGroup.deleted_at.is_(None),
                    MenuGroup.is_active == True,  # noqa: E712
                )
                .options(selectinload(MenuGroup.members))
                .order_by(MenuGroup.display_order, MenuGroup.name)
            )
        )
        .scalars()
        .unique()
        if branch_id is None
        or group.marketplace_branch_ids is None
        or branch_id in group.marketplace_branch_ids
    ]

    # Every product in the tree, loaded once with its modifiers.
    member_ids = [m.product_id for g in l1_groups for m in g.members]
    products_by_id: dict[Any, Product] = {}
    if member_ids:
        rows = (
            await db.execute(
                select(Product)
                .where(Product.id.in_(member_ids))
                .options(
                    selectinload(Product.product_modifiers)
                    .selectinload(ProductModifier.modifier)
                    .selectinload(Modifier.options),
                )
            )
        ).scalars()
        products_by_id = {p.id: p for p in rows}

    categories: list[NormalizedCategory] = []
    for group in l1_groups:
        cat = NormalizedCategory(
            name=group.name,
            name_ar=group.name_localized or _ar(group, "name"),
            external_id=str(group.id),
        )
        for member in sorted(group.members, key=lambda m: m.display_order):
            product = products_by_id.get(member.product_id)
            # An inactive product stays in the tree but drops off the sent menu,
            # the same way `is_available` handled the old flagged list.
            if product is None or not product.is_active:
                continue
            cat.items.append(_product_to_item(product))
        if cat.items:
            categories.append(cat)
    return NormalizedMenu(source="mm", categories=categories)


async def build_mm_hours(db: AsyncSession, branch_id: Any) -> NormalizedHours:
    """A branch's canonical weekly schedule as the desired hours.

    Reads the schedule through `branch_hours_service`, the one owner of the weekly
    rows — this is the marketplace fan-out consuming the same source of truth the
    storefront and trading-hours logic read.
    """
    rows = await branch_hours_service.list_weekly(db, branch_id)
    return NormalizedHours(
        source="mm",
        shifts=[NormalizedShift(r.weekday, r.opens, r.closes) for r in rows],
    )


# ── Mapping reuse (external_item_map, not a parallel table) ───────────────────


async def propose_mappings_from_menu(
    db: AsyncSession, *, target: str, menu: NormalizedMenu
) -> dict[str, int]:
    """Seed the shared `external_item_map` review queue from a fetched menu.

    Reuse, not a parallel map: every category, item **and option** a read finds on
    `target` is recorded as an *unapproved* proposal, matched to its MM id (item by
    exact normalised name, option by name+price — a bare option name is ambiguous
    across products), so it surfaces in the one item-mappings admin queue alongside
    the ingest's own proposals. Delegates to `catalog_mapping.resolve_menu` with
    `approve_exact=False`: it never approves, and never touches a row a human owns.
    """
    rep = await catalog_mapping.resolve_menu(db, target, menu, approve_exact=False)
    return {
        "categories": rep.categories_matched + len(menu.categories),
        "items": rep.products_matched + len(rep.products_unmatched),
        "options": rep.options_matched + len(rep.options_unmatched),
    }


async def resolve_and_approve_mappings(
    db: AsyncSession, *, target: str
) -> dict[str, Any]:
    """Approve the confident matches for `target` from its last menu read.

    The deliberate "figure out the mapping" action behind the admin button: it
    reads the stored snapshot (no marketplace session needed) and, via
    `catalog_mapping.resolve_menu(approve_exact=True)`, approves every item that
    matches an MM product by exact name and every option that matches by name+price
    — leaving the genuine variants (a "(Serves 3-5)" size, a plural/singular
    option) as unapproved proposals for a human. Idempotent; never overrides a
    human's manual mapping. Returns the report so the console can show what landed.
    """
    snap = await _latest_menu_snapshot(db, target)
    if snap is None or snap.normalized is None:
        raise BadRequestError(
            f"No menu snapshot for {target} yet — refresh its menu first."
        )
    menu = NormalizedMenu.from_dict(snap.normalized)
    rep = await catalog_mapping.resolve_menu(db, target, menu, approve_exact=True)
    return rep.to_dict()


async def _latest_menu_snapshot(
    db: AsyncSession, target: str
) -> AggregatorMenuSnapshot | None:
    """The newest menu snapshot for a target across all outlets. A marketplace's
    menu is the same catalogue on every outlet, so any recent read is a valid
    mapping source; Foodics has a single account-level snapshot regardless."""
    return (
        await db.execute(
            select(AggregatorMenuSnapshot)
            .where(
                AggregatorMenuSnapshot.target == target,
                AggregatorMenuSnapshot.kind == SNAPSHOT_MENU,
                AggregatorMenuSnapshot.normalized.isnot(None),
            )
            .order_by(AggregatorMenuSnapshot.fetched_at.desc().nullslast())
            .limit(1)
        )
    ).scalar_one_or_none()


# ── Hours normalisation per channel (for the writer) ──────────────────────────

#: Each portal's cap on shifts per day (audit + operations map). Keeta tops out at
#: 5 periods/day; the others take several slots. None = no known cap.
_MAX_SHIFTS_PER_DAY: dict[str, int | None] = {
    "keeta": 5,
    "careem": None,
    "talabat": None,
    "deliveroo": None,
    "noon": None,
}


def normalize_hours_for_channel(
    hours: NormalizedHours, target: str
) -> tuple[NormalizedHours, list[str]]:
    """MM's weekly schedule reshaped to one portal's limits, with warnings.

    Pure: caps shifts/day where a portal does (Keeta ≤5) and reports what it had
    to drop, so the writer never silently loses a shift. Ordering per day so the
    kept shifts are the earliest.
    """
    cap = _MAX_SHIFTS_PER_DAY.get(target)
    warnings: list[str] = []
    if cap is None:
        return hours, warnings
    by_day: dict[int, list] = {}
    for s in hours.shifts:
        by_day.setdefault(s.weekday, []).append(s)
    kept = []
    for day, shifts in by_day.items():
        shifts.sort(key=lambda x: x.opens)
        if len(shifts) > cap:
            warnings.append(
                f"{target}: weekday {day} has {len(shifts)} shifts; capped to {cap}"
            )
            shifts = shifts[:cap]
        kept.extend(shifts)
    return NormalizedHours(
        source=hours.source, shifts=kept, closures=hours.closures
    ), warnings


# ── Snapshots ─────────────────────────────────────────────────────────────────


async def _get_snapshot(
    db: AsyncSession, target: str, branch_id: Any, kind: str
) -> AggregatorMenuSnapshot | None:
    stmt = select(AggregatorMenuSnapshot).where(
        AggregatorMenuSnapshot.target == target,
        AggregatorMenuSnapshot.kind == kind,
    )
    if branch_id is None:
        stmt = stmt.where(AggregatorMenuSnapshot.branch_id.is_(None))
    else:
        stmt = stmt.where(AggregatorMenuSnapshot.branch_id == branch_id)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _upsert_snapshot(
    db: AsyncSession,
    *,
    target: str,
    branch_id: Any,
    kind: str,
    source: str,
    status: str,
    raw: Any = None,
    normalized: dict | None = None,
    diff: dict | None = None,
    stats: dict | None = None,
    error: str | None = None,
) -> AggregatorMenuSnapshot:
    snap = await _get_snapshot(db, target, branch_id, kind)
    if snap is None:
        snap = AggregatorMenuSnapshot(target=target, branch_id=branch_id, kind=kind)
        db.add(snap)
    snap.source = source
    snap.status = status
    if raw is not None:
        snap.raw = raw
    if normalized is not None:
        snap.normalized = normalized
    if diff is not None:
        snap.diff = diff
    if stats is not None:
        snap.stats = stats
    if error is not None or status == SNAPSHOT_ERROR:
        snap.error = error
    if status == SNAPSHOT_OK:
        snap.fetched_at = _utcnow()
        snap.error = None
    await db.flush()
    return snap


async def store_worker_menu(
    db: AsyncSession, *, target: str, payloads: list[dict[str, Any]]
) -> AggregatorMenuSnapshot:
    """Store a headed-worker menu push (Keeta today) as the target's menu snapshot.

    Keeta/Deliveroo cannot be read server-side, so the worker fetches the menu
    in-page and pushes it here; this records it as the same
    `aggregator_menu_snapshot` the live readers write, so drift + mapping run off it
    unchanged. The worker sends one payload per shop and the catalogue is the same
    across shops, so the first non-empty payload is the snapshot raw that
    `menu_readers._read_<target>_menu` parses. Unconditional (not read-gated): the
    worker only runs when the operator has turned its job on."""
    raw: Any = {}
    for p in payloads or []:
        if isinstance(p, dict) and (p.get("categories") or p.get("spus")):
            raw = p
            break
    return await _upsert_snapshot(
        db,
        target=target,
        branch_id=None,
        kind=SNAPSHOT_MENU,
        source=menu_readers.source_for(target),
        status=SNAPSHOT_OK,
        raw=raw,
        stats={"shops": len(payloads or [])},
    )


async def store_worker_menu_and_hours(
    db: AsyncSession, *, target: str, payloads: list[dict[str, Any]]
) -> AggregatorMenuSnapshot:
    """Store a headed-worker push that carries BOTH menu and hours in one payload
    (Deliveroo: `[{rst_id, menu, hours}]`) as two snapshots — SNAPSHOT_MENU (raw =
    `menu`) and SNAPSHOT_HOURS (raw = `hours`) — so `_read_deliveroo_menu` and
    `_read_deliveroo_hours` each parse the piece they need. Mirrors
    `store_worker_menu`; unconditional (the worker only runs when its job is on).
    Returns the menu snapshot (the primary of the pair)."""
    menu_raw: Any = {}
    hours_raw: Any = {}
    for p in payloads or []:
        if not isinstance(p, dict):
            continue
        if (
            not menu_raw
            and isinstance(p.get("menu"), dict)
            and p["menu"].get("categories")
        ):
            menu_raw = p["menu"]
        if (
            not hours_raw
            and isinstance(p.get("hours"), dict)
            and p["hours"].get("hours")
        ):
            hours_raw = p["hours"]
    source = menu_readers.source_for(target)
    if hours_raw:
        await _upsert_snapshot(
            db,
            target=target,
            branch_id=None,
            kind=SNAPSHOT_HOURS,
            source=source,
            status=SNAPSHOT_OK,
            raw=hours_raw,
        )
    return await _upsert_snapshot(
        db,
        target=target,
        branch_id=None,
        kind=SNAPSHOT_MENU,
        source=source,
        status=SNAPSHOT_OK,
        raw=menu_raw,
        stats={"restaurants": len(payloads or [])},
    )


# ── Read side (gated) ─────────────────────────────────────────────────────────


def _ensure_read_enabled() -> None:
    if not settings.CATALOG_SYNC_READ_ENABLED:
        raise ServiceUnavailableError(
            "Catalog sync reads are disabled (CATALOG_SYNC_READ_ENABLED)",
        )


async def refresh_target(
    db: AsyncSession, *, target: str, branch_id: Any, kind: str = SNAPSHOT_MENU
) -> AggregatorMenuSnapshot:
    """Read one integrator's live menu/hours and store the snapshot. Gated.

    Read-only against the portal, but it opens a marketplace session, so it is
    gated by `CATALOG_SYNC_READ_ENABLED`. A read failure marks the snapshot
    `error`/`stale` and never raises past the caller's isolation.
    """
    _ensure_read_enabled()
    try:
        if kind == SNAPSHOT_HOURS:
            hours = await menu_readers.fetch_hours(
                db, target=target, branch_id=branch_id
            )
            return await _upsert_snapshot(
                db,
                target=target,
                branch_id=branch_id,
                kind=SNAPSHOT_HOURS,
                source=menu_readers.source_for(target),
                status=SNAPSHOT_OK,
                normalized=hours.to_dict(),
            )
        menu = await menu_readers.fetch_menu(db, target=target, branch_id=branch_id)
        # Reuse: feed what we read into the shared item-map review queue (guessing
        # MM ids by exact name), so mapping review is one queue, not two.
        proposed = await propose_mappings_from_menu(db, target=target, menu=menu)
        return await _upsert_snapshot(
            db,
            target=target,
            branch_id=branch_id,
            kind=SNAPSHOT_MENU,
            source=menu_readers.source_for(target),
            status=SNAPSHOT_OK,
            normalized=menu.to_dict(),
            stats={"categories": len(menu.categories), "proposed": proposed},
        )
    except Exception as exc:  # noqa: BLE001 — record, never crash the sweep
        logger.warning("catalog-sync read failed for %s/%s: %s", target, kind, exc)
        return await _upsert_snapshot(
            db,
            target=target,
            branch_id=branch_id,
            kind=kind,
            source=menu_readers.source_for(target),
            status=SNAPSHOT_ERROR,
            error=str(exc),
        )


# ── Drift (safe, no writes) ───────────────────────────────────────────────────


async def compute_menu_drift(
    db: AsyncSession, *, target: str, branch_id: Any
) -> MenuDiff | None:
    """Diff MM's desired menu against the stored snapshot; persist + return it.

    Returns None when there is no snapshot to compare against yet (nothing has
    been read for this target/outlet) — the report shows "no data" rather than a
    misleading empty diff.
    """
    snap = await _get_snapshot(db, target, branch_id, SNAPSHOT_MENU)
    if snap is None or snap.normalized is None:
        return None
    desired = await build_mm_menu(db, target=target, branch_id=branch_id)
    actual = NormalizedMenu.from_dict(snap.normalized)
    result = diff_menu(
        desired,
        actual,
        target=target,
        enforce_price_parity=settings.CATALOG_SYNC_ENFORCE_PRICE_PARITY,
    )
    snap.diff = result.to_dict()
    await db.flush()
    return result


async def compute_hours_drift(
    db: AsyncSession, *, target: str, branch_id: Any
) -> HoursDiff | None:
    snap = await _get_snapshot(db, target, branch_id, SNAPSHOT_HOURS)
    if snap is None or snap.normalized is None:
        return None
    desired = await build_mm_hours(db, branch_id)
    actual = NormalizedHours.from_dict(snap.normalized)
    result = diff_hours(desired, actual, target=target)
    snap.diff = result.to_dict()
    await db.flush()
    return result


# ── Write side (hard-gated, dry-run in Phase 1) ───────────────────────────────


def _ensure_write_enabled() -> None:
    if not settings.CATALOG_SYNC_ENABLED:
        raise ServiceUnavailableError(
            "Catalog sync writes are disabled (CATALOG_SYNC_ENABLED)",
        )


async def plan_push(
    db: AsyncSession, *, target: str, branch_id: Any, kind: str = SNAPSHOT_MENU
) -> dict[str, Any]:
    """The write entry point. 503s unless enabled; a dry-run plan even then.

    Never mutates a portal: with the flag on it returns the plan (the deltas
    it *would* apply) so the shape can be reviewed. Live hours writes go
    through `hours_writers` (httpx) / the Keeta worker job; live menu create
    goes through `create_menu_item` — both still dry-run by default.
    """
    _ensure_write_enabled()
    warnings: list[str] = []
    if kind == SNAPSHOT_HOURS:
        drift = await compute_hours_drift(db, target=target, branch_id=branch_id)
        deltas = drift.to_dict()["deltas"] if drift else []
        # The concrete thing the writer would set: MM's schedule, normalised to
        # this portal's limits (Keeta ≤5 periods/day).
        desired = await build_mm_hours(db, branch_id)
        shaped, warnings = normalize_hours_for_channel(desired, target)
        ops = [
            {
                "op": "set_weekly_schedule",
                "shifts": [s.to_dict() for s in shaped.shifts],
            }
        ]
    else:
        drift = await compute_menu_drift(db, target=target, branch_id=branch_id)
        deltas = drift.to_dict()["deltas"] if drift else []
        snap = await _get_snapshot(db, target, branch_id, SNAPSHOT_MENU)
        actual = (
            NormalizedMenu.from_dict(snap.normalized)
            if snap and snap.normalized
            else NormalizedMenu(source=target)
        )
        ops = _build_menu_ops(deltas, actual)
    return {
        "dry_run": True,
        "target": target,
        "route": _route_for(target),
        "kind": kind,
        "would_apply": deltas,
        "operations": ops,
        "warnings": warnings,
        "note": (
            "Phase-1 push is a dry run — no portal, Foodics group/price tag, or "
            "hours were modified. `operations` is the concrete plan the writer "
            "would execute (menu ops carry the channel id resolved from the last "
            "read; the Foodics route targets the Grubtech group + price tag)."
        ),
    }


async def apply_menu_push(
    db: AsyncSession,
    *,
    target: str = TARGET_FOODICS,
    branch_id: Any = None,
    dry_run: bool = True,
    apply_deletes: bool = False,
) -> dict[str, Any]:
    """Execute the menu-drift plan for a target. Hard-gated by `CATALOG_SYNC_ENABLED`.

    Foodics master path only (the two integrated branches): a write cascades to
    every marketplace and covers Barsha + Sharjah at once, so Foodics snapshots
    (and this apply) are account-level (`branch_id=None`). Two write actions, both
    reversible and both leaving the POS product untouched:

    - **price parity** — for each `item_price_mismatch` set the Grubtech price-tag
      price to MM's via `set_price_tag_product_price`;
    - **removal** — for each `item_extra_on_channel` remove the product from the
      Grubtech price tag via `remove_price_tag_product` (drops it from the
      marketplaces without deactivating it for the POS). Gated behind
      `apply_deletes` because an `item_extra` can be a false positive from name
      drift ("Cake" vs "Cakes", "&" vs "and"): default is to *report* removals, not
      perform them, until the mappings are trusted.

    **Creates** are reported, not performed here — they run through
    `create_menu_item(target=foodics)`, which also records the mapping. Portal-direct
    (Karama/DSO) and option-price executors are later phases. `dry_run` (the default)
    resolves every call and returns exactly what it *would* do, mutating nothing.

    Precondition for a live run: MM `base_price` must already be the true selling
    price. The diff pushes MM→channel, so a stale MM price (e.g. cakes at 30 when
    Foodics/marketplaces are at 35) would be pushed down. Reconcile MM first.
    """
    _ensure_write_enabled()
    if target != TARGET_FOODICS:
        raise BadRequestError(
            f"apply_menu_push is Foodics-only for now; {target!r} portal-direct "
            "executor is a later phase (use plan_push to preview its ops)."
        )
    plan = await plan_push(db, target=target, branch_id=branch_id, kind=SNAPSHOT_MENU)
    from app.services.providers import foodics_provider as fp

    tag_id = fp.FOODICS_GRUBTECH_PRICE_TAG_ID
    price_updates: list[dict[str, Any]] = []
    removals: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for op in plan["operations"]:
        kind = op.get("kind")
        product_id = op.get("channel_external_id")
        mm_value = op.get("mm_value")
        if kind == K_ITEM_PRICE and product_id and mm_value is not None:
            record = {
                "entity": op["entity"],
                "foodics_product_id": product_id,
                "from": op.get("channel_value"),
                "to": mm_value,
            }
            if not dry_run:
                await fp.provider.set_price_tag_product_price(
                    tag_id, product_id, mm_value
                )
                record["applied"] = True
            price_updates.append(record)
        elif kind == K_ITEM_EXTRA and op.get("action") == ACTION_DELETE and product_id:
            record = {
                "entity": op["entity"],
                "foodics_product_id": product_id,
                "action": "remove_from_grubtech_price_tag",
            }
            if not dry_run and apply_deletes:
                await fp.provider.remove_price_tag_product(tag_id, product_id)
                record["applied"] = True
            else:
                record["reported_only"] = True
                record["reason"] = (
                    "pass apply_deletes=True to remove (guarded against name-drift "
                    "false positives)"
                )
            removals.append(record)
        elif kind in (K_ITEM_PRICE, K_ITEM_EXTRA) and not product_id:
            skipped.append(
                {**_op_summary(op), "reason": "no Foodics product id in last read"}
            )
        elif kind == K_ITEM_MISSING:
            skipped.append(
                {
                    **_op_summary(op),
                    "reason": "create via create_menu_item(target=foodics)",
                }
            )
        else:
            skipped.append(
                {**_op_summary(op), "reason": f"{kind} not auto-applied (later phase)"}
            )
    return {
        "dry_run": dry_run,
        "apply_deletes": apply_deletes,
        "target": target,
        "route": _route_for(target),
        "price_updates": price_updates,
        "removals": removals,
        "skipped": skipped,
        "note": (
            "Foodics apply. `price_updates` set the Grubtech price-tag price to MM's "
            "for each item_price_mismatch; `removals` drop item_extra products from "
            "the price tag (POS product untouched) — reported unless apply_deletes. "
            "Both cascade to all marketplaces. Creates/other kinds: see `skipped`."
            + ("" if dry_run else " Live run: writes were sent.")
        ),
    }


def _op_summary(op: dict[str, Any]) -> dict[str, Any]:
    """The reportable fields of a skipped op (drops internal keys)."""
    return {
        "entity": op.get("entity"),
        "kind": op.get("kind"),
        "action": op.get("action"),
    }


def _build_menu_ops(
    deltas: list[dict[str, Any]], actual: NormalizedMenu
) -> list[dict[str, Any]]:
    """Turn diff deltas into concrete write ops, resolving each channel id off the
    last read (the snapshot's normalised menu) — pure, so it is unit-testable and
    the writer just executes it."""
    # name → channel external_id, from what we actually read.
    ext_by_name: dict[str, str | None] = {}
    for cat in actual.categories:
        for item in cat.items:
            ext_by_name[_norm(item.name)] = item.external_id
    ops: list[dict[str, Any]] = []
    for d in deltas:
        op = {
            "action": d["action"],
            "kind": d["kind"],
            "entity": d["entity"],
            "channel_external_id": ext_by_name.get(_norm(d["entity"])),
            "mm_value": d.get("mm_value"),
            "channel_value": d.get("channel_value"),
        }
        ops.append(op)
    return ops


def _norm(name: str | None) -> str:
    return " ".join((name or "").strip().lower().replace("&", " and ").split())


def _route_for(target: str) -> str:
    """Where a write for this target lands (audit §2c)."""
    if target == TARGET_FOODICS:
        return "foodics_grubtech_group_and_price_tag"
    return "channel_portal"


# ── Create a menu item (the Foodics master path) ──────────────────────────────
#
# Creating an aggregator item for the two integrated branches is one Foodics
# create — a product placed in its Grubtech category subgroup and given the
# Grubtech price-tag price — which Foodics then pushes to every marketplace. So
# the create target is Foodics, not each portal; the marketplaces pick the item
# up on their next menu read, and `resolve_menu` records the name→product mapping
# for each channel automatically (no per-channel create). The mapping for Foodics
# itself is stored inline here from the create response. Non-Foodics outlets
# (Al Karama, Silicon Oasis) use direct portal create for careem/noon/talabat
# (`branch_id` required). keeta/deliveroo need the headed worker.


#: Where a create for each target actually happens. Foodics is the master for the
#: two integrated branches (one create → every marketplace) once `foodics_branch_map`
#: is seeded. Careem, Noon, and Talabat portal create are httpx — used for
#: Karama + DSO (needs `branch_id`). Talabat's nested per-category products POST
#: is 405; the Add Product drawer POSTs `/vendors/{v}/catalogs/products`. Keeta
#: and Deliveroo have no server-callable menu API (H5guard / separate login), so
#: their create needs the headed worker.
_DIRECT_CREATE_CHANNELS = ("careem", "noon", "talabat")
_CREATE_NEEDS_WORKER = ("keeta", "deliveroo")


#: A Talabat create returns only an async `{commandId}`, no item id to map. A
#: provisional row is stamped with this `external_ref` prefix so the create is not
#: invisible until the next menu read AND a second create is caught as a duplicate;
#: the real id-keyed row replaces it on the next read + resolve.
_PENDING_CREATE_PREFIX = "pending-command:"


async def _already_created_on(
    db: AsyncSession, *, system: str, product_id: Any
) -> ExternalItemMap | None:
    """An existing map that means this product is already on `system` — an approved
    product mapping (created here, or the product already exists on the channel) or a
    provisional Talabat create still awaiting its id. A bare unapproved *proposal*
    from a menu read does not count: nothing was created for it (F-AGG-14)."""
    return (
        (
            await db.execute(
                select(ExternalItemMap).where(
                    ExternalItemMap.system == system,
                    ExternalItemMap.product_id == product_id,
                    ExternalItemMap.mm_kind == catalog_mapping.KIND_PRODUCT,
                    or_(
                        ExternalItemMap.approved.is_(True),
                        ExternalItemMap.external_ref.like(f"{_PENDING_CREATE_PREFIX}%"),
                    ),
                )
            )
        )
        .scalars()
        .first()
    )


async def create_menu_item(
    db: AsyncSession,
    *,
    product_id: Any,
    target: str = TARGET_FOODICS,
    branch_id: Any = None,
    dry_run: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Create one MM product on a target. Hard-gated by `CATALOG_SYNC_ENABLED`.

    `target=foodics` (default) is the master path for the two integrated branches —
    one Foodics create places the product in its Grubtech subgroup at price parity,
    and Foodics pushes it to every marketplace. Requires the Phase-0
    `foodics_branch_map` seed so `integrated_branches()` is non-empty. `target=careem`
    / `target=noon` / `target=talabat` create directly on a non-Foodics outlet
    (Karama/DSO — needs `branch_id`). Talabat uses the Add Product drawer POST
    (`/vendors/{v}/catalogs/products`); the nested per-category products URL is
    GET-only (405). `dry_run` (the default) resolves everything and returns the
    exact create it *would* POST, mutating nothing.
    """
    _ensure_write_enabled()
    product = (
        await db.execute(
            select(Product)
            .where(Product.id == product_id)
            .options(selectinload(Product.category))
        )
    ).scalar_one_or_none()
    if product is None:
        raise BadRequestError(f"Product {product_id} not found")

    # Idempotency: a real create (`dry_run=False`) refuses when this product is
    # already on the target — an approved map (created here before, or an exact
    # menu-read match meaning it already exists on the channel) or a pending Talabat
    # create. Without it a double-click created the product twice on Foodics and
    # cascaded the duplicate to every marketplace (F-AGG-14). `force` overrides for a
    # deliberate re-create. Dry runs still resolve and return the plan.
    if not dry_run and not force:
        existing = await _already_created_on(db, system=target, product_id=product.id)
        if existing is not None:
            raise ConflictError(
                f"{product.name!r} is already on {target} "
                f"(mapped as {existing.external_ref!r}); pass force=true to create "
                f"it again."
            )

    if target in _CREATE_NEEDS_WORKER:
        raise BadRequestError(
            f"{target} has no server-callable menu API (H5guard / separate login) — "
            f"its create runs through the headed worker, not here."
        )

    # The category an item lands in on EVERY target is its integrator menu grouping
    # — the L1 group it hangs under in the integrator tree — not its website
    # `product.category`. The two usually agree, but the integrator tree is the
    # authoritative "what the marketplaces show" mapping (its `reference` is also
    # the Foodics subgroup id), so both the Foodics create and the portal creates
    # resolve their category from it. A product not in the integrator menu has no
    # marketplace home, so every create refuses it the same way.
    l1 = await menu_group_service.integrator_l1_group_for_product(db, product.id)
    if l1 is None:
        raise BadRequestError(
            f"Product {product.name!r} is not in the integrator menu — add it to a "
            f"category in the integrator menu before syncing."
        )
    cat_name = l1.name
    subgroup_id = l1.reference

    if target in _DIRECT_CREATE_CHANNELS:
        if target == "careem":
            return await _create_on_careem(db, product, branch_id, dry_run, cat_name)
        if target == "talabat":
            return await _create_on_talabat(db, product, branch_id, dry_run, cat_name)
        return await _create_on_noon(
            db, product, dry_run, category_name=cat_name, branch_id=branch_id
        )
    if target != TARGET_FOODICS:
        raise BadRequestError(f"Unknown create target {target!r}")

    from app.services.providers import foodics_provider as fp

    # The Foodics product carries the counter price (POS parity); the Grubtech
    # price tag — what the marketplaces read — carries the marketplace price.
    price = product.base_price
    agg_price = aggregator_pricing.product_price(product)
    if price is None or agg_price is None:
        raise BadRequestError(
            f"Product {product.name!r} has no base price; set one before syncing."
        )
    if subgroup_id is None:
        raise BadRequestError(
            f"Integrator category {cat_name!r} has no Grubtech subgroup id "
            f"(set its reference to the Foodics subgroup), so {product.name!r} "
            f"has nowhere to land — add the subgroup in Foodics first."
        )

    i18n = _product_i18n(product)
    plan = {
        "target": TARGET_FOODICS,
        "route": _route_for(TARGET_FOODICS),
        "product": {"id": str(product.id), "name": product.name, "sku": product.sku},
        "foodics_create": {
            "name": product.name,
            "name_localized": i18n["name_ar"],
            "description": i18n["description"],
            "description_localized": i18n["description_ar"],
            "image": i18n["image_url"],
            "price": str(price),
            "aggregator_price": str(agg_price),
            "category": cat_name,
            "grubtech_subgroup_id": subgroup_id,
            "price_tag_id": fp.FOODICS_GRUBTECH_PRICE_TAG_ID,
        },
    }
    if dry_run:
        plan["dry_run"] = True
        plan["note"] = (
            "Dry run — nothing created. This is the exact Foodics product create "
            "(product + name/description EN+AR + image URL + Grubtech subgroup "
            "membership + price-tag price at parity) that CATALOG_SYNC_ENABLED with "
            "dry_run=False would POST. Marketplaces sync from Foodics; their "
            "mappings record on the next menu read."
        )
        return plan

    foodics_category_id = await fp.provider.category_id_by_name(cat_name)
    if foodics_category_id is None:
        raise BadRequestError(
            f"No Foodics menu category named {cat_name!r} — create it in Foodics "
            f"first (a product needs a category_id)."
        )
    created = await fp.provider.create_product(
        name=product.name,
        price=price,
        category_id=foodics_category_id,
        name_localized=i18n["name_ar"],
        description=i18n["description"],
        description_localized=i18n["description_ar"],
        image=i18n["image_url"],
        sku=product.sku,
        subgroup_id=subgroup_id,
        aggregator_price=agg_price,
    )
    foodics_id = (created or {}).get("data", {}).get("id") or (created or {}).get("id")
    # Attach the Grubtech price tag as a SEPARATE POST — the product create's inline
    # `price_tags` does not create the pivot (verified live 2026-09-15: a created
    # product came back with empty `price_tags`), and without the tag Foodics has no
    # aggregator price to propagate to the marketplaces. `/price_tags/{tag}/products/
    # {id}` upserts the pivot; this is the same route that adds any product to the
    # tag. Without it the item sits in the Grubtech subgroup but never reaches the
    # marketplaces for the two integrated branches.
    price_tag_attached = False
    if foodics_id:
        try:
            await fp.provider.set_price_tag_product_price(
                fp.FOODICS_GRUBTECH_PRICE_TAG_ID, str(foodics_id), float(agg_price)
            )
            price_tag_attached = True
        except Exception as exc:  # noqa: BLE001 — surfaced in the plan, not fatal
            logger.warning(
                "foodics price-tag attach failed for %s: %s", foodics_id, exc
            )
        await catalog_mapping._upsert(  # noqa: SLF001 — one recorder, reused
            db,
            system=TARGET_FOODICS,
            external_ref=str(foodics_id),
            external_name=product.name,
            mm_kind=catalog_mapping.KIND_PRODUCT,
            product_id=product.id,
            approve=True,
        )
    plan["dry_run"] = False
    plan["foodics_id"] = foodics_id
    plan["price_tag_attached"] = price_tag_attached
    if foodics_id:
        # A sized item's price lives on its options, which the product create
        # cannot carry; and a category limited to some branches must be inactive
        # at the others. Both are the same parity step the update path runs.
        plan["modifiers"] = await _foodics_copy_modifiers(db, product, str(foodics_id))
        plan["parity"] = await _foodics_marketplace_parity(
            db, product, str(foodics_id), subgroup_id=subgroup_id, category=l1
        )
    plan["note"] = (
        "Created in Foodics and mapped. The marketplaces sync from Foodics; their "
        "external_item_map rows record on the next menu read + resolve."
    )
    return plan


async def _product_with_options(db: AsyncSession, product_id: Any) -> Product:
    return (
        await db.execute(
            select(Product)
            .where(Product.id == product_id)
            .options(
                selectinload(Product.product_modifiers)
                .selectinload(ProductModifier.modifier)
                .selectinload(Modifier.options)
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _foodics_marketplace_parity(
    db: AsyncSession,
    product: Product,
    foodics_id: str,
    *,
    subgroup_id: str | None,
    category: MenuGroup | None = None,
) -> dict[str, Any]:
    """Bring one Foodics product to what MM's integrator menu says about it.

    Foodics feeds the marketplaces of the two integrated branches through four
    things, and this sets all four from MM, idempotently:

    * **price tag, product** — the Grubtech price-tag pivot carries the product's
      marketplace price (`aggregator_pricing.product_price`);
    * **price tag, options** — each option's pivot carries its marketplace price.
      A sized item (every coffee) is priced entirely by its options, so without
      this its marketplace price is whatever Foodics last had;
    * **subgroup** — the product sits in its integrator category's Grubtech
      subgroup, and that subgroup in the Grubtech group, or it reaches no
      marketplace;
    * **branch activity** — the product is active at each Foodics branch its
      category is sold at and inactive at the rest, which is what keeps a
      Barsha-only category off Sharjah's API stores.

    Each step is isolated: one failing is reported and the rest still run.
    """
    from app.models.aggregator import FoodicsBranchMap
    from app.services.providers import foodics_provider as fp

    product = await _product_with_options(db, product.id)
    out: dict[str, Any] = {}

    async def step(name: str, coro) -> None:
        try:
            out[name] = await coro
        except Exception as exc:  # noqa: BLE001 — one step must not stop the rest
            logger.warning("foodics parity %s for %s: %s", name, product.sku, exc)
            out[name] = {"error": str(exc)[:300]}

    agg = aggregator_pricing.product_price(product)

    async def _product_tag() -> str:
        await fp.provider.set_price_tag_product_price(
            fp.FOODICS_GRUBTECH_PRICE_TAG_ID, foodics_id, float(agg or 0)
        )
        return str(agg)

    async def _live_options() -> dict[Any, Any]:
        """The Foodics product's options, keyed both by SKU and by (modifier
        reference, option name). The two catalogues share SKUs almost
        everywhere, but not quite: Iced Spanish Latte's Large is FM0225 in MM
        and FM0220 in Foodics. Falling back to the modifier + name finds the
        same option instead of creating a second "Large"."""
        live = await fp.provider.get_product(foodics_id) or {}
        index: dict[Any, Any] = {}
        for m in live.get("modifiers") or []:
            for o in m.get("options") or []:
                if o.get("sku"):
                    index[str(o["sku"])] = o
                index[(m.get("reference"), _norm(o.get("name")))] = o
        return index

    def _match(index: dict[Any, Any], pm: Any, option: Any) -> Any:
        return index.get(option.sku) or index.get(
            (pm.modifier.reference, _norm(option.name))
        )

    async def _option_tags() -> dict[str, Any]:
        index = await _live_options()
        done: dict[str, Any] = {}
        missing = [
            o
            for pm in portal_options.marketplace_links(product.product_modifiers)
            for o in pm.modifier.options
            if o.is_active and _match(index, pm, o) is None
        ]
        if missing:
            # The Foodics product is missing options MM sells it with (created
            # before modifiers were copied, or edited by hand) — give it them, so
            # the price below has something to land on.
            done["copied"] = await _foodics_copy_modifiers(db, product, foodics_id)
            index = await _live_options()
        for pm in portal_options.marketplace_links(product.product_modifiers):
            for option in pm.modifier.options:
                if not option.is_active:
                    continue
                remote = _match(index, pm, option)
                if remote is None:
                    done[option.sku] = "not on the Foodics product"
                    continue
                price = aggregator_pricing.option_price(option)
                await fp.provider.set_price_tag_modifier_option_price(
                    fp.FOODICS_GRUBTECH_PRICE_TAG_ID, str(remote["id"]), float(price)
                )
                # Record Foodics option id → MM option. GrubOps order lines carry
                # the Foodics id as `externalId`; an option created in MM first
                # gets a Foodics-minted id, and this row is how its sales map.
                await catalog_mapping._upsert(  # noqa: SLF001 — one recorder
                    db,
                    system=TARGET_FOODICS,
                    external_ref=str(remote["id"]),
                    external_name=option.name,
                    mm_kind=catalog_mapping.KIND_OPTION,
                    modifier_option_id=option.id,
                    approve=True,
                )
                done[option.sku] = str(price)
        return done

    async def _subgroup() -> str:
        if not subgroup_id:
            return "no integrator subgroup"
        if category is not None:
            # The subgroup's name is the marketplace category name; an MM rename
            # of the integrator category (Cold Coffee → Iced Coffee) lands here.
            await fp.provider.ensure_group_name(
                subgroup_id,
                category.name,
                category.name_localized or _ar(category, "name"),
            )
        await fp.provider.ensure_grubtech_subgroup(subgroup_id)
        await fp.provider.ensure_product_in_group(foodics_id, subgroup_id)
        # A category MOVE in MM (Cookies → Christmas) must also take the product
        # out of its old Grubtech subgroup, or it sits in both categories on every
        # Foodics-fed marketplace. Only after the add above succeeded (a failed
        # add raises first, so the item is never left in no category), and only
        # subgroups that are (a) live children of the Grubtech group and (b) the
        # reference of an MM integrator category that does NOT hold the product.
        # Subgroups MM does not manage ("New In") and every non-Grubtech Foodics
        # group are never touched — nor is the Foodics *category*, which is the
        # Foodics POS layout, not the marketplace one.
        managed, holding = await _integrator_subgroup_refs(db, product.id)
        stale = managed - holding - {subgroup_id}
        if stale:
            stale &= set(await fp.provider._grubtech_subgroup_ids())  # noqa: SLF001
        if stale:
            removed = await fp.provider.remove_product_from_groups(
                foodics_id, sorted(stale)
            )
            if removed:
                out["subgroup_removed"] = removed
        return subgroup_id

    async def _branches() -> dict[str, bool]:
        scope = await menu_group_service.marketplace_scope_for_product(db, product.id)
        maps = (
            (
                await db.execute(
                    select(FoodicsBranchMap).where(FoodicsBranchMap.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )
        done: dict[str, bool] = {}
        for m in maps:
            active = menu_group_service.sold_at(scope, m.branch_id)
            await fp.provider.set_product_branch_active(
                foodics_id, str(m.foodics_branch_id), active
            )
            done[str(m.branch_id)] = active
        return done

    await step("price_tag_product", _product_tag())
    await step("price_tag_options", _option_tags())
    await step("subgroup", _subgroup())
    await step("branches", _branches())
    return out


async def _integrator_subgroup_refs(
    db: AsyncSession, product_id: Any
) -> tuple[set[str], set[str]]:
    """The Grubtech subgroup ids MM manages, and the ones that should hold this
    product.

    *Managed* is the `reference` of every (non-deleted) L1 category of the
    integrator menu — active or not, so a product moved out of a category that
    was later switched off still leaves it. *Holding* is the references of the
    active L1 categories the product is in (normally one). The difference is the
    subgroups a category move must take the product out of."""
    root = await menu_group_service.integrator_root(db)
    if root is None:
        return set(), set()
    rows = (
        await db.execute(
            select(
                MenuGroup.reference, MenuGroup.is_active, MenuGroupProduct.product_id
            )
            .outerjoin(
                MenuGroupProduct,
                (MenuGroupProduct.group_id == MenuGroup.id)
                & (MenuGroupProduct.product_id == product_id),
            )
            .where(
                MenuGroup.parent_id == root.id,
                MenuGroup.deleted_at.is_(None),
                MenuGroup.reference.isnot(None),
            )
        )
    ).all()
    managed = {str(ref) for ref, _active, _pid in rows if ref}
    holding = {str(ref) for ref, active, pid in rows if ref and active and pid}
    return managed, holding


async def _foodics_copy_modifiers(
    db: AsyncSession, product: Product, foodics_id: str
) -> dict[str, Any]:
    """Give a just-created Foodics product the modifiers MM sells it with.

    The product create carries no modifiers, and a sized item has nothing to
    sell without them. Reuses a Foodics modifier with the same `reference` and
    options with the same SKU (MM's catalogue came from Foodics, so most exist);
    creates what is missing at the counter price. Marketplace prices are set
    afterwards on the price tag by `_foodics_marketplace_parity`.
    """
    # Reload with modifiers through the caller's AsyncSession — a caller may
    # hold the product without them, and an async lazy load raises. (Not
    # `object_session()`: that is the sync Session under the async one, and
    # executing on it is a MissingGreenlet.)
    from app.services.providers import foodics_provider as fp

    product = await _product_with_options(db, product.id)
    return await fp.provider.copy_modifiers_to_product(
        foodics_id,
        [
            {
                "reference": pm.modifier.reference,
                "name": pm.modifier.name,
                "name_localized": _ar(pm.modifier, "name") or pm.modifier.name,
                "minimum_options": pm.minimum_options,
                "maximum_options": pm.maximum_options,
                "free_options": pm.free_options,
                "unique_options": pm.unique_options,
                "index": pm.display_order,
                "options": [
                    {
                        "sku": o.sku,
                        "name": o.name,
                        "name_localized": _ar(o, "name") or o.name,
                        "price": float(o.price or 0),
                        "index": o.display_order,
                    }
                    for o in sorted(pm.modifier.options, key=lambda x: x.display_order)
                    if o.is_active
                ],
            }
            for pm in sorted(
                portal_options.marketplace_links(product.product_modifiers),
                key=lambda x: x.display_order,
            )
        ],
    )


async def _adopt_foodics_by_sku(
    db: AsyncSession, *, product_id: Any, foodics: dict[str, Any]
) -> str:
    """Map a product that already exists in Foodics instead of creating it twice.

    Most of MM's catalogue was imported from Foodics, so an item reaching the
    integrator menu for the first time usually already has a Foodics product
    with the same SKU — and creating another would put a duplicate on every
    marketplace. `foodics` is the live product `find_product_by_sku` returned;
    this records it as the approved mapping and returns its id.
    """
    await catalog_mapping._upsert(  # noqa: SLF001 — one recorder, reused
        db,
        system=TARGET_FOODICS,
        external_ref=str(foodics["id"]),
        external_name=foodics.get("name"),
        mm_kind=catalog_mapping.KIND_PRODUCT,
        product_id=product_id,
        approve=True,
        method=METHOD_EXACT,
    )
    return str(foodics["id"])


async def _foodics_ref_for(db: AsyncSession, product_id: Any) -> str | None:
    """The Foodics product UUID mapped to an MM product (the create stores it as the
    `foodics` external_ref). Prefers a real UUID over the name-based row."""
    from app.models.external_item_map import KIND_PRODUCT, ExternalItemMap

    rows = (
        (
            await db.execute(
                select(ExternalItemMap.external_ref).where(
                    ExternalItemMap.system == TARGET_FOODICS,
                    ExternalItemMap.product_id == product_id,
                    ExternalItemMap.mm_kind == KIND_PRODUCT,
                )
            )
        )
        .scalars()
        .all()
    )
    for ref in rows:
        if ref and len(ref) == 36 and ref.count("-") == 4:
            return ref
    return rows[0] if rows else None


async def _careem_numeric_ref_for(db: AsyncSession, product_id: Any) -> str | None:
    from app.models.external_item_map import KIND_PRODUCT, ExternalItemMap

    rows = (
        (
            await db.execute(
                select(ExternalItemMap.external_ref).where(
                    ExternalItemMap.system == "careem",
                    ExternalItemMap.product_id == product_id,
                    ExternalItemMap.mm_kind == KIND_PRODUCT,
                )
            )
        )
        .scalars()
        .all()
    )
    return next((r for r in rows if r and r.isdigit()), None)


async def _deliveroo_branch_drn(db: AsyncSession) -> str | None:
    """The deliveroo `branch_drn` for the non-Foodics (DSO) outlet, if stored.

    The self-serve draft is scoped by an org-level DRN and served to a branch DRN,
    which is distinct from the numeric branchId. We store what we have in
    `aggregator_branch_map.channel_ref`; when it is absent (or not the DRN),
    `selfserve_draft_for_branch` falls back to the org's sole self-serve draft —
    the MM-managed DSO menu, since Barsha/Sharjah are Foodics-fed rather than
    self-serve. Best-effort by design; never the single point of failure.
    """
    from app.models.aggregator import AggregatorBranchMap

    # `Branch.has_foodics` is a Python property over the foodics_map relationship, not
    # a column, so it cannot go in a select() — load the Branch objects (with the map
    # eager-loaded) and read it in Python.
    rows = (
        await db.execute(
            select(AggregatorBranchMap.channel_ref, Branch)
            .join(Branch, Branch.id == AggregatorBranchMap.branch_id)
            .where(
                AggregatorBranchMap.channel == "deliveroo",
                AggregatorBranchMap.is_active.is_(True),
            )
            .options(selectinload(Branch.foodics_map))
        )
    ).all()
    # A DRN is a UUID; prefer a non-Foodics branch's ref that looks like one.
    for ref, branch in rows:
        if not branch.has_foodics and ref and len(ref) == 36 and ref.count("-") == 4:
            return ref
    return None


async def _integrator_l1_name(db: AsyncSession, product_id: Any) -> str | None:
    """The marketplace category name — the product's integrator L1 group."""
    l1 = await menu_group_service.integrator_l1_group_for_product(db, product_id)
    return l1.name if l1 is not None else None


def _noon_category_move(
    details: dict[str, Any], item: dict[str, Any], category_name: str | None
) -> dict[str, Any] | None:
    """Pure: where a noon item must move so its category is MM's, or None.

    None when the item is already in the category named `category_name` (or MM
    names none). A category missing from the menu is reported with no
    `to_code` — the item is left where it is rather than guessed elsewhere;
    the category has to be created on the noon portal first."""
    if not category_name:
        return None
    cats = (details.get("data") or {}).get("categories") or []
    want = next(
        (c for c in cats if _norm(c.get("nameEn")) == _norm(category_name)), None
    )
    current = str(item.get("categoryCode") or "") or None
    if want is not None and str(want.get("categoryCode")) == current:
        return None
    if want is None:
        # Already where MM says? A name match on the current category settles it.
        cur = next((c for c in cats if str(c.get("categoryCode")) == current), None)
        if cur is not None and _norm(cur.get("nameEn")) == _norm(category_name):
            return None
        return {
            "from_code": current,
            "to_code": None,
            "warning": f"no noon category named {category_name!r} — create it on "
            f"the noon portal, then re-sync",
        }
    return {
        "from_code": current,
        "to_code": str(want.get("categoryCode")),
        "to": category_name,
    }


async def enrich_existing_item(
    db: AsyncSession, *, product_id: Any, target: str, dry_run: bool = True
) -> dict[str, Any]:
    """Add the full bilingual card + image to an item that already exists on a
    target — the enrich counterpart to `create_menu_item`, for products created
    before enrichment (or whose create couldn't carry every field). Resolves the
    live external id from `external_item_map` / a menu read, then patches name(_ar),
    description(en/ar) and (where the platform hosts images) the image. Best-effort
    and idempotent. Foodics image = console only; noon image = console only.
    """
    _ensure_write_enabled()
    product = (
        await db.execute(
            select(Product)
            .where(Product.id == product_id)
            .options(selectinload(Product.category))
        )
    ).scalar_one_or_none()
    if product is None:
        raise BadRequestError(f"Product {product_id} not found")
    i18n = _product_i18n(product)
    out: dict[str, Any] = {"target": target, "product": product.name, "fields": {}}

    if target == TARGET_FOODICS:
        ref = await _foodics_ref_for(db, product_id)
        out["foodics_id"] = ref
        if ref is None:
            raise BadRequestError(f"{product.name!r} has no foodics mapping to enrich.")
        if dry_run:
            out["would_set"] = {
                "name_localized": i18n["name_ar"],
                "description": i18n["description"],
                "description_localized": i18n["description_ar"],
            }
            out["note"] = "Dry run — foodics update_product (name_ar + desc EN/AR)."
            return out
        from app.services.providers import foodics_provider as fp

        price = product.base_price
        await fp.provider.update_product(
            ref,
            name_localized=i18n["name_ar"],
            description=i18n["description"],
            description_localized=i18n["description_ar"],
            image=i18n["image_url"],
            price=price,
        )
        # The Foodics product keeps the counter price; the Grubtech price-tag
        # pivots (product + options) carry the marketplace price, the subgroup
        # membership and per-branch activity carry where it is sold. One step,
        # shared with the create path.
        l1 = await menu_group_service.integrator_l1_group_for_product(db, product.id)
        out["parity"] = await _foodics_marketplace_parity(
            db,
            product,
            str(ref),
            subgroup_id=l1.reference if l1 else None,
            category=l1,
        )
        out["fields"] = {
            "name_ar": "ok",
            "description": "ok",
            "image": "ok",
            "price": "ok",
        }
        out["note"] = (
            "Foodics enriched (name_ar + desc EN/AR + image) and the Grubtech price "
            "tag, subgroup and branch activity brought to MM's marketplace menu."
        )
        return out

    if target == "careem":
        ref = await _careem_numeric_ref_for(db, product_id)
        out["careem_id"] = ref
        if ref is None:
            raise BadRequestError(f"{product.name!r} has no careem mapping to enrich.")
        # careem items are per-outlet; enrich on the non-Foodics careem outlet (DSO).
        branch = next(
            (
                b
                for b in (
                    (await db.execute(select(Branch).where(Branch.is_active.is_(True))))
                    .scalars()
                    .all()
                )
                if not b.has_foodics and "careem" in b.aggregators
            ),
            None,
        )
        if branch is None:
            raise BadRequestError("no non-Foodics careem outlet to enrich on.")
        if dry_run:
            out["outlet"] = branch.name
            out["note"] = "Dry run — careem update_product + image upload."
            return out
        from app.services.aggregators import session_store
        from app.services.aggregators.menu_readers import _careem_ids
        from app.services.providers import careem_provider as cp

        # Careem cannot re-categorise a product (a PUT of `categories` is a 400
        # "categories can not be updated"), so a category move in MM is a
        # re-create in the new category — which also pushes text, image, price
        # and sizes — and the old item retired. Nothing more to enrich after it.
        move = await _careem_category_move(db, product, branch.id, ref)
        if move is not None:
            out["category_move"] = move
            if move.get("careem_id"):
                out["careem_id"] = move["careem_id"]
                out["fields"] = {"action": "moved"}
                out["note"] = (
                    "Careem item re-created in its new category (name/desc/image/"
                    "sizes) and the old item deleted + unmapped."
                )
                return out
        company, brand, outlet = await _careem_ids(db, branch.id)
        session = await session_store.load(db, "careem")
        await cp.provider.update_product(
            session,
            company,
            brand,
            outlet,
            ref,
            name=product.name,
            name_ar=i18n["name_ar"],
            description=i18n["description"],
            description_ar=i18n["description_ar"],
            price=aggregator_pricing.product_price(product),
        )
        out["fields"]["text"] = "ok"
        out["fields"]["price"] = "ok"
        if i18n["image_url"]:
            fetched = await _fetch_image_bytes(i18n["image_url"])
            if fetched is not None:
                image_bytes, ctype = fetched
                ext = "png" if "png" in ctype else "jpg"
                await cp.provider.set_product_image(
                    session,
                    company,
                    brand,
                    outlet,
                    ref,
                    image_bytes=image_bytes,
                    filename=f"{(product.sku or 'item').lower()}.{ext}",
                    content_type=ctype,
                )
                out["fields"]["image"] = "ok"
        out["note"] = "Careem enriched (name/desc EN+AR + image)."
        return out

    if target == "noon":
        from app.services.aggregators import session_store
        from app.services.providers import noon_provider as np

        session = await session_store.load(db, "noon")
        if session is None:
            raise BadRequestError("no noon session")
        menus = await np.provider.list_menus(session)
        rows = (menus.get("data") if isinstance(menus, dict) else menus) or []
        mm_menus = [
            m for m in rows if not str(m.get("menuName", "")).startswith("Ext.")
        ]
        if not (mm_menus or rows):
            raise BadRequestError("noon returned no menu.")
        menu_code = (mm_menus or rows)[0]["menuCode"]
        details = await np.provider.get_menu_details(session, menu_code)
        item = next(
            (
                it
                for it in ((details.get("data") or {}).get("items") or [])
                if _norm(it.get("nameEn")) == _norm(product.name)
            ),
            None,
        )
        out["noon_item_code"] = item.get("itemCode") if item else None
        if item is None:
            raise BadRequestError(f"{product.name!r} not found on the noon menu.")
        # The item's category follows the integrator L1 group: a product moved in
        # MM (Cookies → Christmas) carries the new `categoryCode` on the same
        # item/edit, resolved by the group's name on this (MM-managed) menu.
        category_move = _noon_category_move(
            details, item, await _integrator_l1_name(db, product.id)
        )
        if category_move:
            out["category_move"] = category_move
        if dry_run:
            out["note"] = "Dry run — noon item/edit (name_ar + desc EN/AR)."
            return out
        # noon's `image` does NOT take a foreign URL — the field accepts the string
        # but noon renders it corrupt (confirmed live 2026-09-15). The picture must
        # be uploaded to noon's own storage first: `upload_menu_item_image` asks the
        # RMS gateway for a GCS signed PUT URL, PUTs the bytes, and returns the
        # stored path to set as `image`. Best-effort — a failed upload leaves the
        # image unset (corrupt is worse than none) but never blocks name/desc/price.
        noon_image_path: str | None = None
        image_status = "skipped (no product image)"
        if i18n["image_url"]:
            fetched = await _fetch_image_bytes(i18n["image_url"])
            if fetched is None:
                image_status = "skipped (image fetch failed)"
            else:
                image_bytes, ctype = fetched
                ext = (ctype.split("/", 1)[-1] or "png").split(";")[0]
                try:
                    noon_image_path = await np.provider.upload_menu_item_image(
                        session,
                        menu_code=menu_code,
                        image_bytes=image_bytes,
                        filename=f"{product.sku or _norm(product.name)}.{ext}",
                        content_type=ctype,
                    )
                    image_status = "uploaded"
                except Exception as exc:  # noqa: BLE001 — image is best-effort
                    logger.warning(
                        "noon image upload failed for %s: %s", product.id, exc
                    )
                    image_status = f"skipped (upload failed: {str(exc)[:80]})"
        # Stage only: noon refuses to auto-publish name/description changes
        # ("item changes are not approved for auto publish"), so the edit lands on
        # the draft menu and a human approves it in the noon console. Publishing
        # here would just 400.
        await np.provider.update_menu_item(
            session,
            menu_code=menu_code,
            item=item,
            name_ar=i18n["name_ar"],
            description=i18n["description"],
            description_ar=i18n["description_ar"],
            price=aggregator_pricing.product_price(product),
            image=noon_image_path,
            category_code=(category_move or {}).get("to_code"),
            publish=False,
        )
        out["fields"] = {
            "name_ar": "staged",
            "description": "staged",
            "price": "staged",
            "image": image_status,
        }
        if category_move and category_move.get("to_code"):
            out["fields"]["category"] = "staged (moved)"
        out["note"] = (
            "Noon name/desc/price/image staged on the draft menu — approve in the "
            "noon console (noon won't auto-publish these)."
        )
        return out

    if target == "deliveroo":
        from app.services.aggregators import portal_options, session_store
        from app.services.providers import deliveroo_provider as dp

        session = await session_store.load(db, "deliveroo")
        if session is None:
            raise BadRequestError("no deliveroo session")
        # prepare_session refreshes the short-lived Partner Hub JWT (it expires ~hourly,
        # and a stale token 401s every self-serve call) and augments the session with
        # org_id / org_drn_id from the account extras — bare load() does neither.
        session = await dp.provider.prepare_session(db, session)
        if session is None:
            raise BadRequestError("deliveroo session could not be prepared")
        # The MM-managed DSO menu is the only self-serve draft (Barsha/Sharjah are
        # Foodics-fed, not self-serve), so the branch_drn is best-effort — the
        # single-draft fallback in `selfserve_draft_for_branch` resolves it either
        # way. `channel_ref` carries a deliveroo branch id where one is stored.
        branch_drn = await _deliveroo_branch_drn(db)
        draft = await dp.provider.selfserve_draft_for_branch(session, branch_drn)
        if draft is None:
            raise BadRequestError("no deliveroo self-serve draft to enrich on.")
        out["draft_id"] = draft.get("drn_id")
        if dry_run:
            out["note"] = (
                "Dry run — deliveroo self-serve upsert (name/desc EN+AR + price), "
                "staged on the draft (no publish)."
            )
            return out
        l1_group = await menu_group_service.integrator_l1_group_for_product(
            db, product.id
        )
        # The group's NAME — the object itself never matched a draft category, so
        # a created item landed in no category (fixed 2026-11-30).
        cat_name = l1_group.name if l1_group is not None else None
        # Image: upload the product photo to deliveroo's own CDN, then set the
        # returned cdn_url/s3key on the item. Deliveroo runs automated photo QA, so a
        # real photo is required — a rejected upload raises and we fall back to no
        # image (best-effort; never blocks text/price). `draft.get("drn_id")` is the
        # draft the upsert PATCHes.
        image_cdn_url: str | None = None
        image_s3key: str | None = None
        image_status = "skipped (no product image)"
        if i18n["image_url"]:
            fetched = await _fetch_image_bytes(i18n["image_url"])
            if fetched is None:
                image_status = "skipped (image fetch failed)"
            else:
                image_bytes, ctype = fetched
                ext = (ctype.split("/", 1)[-1] or "jpeg").split(";")[0]
                draft_id = str(draft.get("drn_id"))
                try:
                    up = await dp.provider.selfserve_upload_image(
                        session,
                        draft_id=draft_id,
                        image_bytes=image_bytes,
                        filename=f"{product.sku or _norm(product.name)}.{ext}",
                        content_type=ctype,
                    )
                    # A photo still under Deliveroo's automated review comes back
                    # "pending" (enhance then 400s "not in rejected state"). Waiting
                    # here would hold this DB transaction open past prod's
                    # idle-in-transaction limit (it killed the connection, live
                    # 2026-11-30), so a pending photo is reported and the sync is
                    # simply re-run once the review settles.
                    # Deliveroo's photo QA rejects some good photos (e.g. a non-white
                    # background). When it does, run its own "Enhance photo" AI on the
                    # uploaded s3 key to get an approved image — an image is only
                    # attachable once its status is approved.
                    if up.get("status") not in ("approved", "pending") and up.get(
                        "s3key"
                    ):
                        logger.info(
                            "deliveroo image rejected (%s) for %s; enhancing",
                            up.get("reject_reasons"),
                            product.id,
                        )
                        up = await dp.provider.selfserve_enhance_image(
                            session, draft_id=draft_id, image_s3_key=up["s3key"]
                        )
                    if up.get("status") == "pending":
                        image_status = "pending review (re-run to attach)"
                    elif up.get("status") == "approved" and up.get("cdn_url"):
                        image_cdn_url = up.get("cdn_url")
                        image_s3key = up.get("s3key")
                        image_status = "uploaded"
                    else:
                        image_status = f"skipped (not approved: {up.get('status')})"
                except Exception as exc:  # noqa: BLE001 — image is best-effort
                    logger.warning(
                        "deliveroo image upload failed for %s: %s", product.id, exc
                    )
                    image_status = f"skipped (upload failed: {str(exc)[:80]})"
        result = await dp.provider.selfserve_upsert_item(
            session,
            draft=draft,
            name_en=product.name,
            name_ar=i18n["name_ar"],
            description_en=i18n["description"],
            description_ar=i18n["description_ar"],
            price=aggregator_pricing.product_price(product),
            plu=product.sku,
            image_cdn_url=image_cdn_url,
            image_s3key=image_s3key,
            category_name=cat_name,
            category_name_ar=_ar(l1_group, "name") if l1_group is not None else None,
            publish=False,
            modifier_groups=portal_options.groups_to_json(
                await portal_options.portal_groups(
                    db,
                    product.id,
                    branch_id=await _non_foodics_branch_id(db, "deliveroo"),
                )
            ),
            new_item_price_minor=True,
        )
        result["image"] = image_status
        out["fields"] = result
        out["note"] = (
            "Deliveroo DSO item upserted on the self-serve draft (staged, NOT "
            "published — review + publish in the Menu Manager)."
        )
        if not result.get("sellable", True):
            # Every size is out at DSO: the item is kept off the draft's
            # categories rather than listed at AED 0; the next sync with a size
            # back in stock links it again.
            out["note"] = (
                "Deliveroo DSO item kept OFF the self-serve draft menu: "
                f"{result.get('unsellable_reason')}. Re-sync once a size is back "
                "in stock at DSO to list it again (staged, NOT published)."
            )
        return out

    if target == "talabat":
        branch = next(
            (
                b
                for b in (
                    (await db.execute(select(Branch).where(Branch.is_active.is_(True))))
                    .scalars()
                    .all()
                )
                if not b.has_foodics and "talabat" in b.aggregators
            ),
            None,
        )
        if branch is None:
            raise BadRequestError("no non-Foodics talabat outlet to enrich on.")
        if dry_run:
            out["outlet"] = branch.name
            out["note"] = "Dry run — talabat update_product (name/desc/price/image)."
            return out
        from app.services.aggregators import session_store
        from app.services.aggregators.menu_readers import _talabat_vendor
        from app.services.providers import talabat_provider as tp

        # Talabat's map is name-based (the create returns an async commandId, not an
        # id), so resolve the live product id by name from the vendor's catalog.
        vendor = await _talabat_vendor(db, branch.id)
        session = await session_store.load(db, "talabat")
        session = await tp.provider.prepare_session(db, session)
        catalogs = await tp.provider.list_catalogs(session, vendor)
        clist = (
            catalogs.get("catalogs") if isinstance(catalogs, dict) else catalogs
        ) or []
        talabat_id = None
        for cat in clist:
            cid = str(cat["id"])
            for c in cat.get("categories") or []:
                prods = await tp.provider.list_category_products(
                    session, vendor, cid, str(c.get("id"))
                )
                plist = (
                    prods
                    if isinstance(prods, list)
                    else (prods.get("products") or prods.get("data") or [])
                )
                match = next(
                    (p for p in plist if _norm(p.get("name")) == _norm(product.name)),
                    None,
                )
                if match:
                    talabat_id = str(match.get("id"))
                    break
            if talabat_id:
                break
        out["talabat_id"] = talabat_id
        if talabat_id is None:
            raise BadRequestError(f"{product.name!r} not found on the talabat menu.")
        await tp.provider.update_product(
            session,
            vendor,
            talabat_id,
            name=product.name,
            name_ar=i18n["name_ar"],
            description=i18n["description"],
            description_ar=i18n["description_ar"],
            price=aggregator_pricing.product_price(product),
            image_url=i18n["image_url"],
        )
        out["fields"] = {"text": "ok", "price": "ok", "image": "ok"}
        out["note"] = "Talabat enriched (name/desc EN+AR + price + image)."
        return out

    raise BadRequestError(f"enrich not supported for target {target!r}")


# ── The one entry point: sync a product to every integrator (create-or-update) ──

#: Systems the API can drive itself (httpx / Foodics console). keeta + deliveroo
#: are worker/manual (keeta = mtgsig worker, deliveroo = Menu Manager), handled out
#: of band; foodics propagates the product to their Barsha/Sharjah API stores.
_SERVER_SYSTEMS: tuple[str, ...] = (
    TARGET_FOODICS,
    "careem",
    "noon",
    "talabat",
    "deliveroo",
)


async def _is_mapped(db: AsyncSession, system: str, product_id: Any) -> bool:
    """True if an approved product mapping already exists for (system, product) —
    the create-vs-update decision."""
    from app.models.external_item_map import KIND_PRODUCT, ExternalItemMap

    row = (
        await db.execute(
            select(ExternalItemMap.id).where(
                ExternalItemMap.system == system,
                ExternalItemMap.product_id == product_id,
                ExternalItemMap.mm_kind == KIND_PRODUCT,
                ExternalItemMap.approved.is_(True),
            )
        )
    ).first()
    return row is not None


def _outlets_for(
    system: str, branches: list[Branch], scope: frozenset | None
) -> list[Branch]:
    """The outlets a write to `system` is for, given where the product is sold.

    Foodics is written once for its integrated branches (and drives their API
    stores); every other server system is written directly only for the
    **non-Foodics** outlets that trade on it. Either way, only outlets the
    product's integrator category is sold at count — a Barsha-only category
    has no Karama/DSO outlet, so nothing is created on those portals."""
    if system == TARGET_FOODICS:
        return [
            b
            for b in branches
            if b.has_foodics and menu_group_service.sold_at(scope, b.id)
        ]
    return [
        b
        for b in branches
        if not b.has_foodics
        and system in b.aggregators
        and menu_group_service.sold_at(scope, b.id)
    ]


async def sync_product(
    db: AsyncSession, *, product_id: Any, dry_run: bool = False
) -> dict[str, Any]:
    """Create-or-update one product on every integrator it belongs on — the single
    action behind both the admin "save product" (via the outbox) and a manual
    resync. Idempotent: for each server-callable system it UPDATES when a mapping
    exists (name EN/AR, description EN/AR, price, image) and CREATES otherwise.
    Foodics is the master — its create/update propagates to the Barsha/Sharjah API
    stores of every marketplace, so only the non-Foodics outlets (Karama/DSO) are
    driven per channel here. deliveroo (DSO) goes through the self-serve draft upsert
    (staged, not published); keeta (Karama/DSO) still needs the VM worker (mtgsig +
    Venus) and is reported, never silently dropped. Per-system isolated; gated by
    `CATALOG_SYNC_ENABLED`.

    A change of the product's integrator L1 group (its marketplace category) is a
    MOVE everywhere, not an add: Foodics takes it out of its old Grubtech subgroup
    (never touching the Foodics category, the POS layout); Careem re-creates it
    in the new category and deletes + unmaps the old item (its PUT cannot change
    categories); noon's item edit carries the new `categoryCode` (staged); the
    deliveroo draft unlinks it from the old category; keeta's handoff lists the
    worker's delete + re-create steps."""
    _ensure_write_enabled()
    product = (
        await db.execute(
            select(Product)
            .where(Product.id == product_id)
            .options(selectinload(Product.category))
        )
    ).scalar_one_or_none()
    if product is None:
        raise BadRequestError(f"Product {product_id} not found")
    l1 = await menu_group_service.integrator_l1_group_for_product(db, product.id)
    if l1 is None:
        return {"skipped": "product is not in the integrator menu"}

    scope = await menu_group_service.marketplace_scope_for_product(db, product.id)
    # Plain values, not ORM rows: each system below commits or rolls back, which
    # expires every loaded instance, and reading `has_foodics` off an expired
    # Branch would lazy-load under asyncio (MissingGreenlet) on the next system.
    branches = [
        SimpleNamespace(id=b.id, has_foodics=b.has_foodics, aggregators=b.aggregators)
        for b in (
            await db.execute(select(Branch).where(Branch.is_active.is_(True)))
        ).scalars()
    ]
    sku = product.sku

    results: dict[str, Any] = {}
    for system in _SERVER_SYSTEMS:
        outlets = _outlets_for(system, branches, scope)
        if not outlets and not (
            # A Foodics product already mapped still needs its branch activity
            # rewritten when its category stops being sold at every Foodics
            # branch; anywhere else, no outlet means nothing to write.
            system == TARGET_FOODICS and await _is_mapped(db, system, product_id)
        ):
            results[system] = {
                "skipped": "not sold at an outlet this system is written for"
            }
            continue
        try:
            if system == TARGET_FOODICS and not await _is_mapped(
                db, system, product_id
            ):
                # Already in Foodics under this SKU? Adopt it — a second create
                # would put a duplicate on every marketplace.
                from app.services.providers import foodics_provider as fp

                found = await fp.provider.find_product_by_sku(sku) if sku else None
                if found and dry_run:
                    results[system] = {
                        "would_adopt": found["id"],
                        "note": "Dry run — exists in Foodics by SKU; would map it "
                        "and bring it to parity instead of creating it.",
                    }
                    continue
                if found:
                    results["foodics_adopted"] = await _adopt_foodics_by_sku(
                        db, product_id=product_id, foodics=found
                    )
            # Deliveroo self-serve is a single create-or-update (`selfserve_upsert_item`
            # matches the item on the live draft by plu/name), so it always takes the
            # enrich path — no separate create branch to keep in sync.
            if system == "deliveroo" or await _is_mapped(db, system, product_id):
                results[system] = await enrich_existing_item(
                    db, product_id=product_id, target=system, dry_run=dry_run
                )
                results[system].setdefault(
                    "action", results[system].get("fields", {}).get("action", "update")
                )
            else:
                # foodics and noon are account-level; careem/talabat create on the
                # outlet (the first in-scope non-Foodics one trading on them).
                branch_id = (
                    None if system in (TARGET_FOODICS, "noon") else outlets[0].id
                )
                results[system] = await create_menu_item(
                    db,
                    product_id=product_id,
                    target=system,
                    branch_id=branch_id,
                    dry_run=dry_run,
                )
                results[system]["action"] = "create"
            if not dry_run:
                # Commit per system, like the ingest/read sweeps: this runs off the
                # scheduler (a job, not a request), and a system that synced cleanly
                # must persist even if a later system then throws — the try/except
                # gives isolation only if each success is already durable.
                await db.commit()
        except Exception as exc:  # noqa: BLE001 — one system must not stop the rest
            if not dry_run:
                await db.rollback()
            logger.warning("sync_product %s for %s: %s", system, product_id, exc)
            results[system] = {"error": str(exc)}
    # keeta: Barsha/Sharjah ride Foodics; Karama/DSO still need the VM worker
    # (mtgsig create + Venus updateSpuPicture) — not an httpx target. deliveroo is
    # now handled in the loop above via the self-serve draft upsert.
    results["keeta"] = (
        await _keeta_handoff(db, product_id=product_id, sku=sku, l1_name=l1.name)
        if _outlets_for("keeta", branches, scope)
        else {"skipped": "not sold at a non-Foodics keeta outlet"}
    )
    return results


_KEETA_HANDOFF = "VM worker: aggregator-bootstrap create-keeta-item + set-keeta-image"


async def _keeta_handoff(
    db: AsyncSession, *, product_id: Any, sku: str | None, l1_name: str
) -> dict[str, Any]:
    """What the VM worker must do on the non-Foodics keeta shop (DSO).

    Keeta writes are mtgsig-signed and run in the worker's browser, so this only
    says what is needed. When the worker's last menu read of that shop has the
    item in a category other than its MM integrator category, the answer is a
    MOVE: `saveSpu` is create-only and cannot re-categorise, so the item is
    deleted and re-created in the new category, put back off-shelf if it was
    off-shelf (the create comes back on-shelf), and given its image again. Never
    raises — a failed check is reported with the plain handoff."""
    out: dict[str, Any] = {"handoff": _KEETA_HANDOFF}
    try:
        product = (
            await db.execute(select(Product).where(Product.id == product_id))
        ).scalar_one()
        branch_id = await _non_foodics_branch_id(db, "keeta")
        if branch_id is None:
            return out
        branch_ref = (
            await db.execute(select(Branch.reference).where(Branch.id == branch_id))
        ).scalar_one_or_none()
        shop_id = await menu_readers._keeta_outlet_id(db, branch_id)  # noqa: SLF001
        snap = (
            await db.execute(
                select(AggregatorMenuSnapshot)
                .where(
                    AggregatorMenuSnapshot.target == "keeta",
                    AggregatorMenuSnapshot.kind == SNAPSHOT_MENU,
                )
                .order_by(AggregatorMenuSnapshot.fetched_at.desc().nullslast())
                .limit(1)
            )
        ).scalar_one_or_none()
        raw = snap.raw if snap is not None else None
        move = keeta_category_move(
            raw,
            shop_id=str(shop_id),
            product_name=product.name,
            sku=sku,
            category_name=l1_name,
            branch_ref=branch_ref,
            image_url=_product_i18n(product)["image_url"],
        )
    except Exception as exc:  # noqa: BLE001 — a handoff note must not fail the sync
        logger.warning("keeta move check for %s: %s", product_id, exc)
        out["category_check"] = f"error: {str(exc)[:200]}"
        return out
    if move is None:
        return out
    if "unchecked" in move:
        out["category_check"] = move["unchecked"]
        return out
    return {
        "handoff": "VM worker: MOVE the keeta item to its new category "
        "(delete + re-create; saveSpu cannot re-categorise)",
        "move": move,
    }


def keeta_category_move(
    raw: Any,
    *,
    shop_id: str,
    product_name: str,
    sku: str | None,
    category_name: str,
    branch_ref: str | None,
    image_url: str | None,
) -> dict[str, Any] | None:
    """Pure: the worker steps that move one keeta item to `category_name`.

    `raw` is the worker's menu push (`{shopId, categories, spus}`). None when the
    item is already in that category or not on the shop yet (the plain create
    handoff covers that); `{"unchecked": why}` when `raw` is not a read of
    `shop_id` — the worker stores one shop's read, so another shop's says nothing
    about this one."""
    if not isinstance(raw, dict) or str(raw.get("shopId") or "") != shop_id:
        return {
            "unchecked": f"no keeta menu read of shop {shop_id}; check its "
            f"category is {category_name!r} by hand"
        }
    cats = {
        str(c.get("id")): c.get("name") or ""
        for c in raw.get("categories") or []
        if isinstance(c, dict) and c.get("id") is not None
    }
    spu = next(
        (
            s
            for s in raw.get("spus") or raw.get("spuList") or []
            if isinstance(s, dict) and _norm(s.get("name")) == _norm(product_name)
        ),
        None,
    )
    if spu is None:
        return None
    cat_ids = [str(c) for c in spu.get("shopCategoryIdList") or []]
    current = [cats.get(c, "") for c in cat_ids]
    if any(_norm(n) == _norm(category_name) for n in current):
        return None
    target_id = next(
        (cid for cid, n in cats.items() if _norm(n) == _norm(category_name)), None
    )
    spu_id = str(spu.get("id"))
    off_shelf = spu.get("status") != 1
    item_json = f"/tmp/{sku or 'item'}.keeta.json"
    steps = [
        f"aggregator-bootstrap delete-keeta-item --shop-id {shop_id} --spu-id {spu_id}",
        f"(api) python -m scripts.keeta_item_payload --sku {sku} "
        f"--branch {branch_ref or '<branch>'} > {item_json}",
        f"aggregator-bootstrap create-keeta-sized-item --shop-id {shop_id} "
        f"--category-id {target_id or '<create the category first>'} "
        f"--item-json {item_json} --backend-category-id 6669",
    ]
    if off_shelf:
        steps.append(
            f"aggregator-bootstrap set-keeta-item-status --shop-id {shop_id} "
            f"--spu-id <new spuId> --unavailable"
        )
    if image_url:
        steps.append(
            f"aggregator-bootstrap set-keeta-image --shop-id {shop_id} "
            f"--spu-id <new spuId> --image-url {image_url}"
        )
    move: dict[str, Any] = {
        "shop_id": shop_id,
        "spu_id": spu_id,
        "from": current[0] if current else None,
        "to": category_name,
        "to_category_id": target_id,
        "off_shelf": off_shelf,
        "steps": steps,
    }
    if target_id is None:
        move["warning"] = (
            f"no keeta category named {category_name!r} on shop {shop_id} — "
            f"create it in the Menu Manager first"
        )
    return move


async def enqueue_product_sync(
    db: AsyncSession, *, product_id: Any, reason: str = "updated"
) -> None:
    """Record (in the caller's transaction) that a product changed and must fan out
    to the integrators. Coalesces to one `pending` row per product via the partial
    unique index, so a burst of edits is a single sync. Never raises past the
    caller — enqueuing must not fail a product save; it only flushes (the request
    commits). No-op when writes are disabled."""
    if not settings.CATALOG_SYNC_ENABLED:
        return
    from app.models.catalog_sync import OUTBOX_PENDING, CatalogSyncOutbox

    existing = (
        await db.execute(
            select(CatalogSyncOutbox).where(
                CatalogSyncOutbox.product_id == product_id,
                CatalogSyncOutbox.status == OUTBOX_PENDING,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.reason = reason  # keep one open job; refresh its provenance
        await db.flush()
        return
    db.add(CatalogSyncOutbox(product_id=product_id, reason=reason))
    try:
        await db.flush()
    except Exception as exc:  # noqa: BLE001 — a race lost the unique; fine, one job stands
        logger.info("enqueue_product_sync: coalesced (%s)", exc)


async def process_outbox(db: AsyncSession, *, limit: int = 20) -> dict[str, Any]:
    """Drain pending catalog-sync outbox jobs — the scheduler's product-change half.
    Each job runs `sync_product` (create-or-update on every integrator) and is
    marked done/error with its per-system result. Gated by `CATALOG_SYNC_ENABLED`;
    per-job isolated. Returns a summary for the cron log."""
    if not settings.CATALOG_SYNC_ENABLED:
        return {"skipped": "writes disabled (CATALOG_SYNC_ENABLED)"}
    from app.models.catalog_sync import (
        OUTBOX_DONE,
        OUTBOX_ERROR,
        OUTBOX_PENDING,
        CatalogSyncOutbox,
    )

    # Ids, not rows: every job commits (and `sync_product` commits per system),
    # which expires everything the session loaded. A batch of rows read up front
    # then lazy-loads the next job's columns outside a greenlet — MissingGreenlet
    # — so a tick used to finish ONE job and crash, leaving a 27-product queue at
    # one product per 15 minutes. Each job is read fresh when its turn comes.
    job_ids = (
        (
            await db.execute(
                select(CatalogSyncOutbox.id)
                .where(CatalogSyncOutbox.status == OUTBOX_PENDING)
                .order_by(CatalogSyncOutbox.created_at)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    summary: dict[str, Any] = {"processed": 0, "errors": 0}
    for job_id in job_ids:
        job = await db.get(CatalogSyncOutbox, job_id, populate_existing=True)
        if job is None or job.status != OUTBOX_PENDING:
            continue  # done meanwhile (a manual resync) — nothing to do
        job.attempts += 1
        try:
            result = await sync_product(db, product_id=job.product_id, dry_run=False)
            job.status = OUTBOX_DONE
            job.result = result
            job.last_error = None
            job.processed_at = _utcnow()
            summary["processed"] += 1
        except Exception as exc:  # noqa: BLE001 — one bad job must not stop the drain
            await db.rollback()
            job = await db.get(CatalogSyncOutbox, job_id)
            if job is not None:
                job.status = OUTBOX_ERROR
                job.last_error = str(exc)[:1000]
                job.processed_at = _utcnow()
            summary["errors"] += 1
        # Commit each job's terminal state as the drain goes (scheduler job, not a
        # request): a done/error job must not be re-run because a later job in the
        # same batch failed and rolled the request back.
        await db.commit()
    return summary


async def _create_on_careem(
    db: AsyncSession,
    product: Product,
    branch_id: Any,
    dry_run: bool,
    category_name: str,
) -> dict[str, Any]:
    """Create one product directly on a non-Foodics Careem outlet.

    Verified surface (create-then-delete on a live outlet): POST catalog-products
    with the product's integrator category resolved to the Careem category id.
    Created INACTIVE — a sync never makes an item live before review. Records the
    `external_item_map` (careem) inline from the returned id. `category_name` is
    the integrator menu grouping (passed by `create_menu_item`), so the portal
    placement matches our menu tree, not the raw website category.
    """
    from app.services.aggregators import session_store
    from app.services.aggregators.menu_readers import _careem_ids
    from app.services.providers import careem_provider as cp

    if branch_id is None:
        raise BadRequestError("careem create needs a branch_id (the outlet).")
    cat_name = category_name
    i18n = _product_i18n(product)
    price = aggregator_pricing.product_price(product)
    if price is None:
        raise BadRequestError(f"Product {product.name!r} has no base price.")

    company, brand, outlet = await _careem_ids(db, branch_id)
    session = await session_store.load(db, "careem")
    catalogs = await cp.provider.list_catalogs(session, company, brand, outlet)
    catalog_list = (
        catalogs if isinstance(catalogs, list) else (catalogs or {}).get("data", [])
    )
    if not catalog_list:
        raise BadRequestError("careem returned no catalog for this outlet.")
    catalog_id = catalog_list[0]["id"]
    categories = await cp.provider.list_categories(
        session, company, brand, outlet, str(catalog_id)
    )
    cat_rows = (
        categories
        if isinstance(categories, list)
        else (categories.get("subCategories") or [])
    )
    careem_cat = next(
        (c for c in cat_rows if _norm(c.get("name")) == _norm(cat_name)), None
    )
    if careem_cat is None:
        raise BadRequestError(
            f"No Careem category matching {cat_name!r} on this outlet — create it "
            f"on the portal first."
        )
    plan: dict[str, Any] = {
        "target": "careem",
        "route": "channel_portal",
        "product": {"id": str(product.id), "name": product.name},
        "careem_create": {
            "name": product.name,
            "price": str(price),
            "catalog_id": catalog_id,
            "category_id": careem_cat.get("id"),
            "status": "INACTIVE",
        },
    }
    if dry_run:
        plan["dry_run"] = True
        plan["note"] = (
            "Dry run — nothing created. This is the exact Careem catalog-products "
            "create (INACTIVE) that would POST. Enable + dry_run=false to apply."
        )
        return plan

    created = await cp.provider.create_product(
        session,
        company,
        brand,
        outlet,
        name=product.name,
        price=price,
        catalog_id=catalog_id,
        category_id=careem_cat.get("id"),
        name_ar=i18n["name_ar"],
        active=False,
    )
    careem_id = (created or {}).get("id") if isinstance(created, dict) else None
    if careem_id:
        await catalog_mapping._upsert(  # noqa: SLF001 — one recorder, reused
            db,
            system="careem",
            external_ref=str(careem_id),
            external_name=product.name,
            mm_kind=catalog_mapping.KIND_PRODUCT,
            product_id=product.id,
            approve=True,
        )
    # Enrich: the create takes only name(+ar); description (en/ar) and the image
    # go on with a follow-up PUT + a multipart image upload (Careem hosts images on
    # its own CDN and never fetches a foreign URL). Best-effort — a failed enrich
    # never unwinds the create/mapping.
    enrich: dict[str, Any] = {}
    if careem_id and (i18n["description"] or i18n["name_ar"]):
        try:
            await cp.provider.update_product(
                session,
                company,
                brand,
                outlet,
                careem_id,
                name=product.name,
                name_ar=i18n["name_ar"],
                description=i18n["description"],
                description_ar=i18n["description_ar"],
            )
            enrich["text"] = "ok"
        except Exception as exc:  # noqa: BLE001
            logger.warning("careem enrich text failed for %s: %s", careem_id, exc)
            enrich["text"] = f"error: {exc}"
    if careem_id and i18n["image_url"]:
        fetched = await _fetch_image_bytes(i18n["image_url"])
        if fetched is not None:
            image_bytes, ctype = fetched
            ext = "png" if "png" in ctype else "jpg"
            try:
                await cp.provider.set_product_image(
                    session,
                    company,
                    brand,
                    outlet,
                    careem_id,
                    image_bytes=image_bytes,
                    filename=f"{(product.sku or 'item').lower()}.{ext}",
                    content_type=ctype,
                )
                enrich["image"] = "ok"
            except Exception as exc:  # noqa: BLE001
                logger.warning("careem image failed for %s: %s", careem_id, exc)
                enrich["image"] = f"error: {exc}"
    if careem_id:
        try:
            plan["size_groups"] = await careem_attach_groups(
                db,
                product_id=product.id,
                branch_id=branch_id,
                careem_product_id=careem_id,
                catalog_id=catalog_id,
            )
        except Exception as exc:  # noqa: BLE001 — reported, never unwinds the create
            logger.warning("careem size groups failed for %s: %s", careem_id, exc)
            plan["size_groups"] = {"error": str(exc)[:300]}
    plan["dry_run"] = False
    plan["careem_id"] = careem_id
    plan["enrich"] = enrich
    plan["note"] = (
        "Created on Careem (INACTIVE), enriched (name/desc/image) and mapped."
    )
    return plan


async def _careem_category_move(
    db: AsyncSession, product: Product, branch_id: Any, careem_id: str
) -> dict[str, Any] | None:
    """Move a mapped Careem product to its MM integrator category, if it moved.

    None when it is already there (or MM gives it no category). Otherwise the
    product is found in its current category, re-created in the new one through
    `_create_on_careem` (which maps the new id and attaches text, image and
    sizes), the new item takes the old one's ACTIVE/INACTIVE status, and only
    then is the old item deleted and its id-keyed `external_item_map` row
    dropped. A failed create raises before anything is deleted, so the item is
    never lost. An item not found in any category, or a category missing on
    the outlet, is reported and left alone."""
    from app.services.aggregators import session_store
    from app.services.aggregators.menu_readers import _careem_ids
    from app.services.providers import careem_provider as cp
    from app.services.providers.aggregator_base import AggregatorUnavailableError

    cat_name = await _integrator_l1_name(db, product.id)
    if not cat_name:
        return None
    company, brand, outlet = await _careem_ids(db, branch_id)
    session = await session_store.load(db, "careem")
    catalogs = await cp.provider.list_catalogs(session, company, brand, outlet)
    catalog_list = (
        catalogs if isinstance(catalogs, list) else (catalogs or {}).get("data", [])
    )
    if not catalog_list:
        raise BadRequestError("careem returned no catalog for this outlet.")
    categories = await cp.provider.list_categories(
        session, company, brand, outlet, str(catalog_list[0]["id"])
    )
    cat_rows = (
        categories
        if isinstance(categories, list)
        else (categories.get("subCategories") or [])
    )
    target = next(
        (c for c in cat_rows if _norm(c.get("name")) == _norm(cat_name)), None
    )

    async def _find(cat: dict[str, Any]) -> dict[str, Any] | None:
        try:
            payload = await cp.provider.list_catalog_products(
                session, company, brand, outlet, str(cat.get("id"))
            )
        except AggregatorUnavailableError:
            # A parent/promo category can 404 on catalog-products (see the reader).
            return None
        plist = payload.get("products") if isinstance(payload, dict) else payload
        return next(
            (p for p in plist or [] if str(p.get("id")) == str(careem_id)), None
        )

    if target is not None and await _find(target) is not None:
        return None
    current = old = None
    for cat in cat_rows:
        if cat is target:
            continue
        old = await _find(cat)
        if old is not None:
            current = cat
            break
    if current is None:
        return {
            "warning": f"careem item {careem_id} not found in any category; not moved"
        }
    move: dict[str, Any] = {"from": current.get("name"), "to": cat_name}
    if target is None:
        move["warning"] = (
            f"No Careem category matching {cat_name!r} on this outlet — create it "
            f"on the portal, then re-sync; not moved"
        )
        return move
    created = await _create_on_careem(db, product, branch_id, False, cat_name)
    new_id = created.get("careem_id")
    if not new_id:
        raise BadRequestError(
            "careem re-create in the new category returned no id; the old item "
            "was left in place"
        )
    # From here the new item exists and is mapped, so nothing may raise: a
    # raise would roll the new mapping back and the next sync would re-create
    # the item AGAIN. Failures are reported for a human instead.
    if str(old.get("status") or "").upper() == "ACTIVE":
        # The create is INACTIVE by design (a new item waits for review); a
        # moved item is not new — keep it on sale as it was.
        try:
            await cp.provider.update_product(
                session, company, brand, outlet, new_id, status="ACTIVE"
            )
        except Exception as exc:  # noqa: BLE001 — see above
            logger.warning("careem move: activate %s failed: %s", new_id, exc)
            move["activate_error"] = str(exc)[:300]
    try:
        await cp.provider.delete_product(session, company, brand, outlet, careem_id)
    except Exception as exc:  # noqa: BLE001 — see above
        logger.warning("careem move: delete old %s failed: %s", careem_id, exc)
        move["delete_error"] = (
            f"old item {careem_id} still in {current.get('name')!r} — delete it "
            f"on the portal: {str(exc)[:200]}"
        )
    # The old id stops resolving either way: the product is the new item now.
    await _drop_product_map(db, system="careem", external_ref=str(careem_id))
    move.update(careem_id=new_id, old_careem_id=str(careem_id), create=created)
    return move


async def _drop_product_map(
    db: AsyncSession, *, system: str, external_ref: str
) -> None:
    """Delete the product map row keyed by one external id — an item that no
    longer exists on the channel must not keep resolving to the product."""
    from sqlalchemy import delete

    from app.services.catalog.external_item_map_service import normalize_ref

    await db.execute(
        delete(ExternalItemMap).where(
            ExternalItemMap.system == system,
            ExternalItemMap.external_ref
            == (normalize_ref(external_ref) or external_ref),
            ExternalItemMap.mm_kind == catalog_mapping.KIND_PRODUCT,
        )
    )
    await db.flush()


async def careem_attach_groups(
    db: AsyncSession,
    *,
    product_id: Any,
    branch_id: Any,
    careem_product_id: Any,
    catalog_id: Any | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Give a Careem product MM's modifier groups (a sized item's sizes).

    Idempotent: a group already on the product under the same name is left as it
    is. Each option is created with its marketplace price; a size MM holds out of
    stock at the branch is created INACTIVE (listed, not orderable). min/max come
    from MM's product-modifier link (`create_customization_group` follows the
    create with the selection PUT Careem needs)."""
    from app.services.aggregators import portal_options, session_store
    from app.services.aggregators.menu_readers import _careem_ids
    from app.services.providers import careem_provider as cp

    groups = await portal_options.portal_groups(db, product_id, branch_id=branch_id)
    if not groups:
        return {"skipped": "product has no modifier groups"}
    company, brand, outlet = await _careem_ids(db, branch_id)
    session = await session_store.load(db, "careem")
    if session is None:
        raise BadRequestError("no careem session")
    if catalog_id is None:
        catalogs = await cp.provider.list_catalogs(session, company, brand, outlet)
        rows = (
            catalogs if isinstance(catalogs, list) else (catalogs or {}).get("data", [])
        )
        if not rows:
            raise BadRequestError("careem returned no catalog for this outlet.")
        catalog_id = rows[0]["id"]
    existing = await cp.provider.list_customization_groups(
        session, company, brand, outlet, careem_product_id
    )
    existing_rows = (
        existing if isinstance(existing, list) else (existing or {}).get("data", [])
    ) or []
    have = {_norm(g.get("name")) for g in existing_rows}
    out: dict[str, Any] = {}
    for g in groups:
        if _norm(g.name) in have:
            out[g.name] = "exists"
            continue
        options = [
            {
                "name": o.name,
                "name_ar": o.name_ar,
                "price": float(o.price),
                "status": "INACTIVE" if o.sold_out else "ACTIVE",
            }
            for o in g.options
        ]
        if dry_run:
            out[g.name] = {
                "would_create": options,
                "min": g.min_select,
                "max": g.max_select,
            }
            continue
        created = await cp.provider.create_customization_group(
            session,
            company,
            brand,
            outlet,
            careem_product_id,
            catalog_id=catalog_id,
            name=g.name,
            name_ar=g.name_ar,
            options=options,
            min_select=g.min_select,
            max_select=g.max_select,
        )
        out[g.name] = {
            "id": (created or {}).get("id") if isinstance(created, dict) else None
        }
    return out


async def _non_foodics_branch_id(db: AsyncSession, channel: str) -> Any | None:
    """The active non-Foodics branch trading on `channel` (DSO today) — the outlet
    a portal-direct write is for, and where a size's sold-out state is read from.
    None if there is none."""
    from app.models.aggregator import AggregatorBranchMap

    rows = (
        (
            await db.execute(
                select(Branch)
                .join(AggregatorBranchMap, AggregatorBranchMap.branch_id == Branch.id)
                .where(
                    Branch.is_active.is_(True),
                    AggregatorBranchMap.channel == channel,
                    AggregatorBranchMap.is_active.is_(True),
                )
                .options(selectinload(Branch.foodics_map))
            )
        )
        .scalars()
        .all()
    )
    for b in rows:
        if not b.has_foodics:
            return b.id
    return None


async def _create_on_noon(
    db: AsyncSession,
    product: Product,
    dry_run: bool,
    *,
    category_name: str,
    branch_id: Any | None = None,
) -> dict[str, Any]:
    """Create one product on the MM-managed noon menu (verified per-item create).

    Resolves the MM-managed menu (the one not fed by Foodics) and the noon category
    code matching the product's MM category (by name), then creates the item
    off-shelf. Records the noon `external_item_map` from the returned item code.
    Verified live by a controlled create-then-delete (2026-09-01).

    noon is **per-restaurant, not per-outlet**: our partner login is one restaurant
    (`R…`) whose MM-managed "Melting Moments" menu serves every non-Foodics outlet
    at once (Karama `MLTNGMTB9M` + DSO `MLTNGMG2B1`), while the "Ext. grubtech" menu
    on the same restaurant serves the two Foodics outlets. So one create on the
    MM-managed menu covers Karama and DSO together — there is nothing per-branch to
    do. `branch_id` is accepted for a uniform caller signature but deliberately
    ignored: RMS scopes by the restaurant code (`n-restaurantcode`), and the outlet
    codes in `aggregator_branch_map` (OMS/hours ids like `MLTNGM…`) are a different
    identifier — feeding one as a restaurant code returns E0115 "restaurant code is
    not valid for this partner". The captured session's own restaurant code is the
    only valid one, and it is where the shared menu lives.
    """
    from app.services.aggregators import session_store
    from app.services.providers import noon_provider as np

    cat_name = category_name
    i18n = _product_i18n(product)
    price = aggregator_pricing.product_price(product)
    if price is None:
        raise BadRequestError(f"Product {product.name!r} has no base price.")

    session = await session_store.load(db, "noon")
    if session is None:
        raise BadRequestError("no noon session")
    menus = await np.provider.list_menus(session)
    rows = (menus.get("data") if isinstance(menus, dict) else menus) or []
    mm_menus = [m for m in rows if not str(m.get("menuName", "")).startswith("Ext.")]
    if not (mm_menus or rows):
        raise BadRequestError("noon returned no menu to create into.")
    menu_code = (mm_menus or rows)[0]["menuCode"]

    details = await np.provider.get_menu_details(session, menu_code)
    cats = (details.get("data") or {}).get("categories") or []
    noon_cat = next(
        (c for c in cats if _norm(c.get("nameEn")) == _norm(cat_name)), None
    )
    if noon_cat is None:
        raise BadRequestError(
            f"No noon category matching {cat_name!r} on menu {menu_code} — create it "
            f"on the portal first."
        )
    category_code = noon_cat.get("categoryCode")

    from app.services.aggregators import portal_options

    sold_out_branch = branch_id or await _non_foodics_branch_id(db, "noon")
    groups = await portal_options.portal_groups(
        db, product.id, branch_id=sold_out_branch
    )
    plan: dict[str, Any] = {
        "target": "noon",
        "route": "channel_portal",
        "product": {"id": str(product.id), "name": product.name},
        "noon_create": {
            "menu_code": menu_code,
            "category_code": category_code,
            "name": product.name,
            "price": str(price),
            "isActive": False,
            "modifier_groups": portal_options.groups_to_json(groups),
        },
    }
    if dry_run:
        plan["dry_run"] = True
        plan["note"] = (
            "Dry run — nothing created. This is the exact noon menu/item/create "
            "(off-shelf), with its option items + modifier groups, that would POST."
        )
        return plan

    data = details.get("data") or {}
    item_codes = {i["itemCode"] for i in data.get("items") or [] if i.get("itemCode")}
    modifier_codes_known = {
        m["modifierCode"] for m in data.get("modifiers") or [] if m.get("modifierCode")
    }
    # Sizes first: each option is its own `itemType: modifier` item, then the
    # group lists them at their per-group price; the item is created carrying
    # the group's code.
    modifier_codes: list[str] = []
    sold_out_codes: list[str] = []
    for g in groups:
        opts: list[dict[str, Any]] = []
        for o in g.options:
            code = await np.provider.create_menu_option_item(
                session,
                menu_code=menu_code,
                name=o.name,
                name_ar=o.name_ar,
                price=o.price,
                active=True,
                known_item_codes=item_codes,
            )
            opts.append({"itemCode": code, "price": o.price})
            if o.sold_out:
                sold_out_codes.append(code)
        modifier_codes.append(
            await np.provider.create_menu_modifier(
                session,
                menu_code=menu_code,
                name=g.name,
                name_ar=g.name_ar,
                options=opts,
                min_total=g.min_select,
                max_total=g.max_select,
                max_single=1,
                known_modifier_codes=modifier_codes_known,
                internal_name=f"{product.sku or product.name} · {g.name}",
            )
        )

    created = await np.provider.create_menu_item(
        session,
        menu_code=menu_code,
        name=product.name,
        category_code=category_code,
        price=price,
        name_ar=i18n["name_ar"],
        active=False,
        modifiers=modifier_codes or None,
    )
    # The create returns the whole menu; the new item is the one code not seen
    # before (a name match alone could pick an older item of the same name).
    new_item = None
    for it in ((created or {}).get("data") or {}).get("items") or []:
        if it.get("itemCode") not in item_codes and _norm(it.get("nameEn")) == _norm(
            product.name
        ):
            new_item = it
    noon_id = new_item.get("itemCode") if new_item else None
    if modifier_codes:
        plan["modifier_codes"] = modifier_codes
    # A size held out in MM is listed but out of stock. noon's out-of-stock is NOT
    # a menu field (an `isOos` item edit is ignored — live 2026-11-30); it is per
    # OUTLET, set from the orders app (`outlet/oos`), and only on a published item.
    # So the codes are handed back for `noon_provider.set_outlet_items_oos` once
    # noon has approved the version.
    if sold_out_codes:
        plan["sold_out_option_codes"] = sold_out_codes
    if noon_id:
        await catalog_mapping._upsert(  # noqa: SLF001 — one recorder, reused
            db,
            system="noon",
            external_ref=str(noon_id),
            external_name=product.name,
            mm_kind=catalog_mapping.KIND_PRODUCT,
            product_id=product.id,
            approve=True,
        )
    # Enrich the description (EN + AR) via the item/edit read-modify-write. The
    # create carries name + name_ar; descEn/descAr go on here. noon's image is a
    # noon-hosted media path (no foreign-URL fetch, and no uploader in the client),
    # so the image is the one field a noon create/enrich cannot set here — it stays
    # a console step. Best-effort: a failed enrich never unwinds the create.
    # noon renders a foreign image URL corrupt, so upload the picture to noon's own
    # storage first and set the returned path (see `upload_menu_item_image`). Both
    # image and text go through the one item/edit read-modify-write. Best-effort: a
    # failed enrich never unwinds the create.
    enrich: dict[str, Any] = {}
    noon_image_path: str | None = None
    if new_item is not None and i18n["image_url"]:
        fetched = await _fetch_image_bytes(i18n["image_url"])
        if fetched is not None:
            image_bytes, ctype = fetched
            ext = (ctype.split("/", 1)[-1] or "png").split(";")[0]
            try:
                noon_image_path = await np.provider.upload_menu_item_image(
                    session,
                    menu_code=menu_code,
                    image_bytes=image_bytes,
                    filename=f"{product.sku or _norm(product.name)}.{ext}",
                    content_type=ctype,
                )
                enrich["image"] = "uploaded"
            except Exception as exc:  # noqa: BLE001 — image is best-effort
                logger.warning("noon image upload failed for %s: %s", noon_id, exc)
                enrich["image"] = f"error: {str(exc)[:80]}"
    if new_item is not None and (
        i18n["description"] or i18n["description_ar"] or noon_image_path
    ):
        try:
            await np.provider.update_menu_item(
                session,
                menu_code=menu_code,
                item=new_item,
                description=i18n["description"],
                description_ar=i18n["description_ar"],
                name_ar=i18n["name_ar"],
                image=noon_image_path,
                publish=False,  # noon won't auto-publish name/desc; stage for approval
            )
            enrich["text"] = "staged"
        except Exception as exc:  # noqa: BLE001
            logger.warning("noon enrich text failed for %s: %s", noon_id, exc)
            enrich["text"] = f"error: {exc}"
    plan["dry_run"] = False
    plan["noon_item_code"] = noon_id
    plan["enrich"] = enrich
    plan["note"] = (
        "Created on noon (off-shelf) and mapped; name/desc EN+AR + image staged on "
        "the draft menu (approve in the noon console — noon won't auto-publish "
        "these)."
    )
    return plan


async def _create_on_talabat(
    db: AsyncSession,
    product: Product,
    branch_id: Any,
    dry_run: bool,
    category_name: str,
) -> dict[str, Any]:
    """Create one product on a Talabat vendor (Karama; Barsha/Sharjah via Foodics).

    Captured 2026-09-04 from the partner Add Product drawer
    (`POST .../vendors/{vendor}/catalogs/products`). Created off-shelf. The
    response is `{commandId}` (async), so the `external_item_map` row lands on
    the next menu read rather than inline. `category_name` is the integrator menu
    grouping (passed by `create_menu_item`), so placement matches our menu tree.
    """
    from app.services.aggregators import session_store
    from app.services.aggregators.menu_readers import _talabat_vendor
    from app.services.providers import talabat_provider as tp

    if branch_id is None:
        raise BadRequestError("talabat create needs a branch_id (the outlet).")
    cat_name = category_name
    i18n = _product_i18n(product)
    price = aggregator_pricing.product_price(product)
    if price is None:
        raise BadRequestError(f"Product {product.name!r} has no base price.")

    vendor = await _talabat_vendor(db, branch_id)
    session = await session_store.load(db, "talabat")
    session = await tp.provider.prepare_session(db, session)
    if session is None:
        raise BadRequestError("no talabat session")
    catalogs = await tp.provider.list_catalogs(session, vendor)
    catalog_list = (
        catalogs.get("catalogs") if isinstance(catalogs, dict) else catalogs
    ) or []
    if not catalog_list:
        raise BadRequestError("talabat returned no catalog for this outlet.")
    catalog = catalog_list[0]
    catalog_id = str(catalog["id"])
    cat_rows = catalog.get("categories") or []
    talabat_cat = next(
        (c for c in cat_rows if _norm(c.get("name")) == _norm(cat_name)), None
    )
    if talabat_cat is None:
        raise BadRequestError(
            f"No Talabat category matching {cat_name!r} on this outlet — create it "
            f"on the portal first."
        )
    category_id = str(talabat_cat.get("id"))
    plan: dict[str, Any] = {
        "target": "talabat",
        "route": "channel_portal",
        "product": {"id": str(product.id), "name": product.name},
        "talabat_create": {
            "vendor": vendor,
            "name": product.name,
            "unitPrice": float(price),
            "catalogIds": [catalog_id],
            "categories": [category_id],
            "type": "PRODUCT",
            "active": False,
        },
    }
    if dry_run:
        plan["dry_run"] = True
        plan["note"] = (
            "Dry run — nothing created. This is the exact Talabat "
            "vendors/{vendor}/catalogs/products create (off-shelf, async "
            "commandId) that would POST. Enable + dry_run=false to apply."
        )
        return plan

    created = await tp.provider.create_menu_item(
        session,
        vendor,
        name=product.name,
        catalog_id=catalog_id,
        category_id=category_id,
        category_name=cat_name,
        price=price,
        description=i18n["description"] or "",
        name_ar=i18n["name_ar"],
        description_ar=i18n["description_ar"],
        image_url=i18n["image_url"],
        active=False,
    )
    command_id = (created or {}).get("commandId") if isinstance(created, dict) else None
    if command_id:
        # No item id yet (async create), so map the commandId provisionally — the
        # create is not invisible until the next read, and a second create for this
        # product is refused as a duplicate (`_already_created_on`). The real
        # id-keyed row replaces this on the next menu read + resolve (F-AGG-14).
        db.add(
            ExternalItemMap(
                system="talabat",
                external_ref=f"{_PENDING_CREATE_PREFIX}{command_id}",
                mm_kind=catalog_mapping.KIND_PRODUCT,
                product_id=product.id,
                external_name=product.name[:255],
                approved=False,
                match_method=METHOD_FUZZY,
            )
        )
        await db.flush()
    plan["dry_run"] = False
    plan["command_id"] = command_id
    plan["note"] = (
        "Queued on Talabat (off-shelf, async commandId). The product id maps "
        "on the next menu read."
    )
    return plan


# ── Sweeps (per-target isolation, the ingest's pattern) ───────────────────────


def _resolve_targets(targets: list[str] | None) -> list[str]:
    if not targets:
        return list(SYNC_TARGETS)
    bad = [t for t in targets if t not in SYNC_TARGETS]
    if bad:
        raise ServiceUnavailableError(f"Unknown sync target(s): {', '.join(bad)}")
    return targets


async def compute_drift_all(
    db: AsyncSession, *, branch_id: Any, targets: list[str] | None = None
) -> dict[str, Any]:
    """Recompute menu + hours drift for every target of one branch, isolated."""
    out: dict[str, Any] = {}
    for target in _resolve_targets(targets):
        try:
            menu = await compute_menu_drift(db, target=target, branch_id=branch_id)
            hours = await compute_hours_drift(db, target=target, branch_id=branch_id)
            out[target] = {
                "menu": menu.to_dict() if menu else None,
                "hours": hours.to_dict() if hours else None,
            }
        except Exception as exc:  # noqa: BLE001 — one target must not stop the rest
            await db.rollback()
            logger.warning("catalog-sync drift failed for %s: %s", target, exc)
            out[target] = {"error": str(exc)}
    return out


async def refresh_all(
    db: AsyncSession,
    *,
    branch_id: Any,
    targets: list[str] | None = None,
    kinds: tuple[str, ...] = (SNAPSHOT_MENU, SNAPSHOT_HOURS),
) -> dict[str, Any]:
    """Read every target's menu/hours for one branch. Gated + per-target isolated.

    Foodics is read account-level (branch None); the marketplaces per outlet.
    Holds the catalog advisory lock so two slots don't sweep at once.
    """
    _ensure_read_enabled()
    out: dict[str, Any] = {}
    async with advisory_lock.held(
        _CATALOG_SYNC_LOCK_KEY, name="catalog sync refresh"
    ) as mine:
        if not mine:
            return {"skipped": "another catalog-sync refresh is already running"}
        for target in _resolve_targets(targets):
            target_branch = None if target == TARGET_FOODICS else branch_id
            results: dict[str, str] = {}
            for kind in kinds:
                if target == TARGET_FOODICS and kind == SNAPSHOT_HOURS:
                    continue  # Foodics never carries aggregator hours
                try:
                    snap = await refresh_target(
                        db, target=target, branch_id=target_branch, kind=kind
                    )
                    results[kind] = snap.status
                    # Commit per (target, kind), like the ingest sweep commits per
                    # channel: a snapshot that read cleanly must persist even if a
                    # later target's read then throws and rolls its own work back.
                    # Waiting for the request to commit would lose every earlier
                    # target when one fails — the opposite of the isolation the
                    # try/except gives. This is a sweep, not a single request.
                    await db.commit()
                except Exception as exc:  # noqa: BLE001
                    await db.rollback()
                    logger.warning("catalog-sync refresh %s/%s: %s", target, kind, exc)
                    results[kind] = f"error: {exc}"
            out[target] = results
    return out


async def refresh_all_on_own_session(
    *,
    branch_id: Any,
    targets: list[str] | None = None,
    kinds: tuple[str, ...] = (SNAPSHOT_MENU, SNAPSHOT_HOURS),
) -> dict[str, Any]:
    """`refresh_all` on a session of its own, for the admin `POST /refresh`.

    `refresh_all` is a sweep: it commits per (target, kind) and holds its session
    across 5 targets × 2 kinds of portal reads. Handed the request session that was
    the bug (F-AGG-16) — it committed a half-finished request (canon rule 2) and
    pinned the storefront's pooled connection in a transaction for the minutes those
    reads take. So the endpoint runs it here, on the scheduler pool the autonomous
    sweep already uses, isolated from the request pool. Awaited (not fire-and-forget)
    because the admin Refresh button reads the drift the moment it returns.
    """
    async with AsyncSessionFactory() as db:
        return await refresh_all(db, branch_id=branch_id, targets=targets, kinds=kinds)


async def integrated_branches(db: AsyncSession) -> list[Branch]:
    """The Foodics-integrated branches (Sharjah, Barsha) — menu routes to Foodics."""
    branches = (
        (await db.execute(select(Branch).where(Branch.is_active.is_(True))))
        .scalars()
        .all()
    )
    return [b for b in branches if b.has_foodics]


# ── Autonomous sweep (reuses the ingest's cron + isolation + locking) ──────────


async def run_catalog_sync_once(
    db: AsyncSession, *, branch_ids: list[Any] | None = None
) -> dict[str, Any]:
    """One unattended pass: read every target's menu/hours, refresh the mapping
    proposals, store the drift — and, only when writes are enabled, approve the
    confident mappings. The autonomous counterpart to the admin's Refresh + Resolve
    buttons, built to be dropped onto the same scheduler the ingest uses.

    Safe by construction: it 503-guards on `CATALOG_SYNC_READ_ENABLED` (via
    `refresh_all`), is per-target isolated (one dead marketplace session never
    blocks the rest — `refresh_all`/`compute_drift_all` already swallow and record),
    and never writes a portal. The mapping *approval* step is gated behind
    `CATALOG_SYNC_ENABLED`: approving an exact match changes order reconciliation, so
    with only reads on it stays proposals for a human; with writes on the sweep also
    approves the definitionally-correct matches. Idempotent; returns a per-branch,
    per-target summary for the cron log.
    """
    out_outbox: dict[str, Any] = {}
    if settings.CATALOG_SYNC_ENABLED:
        try:
            out_outbox = await process_outbox(db)
        except Exception as exc:  # noqa: BLE001 — never let the drain kill the pass
            await db.rollback()
            logger.exception("catalog-sync outbox drain failed")
            out_outbox = {"error": str(exc)}

    if not settings.CATALOG_SYNC_READ_ENABLED:
        return {"outbox": out_outbox, "skipped": "reads disabled"}
    if branch_ids:
        branches = [
            b
            for b in await integrated_branches(db)
            if str(b.id) in {str(x) for x in branch_ids}
        ]
    else:
        branches = await integrated_branches(db)

    # Snapshot the branch ids up front: `await db.commit()` inside the loop expires
    # every ORM object (expire_on_commit), so touching `branch.id` on a later
    # iteration would fire a lazy-load with no active greenlet → MissingGreenlet
    # (seen live with >1 integrated branch). Plain ids never expire.
    branch_ids_to_sweep = [b.id for b in branches]
    out: dict[str, Any] = {"outbox": out_outbox, "branches": {}, "mappings": {}}
    for bid in branch_ids_to_sweep:
        read = await refresh_all(db, branch_id=bid)
        drift = await compute_drift_all(db, branch_id=bid)
        # compute_drift_all writes onto the snapshots; persist alongside the reads.
        await db.commit()
        out["branches"][str(bid)] = {"read": read, "drift_targets": list(drift)}

    if settings.CATALOG_SYNC_ENABLED:
        # Writes on ⇒ approve the confident mappings from the freshest snapshots.
        for target in SYNC_TARGETS:
            try:
                out["mappings"][target] = await resolve_and_approve_mappings(
                    db, target=target
                )
                await db.commit()
            except Exception as exc:  # noqa: BLE001 — one target must not stop the rest
                await db.rollback()
                logger.warning("catalog-sync resolve %s: %s", target, exc)
                out["mappings"][target] = {"error": str(exc)}
    else:
        out["mappings"] = {"skipped": "writes off — mappings left as proposals"}
    return out


async def _pending_outbox_count(db: AsyncSession) -> int:
    """How many product-change jobs are waiting. A single cheap COUNT so an idle tick
    (the common case — product edits are rare) does almost no work and frees its
    connection immediately."""
    from app.models.catalog_sync import OUTBOX_PENDING, CatalogSyncOutbox

    return (
        await db.scalar(
            select(func.count())
            .select_from(CatalogSyncOutbox)
            .where(CatalogSyncOutbox.status == OUTBOX_PENDING)
        )
    ) or 0


async def drain_catalog_sync_outbox_once() -> dict[str, Any]:
    """One connection-disciplined drain pass — the autonomous unit.

    Idle path holds nothing slow: a short-lived session runs one COUNT and is
    released before any integrator call; only when there is actually a pending change
    does a second session open to drain it. The drain itself is strictly sequential
    (`process_outbox` → one product, one integrator at a time, committing each job's
    result as it goes). Deliberately drain-ONLY: the heavy menu-read/drift sweep is
    NOT here — it held a scheduler connection across per-branch integrator HTTP and
    starved the small scheduler pool when run every tick (2026-09-16); run it
    deliberately via `run_catalog_sync_once` / the operator script instead.
    """
    async with AsyncSessionFactory() as db:
        pending = await _pending_outbox_count(db)
    if not pending:
        return {"pending": 0}
    logger.info("catalog-sync drain: %d pending product change(s)", pending)
    async with AsyncSessionFactory() as db:
        result = await process_outbox(db)
    logger.info("catalog-sync drain result: %s", result)
    return {"pending": pending, **result}


async def run_catalog_sync_scheduler_forever() -> None:
    """The autonomous catalog-sync DRAIN, every `CATALOG_SYNC_SWEEP_MINUTES`.

    Drain-only and cheap by design (see `drain_catalog_sync_outbox_once`): each tick
    is a single COUNT unless a product actually changed, and any work is sequential —
    so it coexists with the other loops on the small scheduler pool instead of
    starving it. The interval no longer needs to be short: it is the max latency for
    a product edit to reach the integrators, not a polling cost. `<= 0` disables it;
    also a no-op when writes are off. Registered under the aggregator scheduler
    leader (one API slot ticks; a blue/green cutover hands it over for free).
    Cancellation-safe; one bad tick is logged and the loop lives on.
    """
    interval = settings.CATALOG_SYNC_SWEEP_MINUTES
    if interval <= 0:
        logger.info("catalog-sync drain disabled (CATALOG_SYNC_SWEEP_MINUTES <= 0)")
        return
    if not settings.CATALOG_SYNC_ENABLED:
        logger.info("catalog-sync drain: writes disabled (CATALOG_SYNC_ENABLED)")
        return
    logger.info(
        "catalog-sync drain started (every %dm, drain-only, sequential)", interval
    )
    while True:
        try:
            await asyncio.sleep(interval * 60)
            await drain_catalog_sync_outbox_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — one bad tick must not stop them all
            logger.exception("catalog-sync drain tick failed")


__all__ = [
    "build_mm_menu",
    "build_mm_hours",
    "refresh_target",
    "refresh_all",
    "compute_menu_drift",
    "compute_hours_drift",
    "compute_drift_all",
    "plan_push",
    "create_menu_item",
    "enrich_existing_item",
    "sync_product",
    "enqueue_product_sync",
    "process_outbox",
    "resolve_and_approve_mappings",
    "run_catalog_sync_once",
    "drain_catalog_sync_outbox_once",
    "run_catalog_sync_scheduler_forever",
    "integrated_branches",
    "AGGREGATOR_CHANNELS",
]
