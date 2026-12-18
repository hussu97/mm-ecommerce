"""
Keeping a non-Foodics branch's own marketplace outlets in step with MM's stock.

Sharjah and Barsha sell on the marketplaces through Foodics → GrubTech, and
`grubops_reconcile` keeps GrubOps' availability equal to MM's there. DSO has no
Foodics: its Careem, noon, Keeta and Deliveroo outlets are written portal by
portal, and until this module the only availability any of them ever got from
MM was a sold-out state at the moment an item was *created*. Every later change
was a person toggling each portal by hand, and the 2026-12-16 audit against
count CNT-018870 found what that produces — slices at 0 stock live on Careem
and Keeta, brownies with stock held off on Careem and noon, and the four portals
disagreeing with each other as much as with the stock.

So this is `grubops_reconcile`'s shape, aimed at the portals directly:

* **Desired state is recomputed, never listened for.** `desired_state` asks
  `availability_service` the same "what is out here, expiry applied" question
  the storefront and the GrubOps loop ask, so a lapsed out-until is simply a
  different answer on the next tick.
* **The diff is against each portal's ACTUAL state**, read fresh every tick —
  Careem's catalogue (`status` per product and per size option), noon's OUTLET
  menu (`isOos` per item, which is per outlet; the menu-level `isOos` the drift
  reader uses does not show it), Keeta's shop menu read by the headed worker in
  the same browser run that writes, Deliveroo's Live Orders ("webrom") menu
  (`status` per item and per size choice; which product offers which size is
  taken from the self-serve draft, which itself carries no availability). A
  hand edit on a portal, a dropped write, a portal-side reset: all are drift,
  and the next tick puts them back. A read that fails skips that channel for
  the tick — nothing is written blind.
* **Products scoped away from the branch are held off**
  (`menu_groups.marketplace_branch_ids`): coffee is Barsha-only, so at DSO it is
  only ever taken off, never put on sale.
* A product held off is enough; its size options are left alone. A size option
  whose portal ref is shared by several products (noon reuses option codes;
  Keeta shares a choice group across a family) is written only when every
  product carrying it agrees — a disagreement is reported, not guessed.

Matching a portal item to MM is the order ingest's own matching: the approved
`external_item_map` row for the portal item's name (or id), and a size by its
name among *that product's* options (`promote._pick_product_option`). A portal
item nothing maps is reported and never written.

**Gates.** `PORTAL_AVAILABILITY_RECONCILE_ENABLED` runs the loop at all; with it
on and `PORTAL_AVAILABILITY_LIVE_CHANNELS` empty it is a dry run that logs the
plan. A channel writes only once it is listed there (`careem`, `noon`, `keeta`,
`deliveroo`; Careem sizes need `careem:options` as well, see
`careem_provider.set_customization_option_statuses`).
`PORTAL_AVAILABILITY_DIRECTION=off_only` holds back every "put on sale".

**Deliveroo** writes the Hub's own item availability (Live orders → Menu
items: In stock / Sold out today / Off the menu), one PUT of the outlet's whole
unavailable list per tick, built on that tick's read. It never edits or
publishes the self-serve draft, so the draft's 1-publish-a-minute limit and the
AED-0 hazard of a size group emptied on the draft (PR #215) do not arise. A
size choice there is one item shared by every product that offers it ("3
Pieces" serves all the brownies and cookies), so the shared-ref rule below
does most of the work; and a product whose every size is out in MM is taken
off itself, so it never has to wait on a size its siblings still sell.

**Session discipline** (the CLAUDE.md rule the GrubOps loop follows): every DB
read happens on a short session closed before any portal round-trip; portal
reads and writes hold no session; Keeta's write is a queued worker command.
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import advisory_lock, background, heartbeat
from app.core.config import settings
from app.core.database import SchedulerSessionFactory
from app.models.aggregator import AggregatorBranchMap
from app.models.branch import Branch
from app.models.external_item_map import ExternalItemMap
from app.models.menu import BranchModifierOption, BranchProduct
from app.models.modifier import ModifierOption, ProductModifier
from app.models.product import Product
from app.services.catalog import availability_service, menu_group_service
from app.services.catalog.external_item_map_service import KIND_PRODUCT, normalize_ref
from app.services.providers.aggregator_base import AggregatorUnavailableError

logger = logging.getLogger(__name__)

CAREEM = "careem"
NOON = "noon"
KEETA = "keeta"
DELIVEROO = "deliveroo"

#: The channels this loop plans for. Talabat is not on DSO.
CHANNELS = (CAREEM, NOON, KEETA, DELIVEROO)
#: The `LIVE_CHANNELS` token that lets the Careem size write go (its own gate).
CAREEM_OPTIONS_TOKEN = "careem:options"

PRODUCT = "product"
OPTION = "option"

#: noon has no "out until further notice" — the console's longest is "until
#: tomorrow" — so a standing hold is a day, re-asserted by the next tick after
#: noon lets it lapse.
NOON_STANDING_OOS_MINUTES = 24 * 60

#: Keeta is a headed-browser run on the worker, so it is asked for far less
#: often than the API-side portals are read.
KEETA_EVERY_SECONDS = 60 * 60

#: "mmBATCH" + 0x19, the next free number in the loops' advisory-lock space.
_ADVISORY_LOCK_KEY = 0x6D6D_4241_5443_4819


# ── Shapes ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PortalItem:
    """One sellable thing on a portal, with its ACTUAL availability.

    `ref` is what the portal's write takes: a Careem product / option id, a noon
    item code, a Keeta spu id or `"<choiceGroupId>:<skuId>"`. An option carries
    its parent product's ref and name — the product it is matched within.
    """

    channel: str
    kind: str
    ref: str
    name: str
    available: bool
    parent_ref: str | None = None
    parent_name: str | None = None
    group_ref: str | None = None


@dataclass(frozen=True)
class DesiredState:
    """What MM says at one branch: everything NOT in these sets is on sale."""

    off_products: frozenset[uuid.UUID]
    away_products: frozenset[uuid.UUID]
    off_options: frozenset[uuid.UUID]
    until_products: dict[uuid.UUID, datetime | None] = field(default_factory=dict)
    until_options: dict[uuid.UUID, datetime | None] = field(default_factory=dict)


@dataclass(frozen=True)
class Resolution:
    """Portal item → MM id, as the order ingest would match it."""

    products: dict[str, uuid.UUID]
    options: dict[tuple[str, str], uuid.UUID]


@dataclass(frozen=True)
class Change:
    channel: str
    kind: str
    ref: str
    name: str
    available: bool
    parent_name: str | None = None
    group_ref: str | None = None
    reason: str = ""
    until: datetime | None = None

    def describe(self) -> str:
        where = f"{self.parent_name} · {self.name}" if self.parent_name else self.name
        verb = "ON" if self.available else "OFF"
        return f"{verb} {where} [{self.ref}] ({self.reason})"


@dataclass
class ChannelPlan:
    channel: str
    changes: list[Change] = field(default_factory=list)
    #: "Put on sale" changes held back by `PORTAL_AVAILABILITY_DIRECTION=off_only`.
    held: list[Change] = field(default_factory=list)
    unmapped: list[PortalItem] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    #: Items the loop cannot write (noon `isActive=false`: OOS cannot fix that).
    skipped: list[str] = field(default_factory=list)
    in_sync: int = 0
    error: str | None = None
    live: bool = False
    applied: list[str] = field(default_factory=list)
    write_errors: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "live": self.live,
            "error": self.error,
            "in_sync": self.in_sync,
            "to_off": sum(1 for c in self.changes if not c.available),
            "to_on": sum(1 for c in self.changes if c.available),
            "held_on": len(self.held),
            "unmapped": len(self.unmapped),
            "conflicts": len(self.conflicts),
            "applied": len(self.applied),
            "write_errors": len(self.write_errors),
        }


# ── Settings ──────────────────────────────────────────────────────────────────


def live_tokens() -> set[str]:
    raw = settings.PORTAL_AVAILABILITY_LIVE_CHANNELS or ""
    return {t.strip().lower() for t in raw.split(",") if t.strip()}


def is_live(channel: str) -> bool:
    return channel in live_tokens()


def off_only() -> bool:
    return (settings.PORTAL_AVAILABILITY_DIRECTION or "both").strip().lower() == (
        "off_only"
    )


# ── Desired state (DB) ────────────────────────────────────────────────────────


async def desired_state(db: AsyncSession, branch_id: uuid.UUID) -> DesiredState:
    """MM's availability at `branch_id`, expiry applied by the database at now().

    Off = marked out / not sold at the branch (`availability_service`), retired
    in the catalogue (`is_active` false), or — products only — scoped away from
    the branch's marketplace menu (`menu_groups.marketplace_branch_ids`).
    """
    out_products = set(
        (await db.execute(availability_service.unavailable_product_ids_at(branch_id)))
        .scalars()
        .all()
    )
    out_options = set(
        (await db.execute(availability_service.unavailable_option_ids_at(branch_id)))
        .scalars()
        .all()
    )
    retired_products = set(
        (await db.execute(select(Product.id).where(Product.is_active.is_(False))))
        .scalars()
        .all()
    )
    retired_options = set(
        (
            await db.execute(
                select(ModifierOption.id).where(ModifierOption.is_active.is_(False))
            )
        )
        .scalars()
        .all()
    )
    away = await menu_group_service.marketplace_excluded_product_ids(db, branch_id)
    until_products = {
        pid: until
        for pid, until in (
            await db.execute(
                select(
                    BranchProduct.product_id, BranchProduct.out_of_stock_until
                ).where(BranchProduct.branch_id == branch_id)
            )
        ).all()
    }
    until_options = {
        oid: until
        for oid, until in (
            await db.execute(
                select(
                    BranchModifierOption.modifier_option_id,
                    BranchModifierOption.out_of_stock_until,
                ).where(BranchModifierOption.branch_id == branch_id)
            )
        ).all()
    }
    return DesiredState(
        off_products=frozenset(out_products | retired_products | set(away)),
        away_products=frozenset(away),
        off_options=frozenset(out_options | retired_options),
        until_products=until_products,
        until_options=until_options,
    )


# ── Matching portal items to MM (DB) ──────────────────────────────────────────


async def resolve(
    db: AsyncSession, channel: str, items: list[PortalItem]
) -> Resolution:
    """Match each portal item the way the order ingest does.

    A product by the channel's approved `external_item_map` row for its name
    (falling back to its id — some rows were keyed by portal id), else — as
    `promote._match_product` falls back — by its exact name, here only when
    that name is exactly one ACTIVE product (the ingest takes the first hit;
    a write is not allowed to guess). Deliveroo needs that fallback: almost
    none of its map rows are approved, because its orders match by name. An
    option by
    its name among THAT product's own options, active ones first, English then
    Arabic (`promote._pick_product_option`, which refuses an ambiguous pick).
    """
    from app.services.aggregators.promote import _pick_product_option

    index = {
        ref: pid
        for ref, pid in (
            await db.execute(
                select(ExternalItemMap.external_ref, ExternalItemMap.product_id).where(
                    ExternalItemMap.system == channel,
                    ExternalItemMap.mm_kind == KIND_PRODUCT,
                    ExternalItemMap.approved.is_(True),
                    ExternalItemMap.product_id.is_not(None),
                )
            )
        ).all()
    }
    by_name: dict[str, set[uuid.UUID]] = defaultdict(set)
    for pid, name in (
        await db.execute(
            select(Product.id, Product.name).where(Product.is_active.is_(True))
        )
    ).all():
        by_name[" ".join(str(name or "").lower().split())].add(pid)
    products: dict[str, uuid.UUID] = {}
    for it in items:
        if it.kind != PRODUCT:
            continue
        pid = index.get(normalize_ref(it.name) or "") or index.get(
            normalize_ref(it.ref) or ""
        )
        if pid is None:
            named = by_name.get(" ".join(it.name.lower().split())) or set()
            pid = next(iter(named)) if len(named) == 1 else None
        if pid is not None:
            products[it.ref] = pid

    by_product: dict[uuid.UUID, list[tuple[uuid.UUID, str, str | None, bool]]] = (
        defaultdict(list)
    )
    if products:
        rows = (
            await db.execute(
                select(
                    ProductModifier.product_id,
                    ModifierOption.id,
                    ModifierOption.name,
                    ModifierOption.translations["ar"]["name"].astext,
                    ModifierOption.is_active,
                )
                .join(
                    ModifierOption,
                    ModifierOption.modifier_id == ProductModifier.modifier_id,
                )
                .where(ProductModifier.product_id.in_(set(products.values())))
            )
        ).all()
        for pid, oid, name, name_ar, active in rows:
            by_product[pid].append((oid, name, name_ar, bool(active)))

    options: dict[tuple[str, str], uuid.UUID] = {}
    for it in items:
        if it.kind != OPTION or it.parent_ref is None:
            continue
        pid = products.get(it.parent_ref)
        if pid is None:
            continue
        rows = by_product.get(pid) or []
        picked = None
        for pool in (
            [r for r in rows if r[3]],
            [r for r in rows if not r[3]],
        ):
            picked = _pick_product_option([(r[0], r[1]) for r in pool], it.name)
            if picked is None:
                picked = _pick_product_option(
                    [(r[0], r[2]) for r in pool if r[2]], it.name
                )
            if picked is not None:
                break
        if picked is not None:
            options[(it.parent_ref, it.ref)] = picked
    return Resolution(products=products, options=options)


# ── The plan (pure) ───────────────────────────────────────────────────────────


def _earliest(values: Iterable[datetime | None]) -> datetime | None:
    seen = list(values)
    if not seen or any(v is None for v in seen):
        return None
    return min(v for v in seen if v is not None)


def plan_channel(
    channel: str,
    items: list[PortalItem],
    resolution: Resolution,
    desired: DesiredState,
    *,
    direction_off_only: bool = False,
    off_when_sizes_out: bool = False,
) -> ChannelPlan:
    """Pure: what to write so `channel` matches MM. Unit-tested without a DB.

    `off_when_sizes_out` (Deliveroo): a product on in MM whose every matched
    size is out is wanted OFF rather than left to its sizes, and its sizes then
    take no part in deciding a size shared with other products."""
    plan = ChannelPlan(channel=channel)

    def compare(item: PortalItem, want: bool, reason: str, until: datetime | None):
        if item.available == want:
            plan.in_sync += 1
            return
        change = Change(
            channel=channel,
            kind=item.kind,
            ref=item.ref,
            name=item.name,
            available=want,
            parent_name=item.parent_name,
            group_ref=item.group_ref,
            reason=reason,
            until=None if want else until,
        )
        if want and direction_off_only:
            plan.held.append(change)
        else:
            plan.changes.append(change)

    # Per portal product: is every one of its sizes out in MM? Only when all of
    # them resolved — one unmatched size and the answer is unknown.
    sizes_out: dict[str, bool] = {}
    sizes_unknown: set[str] = set()
    size_untils: dict[str, list[datetime | None]] = defaultdict(list)
    for it in items:
        if it.kind != OPTION or it.parent_ref is None:
            continue
        oid = resolution.options.get((it.parent_ref, it.ref))
        if oid is None:
            sizes_unknown.add(it.parent_ref)
            continue
        sizes_out[it.parent_ref] = sizes_out.get(it.parent_ref, True) and (
            oid in desired.off_options
        )
        size_untils[it.parent_ref].append(desired.until_options.get(oid))

    parent_pid: dict[str, uuid.UUID] = {}
    #: Portal products wanted off because every size is out (`off_when_sizes_out`).
    sized_out: set[str] = set()
    for it in items:
        if it.kind != PRODUCT:
            continue
        pid = resolution.products.get(it.ref)
        if pid is None:
            plan.unmapped.append(it)
            continue
        parent_pid[it.ref] = pid
        every_size_out = bool(sizes_out.get(it.ref)) and it.ref not in sizes_unknown
        if off_when_sizes_out and pid not in desired.off_products and every_size_out:
            sized_out.add(it.ref)
            compare(it, False, "every size out in MM", _earliest(size_untils[it.ref]))
            continue
        if pid in desired.away_products:
            reason = "not sold at this branch (menu group scope)"
        elif pid in desired.off_products:
            reason = "out in MM"
        else:
            reason = "on sale in MM"
        if (
            not it.available
            and pid not in desired.off_products
            and sizes_out.get(it.ref)
            and it.ref not in sizes_unknown
        ):
            # On in MM, but every size it sells is out, so nothing on it can be
            # bought. noon reports such a product out by itself (its `isOos`
            # follows its sizes) and ignores an "on" — pushing one would repeat
            # every tick for nothing. Off on the portal is the right answer.
            plan.in_sync += 1
            continue
        compare(
            it,
            pid not in desired.off_products,
            reason,
            desired.until_products.get(pid),
        )

    by_ref: dict[str, list[PortalItem]] = defaultdict(list)
    for it in items:
        if it.kind == OPTION:
            by_ref[it.ref].append(it)
    for ref, carriers in by_ref.items():
        wants: dict[str, bool] = {}
        untils: list[datetime | None] = []
        for it in carriers:
            pid = parent_pid.get(it.parent_ref or "")
            if pid is None or pid in desired.off_products or it.parent_ref in sized_out:
                # Parent unmatched (reported above) or held off — the product
                # being off is enough; its sizes are left as they are.
                continue
            oid = resolution.options.get((it.parent_ref or "", ref))
            if oid is None:
                plan.unmapped.append(it)
                continue
            wants[it.parent_name or it.parent_ref or "?"] = (
                oid not in desired.off_options
            )
            if oid in desired.off_options:
                untils.append(desired.until_options.get(oid))
        if not wants:
            continue
        if len(set(wants.values())) > 1:
            plan.conflicts.append(
                {
                    "ref": ref,
                    "name": carriers[0].name,
                    "on_for": sorted(k for k, v in wants.items() if v),
                    "off_for": sorted(k for k, v in wants.items() if not v),
                }
            )
            continue
        want = next(iter(wants.values()))
        head = carriers[0]
        if len(carriers) > 1:
            head = PortalItem(
                channel=head.channel,
                kind=head.kind,
                ref=head.ref,
                name=head.name,
                available=head.available,
                parent_ref=head.parent_ref,
                parent_name=f"{len(wants)} products",
                group_ref=head.group_ref,
            )
        compare(
            head,
            want,
            "on sale in MM" if want else "out in MM",
            _earliest(untils) if not want else None,
        )
    return plan


# ── Portal readers (no DB session held) ───────────────────────────────────────


def _rows(payload: Any, key: str) -> list[dict]:
    rows = payload.get(key) if isinstance(payload, dict) else payload
    return [r for r in (rows or []) if isinstance(r, dict)]


async def read_careem(
    session: Any, company: str, brand: str, outlet: str
) -> tuple[list[PortalItem], dict[str, dict]]:
    """Careem's outlet catalogue: every product's status, and the size options
    of each product that is on sale (an off product's sizes cannot be bought,
    so they are not read). Returns the items and the raw groups by id — the size
    write echoes a group back."""
    from app.services.providers import careem_provider as cp

    catalogs = await cp.provider.list_catalogs(session, company, brand, outlet)
    catalog_rows = _rows(catalogs, "data")
    if not catalog_rows:
        raise AggregatorUnavailableError("careem returned no catalog")
    categories = await cp.provider.list_categories(
        session, company, brand, outlet, str(catalog_rows[0]["id"])
    )
    products: dict[str, dict] = {}
    for cat in _rows(categories, "subCategories"):
        if cat.get("id") is None:
            continue
        try:
            payload = await cp.provider.list_catalog_products(
                session, company, brand, outlet, str(cat["id"])
            )
        except AggregatorUnavailableError as exc:
            # A parent/promo category can 404 ("unable to find entity").
            logger.info("careem: category %s has no products (%s)", cat["id"], exc)
            continue
        for p in _rows(payload, "products"):
            if p.get("id") is not None and p.get("name"):
                products.setdefault(str(p["id"]), p)

    items: list[PortalItem] = []
    groups: dict[str, dict] = {}
    for pid, p in products.items():
        active = str(p.get("status", "ACTIVE")).upper() == "ACTIVE"
        items.append(PortalItem(CAREEM, PRODUCT, pid, p["name"], active))
        if not active:
            continue
        fetched = await cp.provider.list_customization_groups(
            session, company, brand, outlet, pid, with_options=True
        )
        for g in _rows(fetched, "data"):
            if g.get("id") is None:
                continue
            groups[str(g["id"])] = g
            for o in g.get("options") or []:
                if not isinstance(o, dict) or o.get("id") is None:
                    continue
                name = o.get("name") or (o.get("nameLocalized") or {}).get("en")
                if not name:
                    continue
                items.append(
                    PortalItem(
                        CAREEM,
                        OPTION,
                        str(o["id"]),
                        name,
                        str(o.get("status", "ACTIVE")).upper() != "INACTIVE",
                        parent_ref=pid,
                        parent_name=p["name"],
                        group_ref=str(g["id"]),
                    )
                )
    return items, groups


def parse_noon_outlet_menu(details: Any) -> tuple[list[PortalItem], list[str]]:
    """noon's OUTLET menu → items. Availability is the outlet's `isOos` (what
    `outlet/oos` sets). An item noon has deactivated (`isActive` false) is not
    sellable whatever OOS says, and OOS cannot change it — reported, not
    planned. Pure."""
    data = details.get("data") if isinstance(details, dict) else details
    menu = (data or {}).get("menu") if isinstance(data, dict) else None
    menu = menu if isinstance(menu, dict) else {}
    by_code = {
        it["itemCode"]: it
        for it in menu.get("items") or []
        if isinstance(it, dict) and it.get("itemCode")
    }
    groups = {
        g["modifierCode"]: g
        for g in menu.get("modifiers") or []
        if isinstance(g, dict) and g.get("modifierCode")
    }
    items: list[PortalItem] = []
    skipped: list[str] = []
    for code, it in by_code.items():
        if it.get("itemType") != "main" or not it.get("nameEn"):
            continue
        if not it.get("isActive", True):
            skipped.append(f"{it['nameEn']} [{code}] is inactive on noon")
            continue
        items.append(PortalItem(NOON, PRODUCT, code, it["nameEn"], not it.get("isOos")))
        for mcode in it.get("modifiers") or []:
            for opt in (groups.get(mcode) or {}).get("options") or []:
                ref_item = by_code.get((opt or {}).get("itemCode")) or {}
                if not ref_item.get("nameEn"):
                    continue
                items.append(
                    PortalItem(
                        NOON,
                        OPTION,
                        ref_item["itemCode"],
                        ref_item["nameEn"],
                        not ref_item.get("isOos"),
                        parent_ref=code,
                        parent_name=it["nameEn"],
                        group_ref=mcode,
                    )
                )
    return items, skipped


def parse_keeta_shop_menu(payload: Any) -> list[PortalItem]:
    """The worker's read of ONE Keeta shop — `{spus, choiceGroups}` — → items.

    An spu is on sale at `status == 1`. Its sizes are the skus of the choice
    groups its first sku offers (`choiceGroupIdList`); a choice group is shared
    by every spu that offers it, which is why an option ref is the
    `"<groupId>:<skuId>"` pair and is planned across all its carriers. Pure."""
    payload = payload if isinstance(payload, dict) else {}
    groups = {
        str(g["id"]): g
        for g in payload.get("choiceGroups") or []
        if isinstance(g, dict) and g.get("id") is not None
    }
    items: list[PortalItem] = []
    for spu in payload.get("spus") or []:
        if not isinstance(spu, dict) or spu.get("id") is None or not spu.get("name"):
            continue
        sid = str(spu["id"])
        items.append(
            PortalItem(KEETA, PRODUCT, sid, spu["name"], spu.get("status") == 1)
        )
        skus = spu.get("skuList") or []
        group_ids = (skus[0] or {}).get("choiceGroupIdList") if skus else None
        for gid in group_ids or []:
            g = groups.get(str(gid))
            if g is None:
                continue
            for sku in g.get("choiceGroupSkuList") or []:
                if not isinstance(sku, dict) or sku.get("id") is None:
                    continue
                items.append(
                    PortalItem(
                        KEETA,
                        OPTION,
                        f"{gid}:{sku['id']}",
                        sku.get("name") or "",
                        sku.get("status") == 1,
                        parent_ref=sid,
                        parent_name=spu["name"],
                        group_ref=str(gid),
                    )
                )
    return items


def _norm(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("en") or ""
    return " ".join(str(value or "").strip().lower().split())


def parse_deliveroo_availability(
    menu: Any, draft: Any
) -> tuple[list[PortalItem], list[str]]:
    """Deliveroo's live availability → items. Pure.

    `menu` is the webrom `/rom/{id}/menu`: every product (in `top_level`
    categories) and every choice (in the one non-top-level "Modifiers"
    category) with its `status` — ACTIVE is on sale, UNAVAILABLE ("Sold out
    today") and NOT_OFFERED ("Off the menu") are not. It does not say which
    product offers which choice; the self-serve `draft` does (an ITEM's
    `modifier_ids` → the modifier's `item_ids` → CHOICE items), matched to the
    webrom items by name — the draft and the published menu share names, not
    ids. A name that is not exactly one webrom item is noted, not guessed. A
    choice's ref is its webrom id, so a choice shared by many products is one
    ref with many carriers, which is what the planner's shared-ref rule needs.
    """
    products: dict[str, list[dict]] = defaultdict(list)
    choices: dict[str, list[dict]] = defaultdict(list)
    seen: set[tuple[str, bool]] = set()
    cats = menu.get("categories") if isinstance(menu, dict) else None
    for cat in cats or []:
        if not isinstance(cat, dict):
            continue
        top = bool(cat.get("top_level", True))
        for it in cat.get("items") or []:
            if not isinstance(it, dict) or it.get("id") is None or not it.get("name"):
                continue
            key = (str(it["id"]), top)
            if key in seen:  # one item listed in two categories
                continue
            seen.add(key)
            (products if top else choices)[_norm(it["name"])].append(it)

    def on(it: dict) -> bool:
        return str(it.get("status") or "").upper() == "ACTIVE"

    items: list[PortalItem] = []
    notes: list[str] = []
    for group in products.values():
        for p in group:
            items.append(PortalItem(DELIVEROO, PRODUCT, str(p["id"]), p["name"], on(p)))

    dmenu = (draft or {}).get("menu") if isinstance(draft, dict) else None
    dmenu = dmenu if isinstance(dmenu, dict) else {}
    ditems = {i.get("id"): i for i in dmenu.get("items") or [] if isinstance(i, dict)}
    mods = {m.get("id"): m for m in dmenu.get("modifiers") or [] if isinstance(m, dict)}
    carried: set[tuple[str, str]] = set()
    for d in ditems.values():
        if d.get("type") == "CHOICE" or not d.get("modifier_ids"):
            continue
        name = _norm(d.get("name"))
        matches = products.get(name) or []
        if len(matches) != 1:
            if len(matches) > 1:
                notes.append(f"{name!r} is {len(matches)} live items; sizes not read")
            continue
        parent = matches[0]
        for mid in d.get("modifier_ids") or []:
            mod = mods.get(mid) or {}
            for cid in mod.get("item_ids") or []:
                cname = _norm((ditems.get(cid) or {}).get("name"))
                live = choices.get(cname) or []
                if len(live) != 1:
                    notes.append(
                        f"{parent['name']} · {cname!r}: "
                        + ("not on the live menu" if not live else "ambiguous")
                    )
                    continue
                c = live[0]
                if (str(parent["id"]), str(c["id"])) in carried:
                    continue
                carried.add((str(parent["id"]), str(c["id"])))
                items.append(
                    PortalItem(
                        DELIVEROO,
                        OPTION,
                        str(c["id"]),
                        c["name"],
                        on(c),
                        parent_ref=str(parent["id"]),
                        parent_name=parent["name"],
                        group_ref=str(mid),
                    )
                )
    return items, notes


def deliveroo_unavailable_sets(menu: Any) -> tuple[set[str], set[str]]:
    """Pure: the ids the webrom menu has as Sold out today and Off the menu."""
    unavailable: set[str] = set()
    not_offered: set[str] = set()
    for cat in (menu or {}).get("categories") or []:
        for it in (cat or {}).get("items") or []:
            if not isinstance(it, dict) or it.get("id") is None:
                continue
            status = str(it.get("status") or "").upper()
            if status == "UNAVAILABLE":
                unavailable.add(str(it["id"]))
            elif status == "NOT_OFFERED":
                not_offered.add(str(it["id"]))
    return unavailable, not_offered


def deliveroo_target_sets(
    menu: Any, changes: Iterable[Change]
) -> tuple[list[str], list[str]]:
    """Pure: the full (Sold out today, Off the menu) lists to PUT — the read's
    own, with each change applied. On = out of both. Off = Sold out today when
    MM has a back-in-stock time, else Off the menu (a standing hold, which
    Deliveroo does not lift overnight); the next tick re-asserts either way."""
    unavailable, not_offered = deliveroo_unavailable_sets(menu)
    for c in changes:
        unavailable.discard(c.ref)
        not_offered.discard(c.ref)
        if not c.available:
            (unavailable if c.until is not None else not_offered).add(c.ref)
    return sorted(unavailable), sorted(not_offered)


# ── Writers (no DB session held) ──────────────────────────────────────────────


def noon_minutes(until: datetime | None, now: datetime) -> int:
    """How long a noon OOS should last: to MM's own back-in-stock time when it
    has one, else a standing day the next tick re-asserts."""
    if until is None:
        return NOON_STANDING_OOS_MINUTES
    minutes = math.ceil((until - now).total_seconds() / 60)
    return max(1, min(minutes, NOON_STANDING_OOS_MINUTES))


async def write_careem(
    plan: ChannelPlan,
    session: Any,
    ids: tuple[str, str, str],
    groups: dict[str, dict],
    *,
    options_live: bool,
) -> None:
    from app.services.providers import careem_provider as cp

    company, brand, outlet = ids
    for c in plan.changes:
        if c.kind != PRODUCT:
            continue
        try:
            await cp.provider.update_product(
                session,
                company,
                brand,
                outlet,
                c.ref,
                status="ACTIVE" if c.available else "INACTIVE",
            )
            plan.applied.append(c.describe())
        except Exception as exc:  # noqa: BLE001 — one item must not stop the rest
            plan.write_errors.append(f"{c.describe()}: {exc}")
    by_group: dict[str, dict[str, str]] = defaultdict(dict)
    labels: dict[str, list[str]] = defaultdict(list)
    for c in plan.changes:
        if c.kind == OPTION and c.group_ref:
            by_group[c.group_ref][c.ref] = "ACTIVE" if c.available else "INACTIVE"
            labels[c.group_ref].append(c.describe())
    if by_group and not options_live:
        plan.skipped.extend(
            f"dry run (needs {CAREEM_OPTIONS_TOKEN}): {d}"
            for ds in labels.values()
            for d in ds
        )
        return
    for gid, statuses in by_group.items():
        group = groups.get(gid)
        if group is None:
            plan.write_errors.append(f"careem group {gid} not read this tick")
            continue
        try:
            await cp.provider.set_customization_option_statuses(
                session, company, brand, outlet, group, statuses
            )
            plan.applied.extend(labels[gid])
        except Exception as exc:  # noqa: BLE001
            plan.write_errors.append(f"careem group {gid}: {exc}")


async def write_noon(plan: ChannelPlan, session: Any, outlet_code: str) -> None:
    from app.services.providers import noon_provider as np

    now = datetime.now(timezone.utc)
    batches: dict[int, list[Change]] = defaultdict(list)
    for c in plan.changes:
        batches[0 if c.available else noon_minutes(c.until, now)].append(c)
    for minutes, changes in batches.items():
        try:
            await np.provider.set_outlet_items_oos(
                session,
                outlet_code=outlet_code,
                item_codes=sorted({c.ref for c in changes}),
                minutes=minutes,
            )
            plan.applied.extend(c.describe() for c in changes)
        except Exception as exc:  # noqa: BLE001
            plan.write_errors.extend(f"{c.describe()}: {exc}" for c in changes)


async def write_deliveroo(
    plan: ChannelPlan, session: Any, auth: tuple[str, str], menu: Any
) -> None:
    """One PUT of the outlet's whole unavailable list, built on this tick's read
    (`menu`), so an item this loop does not plan keeps the state it has."""
    from app.services.providers import deliveroo_provider as dp

    restaurant_id, token = auth
    unavailable, not_offered = deliveroo_target_sets(menu, plan.changes)
    try:
        await dp.provider.webrom_set_unavailable(
            session,
            restaurant_id,
            token,
            unavailable=unavailable,
            not_offered=not_offered,
        )
        plan.applied.extend(c.describe() for c in plan.changes)
    except Exception as exc:  # noqa: BLE001
        plan.write_errors.extend(f"{c.describe()}: {exc}" for c in plan.changes)


# ── One branch, one tick ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class _BranchRef:
    """Plain fields snapshotted off the DB so no ORM object outlives its session."""

    branch_id: uuid.UUID
    branch_name: str
    outlets: dict[str, tuple[str | None, str | None, str | None]]


async def direct_portal_branches(db: AsyncSession) -> list[_BranchRef]:
    """Active branches with no Foodics behind them and an active map to at least
    one of `CHANNELS` — DSO today."""
    rows = (
        await db.execute(
            select(Branch, AggregatorBranchMap)
            .join(AggregatorBranchMap, AggregatorBranchMap.branch_id == Branch.id)
            .where(
                Branch.is_active.is_(True),
                AggregatorBranchMap.is_active.is_(True),
                AggregatorBranchMap.channel.in_(CHANNELS),
            )
            .options(selectinload(Branch.foodics_map))
        )
    ).all()
    out: dict[uuid.UUID, _BranchRef] = {}
    for branch, m in rows:
        if branch.has_foodics:
            continue
        ref = out.setdefault(branch.id, _BranchRef(branch.id, branch.name, {}))
        ref.outlets[m.channel] = (
            m.external_company_id,
            m.external_brand_id,
            m.external_outlet_id,
        )
    return list(out.values())


async def _load_session(db: AsyncSession, channel: str) -> Any:
    from app.services.aggregators.menu_readers import _session_for
    from app.services.providers import (
        careem_provider,
        deliveroo_provider,
        noon_provider,
    )

    provider = {
        CAREEM: careem_provider,
        NOON: noon_provider,
        DELIVEROO: deliveroo_provider,
    }[channel].provider
    return await _session_for(db, channel, provider)


async def read_deliveroo(
    session: Any, outlet_id: str
) -> tuple[list[PortalItem], list[str], dict[str, Any]]:
    """Deliveroo's live availability for one outlet: the webrom menu (statuses)
    and the self-serve draft serving it (which product offers which size).
    Returns the items, notes on what could not be matched, and what the writer
    needs (`auth`, the `menu` read). Either read failing fails the channel —
    without the draft every size is unknown, and nothing is written blind."""
    from app.services.providers import deliveroo_provider as dp

    rid, drn, token = await dp.provider.webrom_logon(session, outlet_id)
    menu = await dp.provider.webrom_menu(session, rid, token)
    draft = await dp.provider.selfserve_draft_for_branch(session, drn)
    if draft is None:
        raise AggregatorUnavailableError(
            f"no Deliveroo self-serve draft serves branch {drn}"
        )
    items, notes = parse_deliveroo_availability(menu, draft)
    if not any(it.kind == PRODUCT for it in items):
        raise AggregatorUnavailableError("deliveroo live menu read back empty")
    return items, notes, {"auth": (rid, token), "menu": menu}


async def plan_branch(
    ref: _BranchRef, *, channels: Iterable[str] = (CAREEM, NOON, DELIVEROO)
) -> tuple[list[ChannelPlan], dict[str, Any]]:
    """Read every API-readable portal of one branch and plan it. Returns the
    plans and what the writers need (sessions, ids, Careem groups). Keeta is
    planned by the worker's own read (`plan_keeta_shop`), not here."""
    channels = [c for c in channels if c in ref.outlets]
    sessions: dict[str, Any] = {}
    errors: dict[str, str] = {}
    # Phase 1 — sessions on a short session, then release it.
    async with SchedulerSessionFactory() as db:
        for ch in channels:
            if ch in (CAREEM, NOON, DELIVEROO):
                try:
                    sessions[ch] = await _load_session(db, ch)
                except Exception as exc:  # noqa: BLE001
                    errors[ch] = f"session: {exc}"

    # Phase 2 — the portals' ACTUAL state, no DB session held.
    items: dict[str, list[PortalItem]] = {}
    skipped: dict[str, list[str]] = {}
    context: dict[str, Any] = {"sessions": sessions, "careem_groups": {}}
    if CAREEM in sessions:
        company, brand, outlet = ref.outlets[CAREEM]
        try:
            items[CAREEM], context["careem_groups"] = await read_careem(
                sessions[CAREEM], company or "", brand or "", outlet or ""
            )
            context["careem_ids"] = (company, brand, outlet)
        except Exception as exc:  # noqa: BLE001
            errors[CAREEM] = f"read: {exc}"
    if NOON in sessions:
        outlet_code = ref.outlets[NOON][2] or ""
        try:
            from app.services.providers import noon_provider as np

            details = await np.provider.get_outlet_details(sessions[NOON], outlet_code)
            items[NOON], skipped[NOON] = parse_noon_outlet_menu(details)
            context["noon_outlet"] = outlet_code
            if not items[NOON]:
                raise AggregatorUnavailableError("noon outlet menu read back empty")
        except Exception as exc:  # noqa: BLE001
            items.pop(NOON, None)
            errors[NOON] = f"read: {exc}"
    if DELIVEROO in sessions:
        try:
            (
                items[DELIVEROO],
                skipped[DELIVEROO],
                context["deliveroo"],
            ) = await read_deliveroo(
                sessions[DELIVEROO], ref.outlets[DELIVEROO][2] or ""
            )
        except Exception as exc:  # noqa: BLE001
            items.pop(DELIVEROO, None)
            errors[DELIVEROO] = f"read: {exc}"

    # Phase 3 — match + desired, on a fresh short session.
    plans: list[ChannelPlan] = []
    async with SchedulerSessionFactory() as db:
        desired = await desired_state(db, ref.branch_id)
        for ch in channels:
            if ch in errors or ch not in items:
                plans.append(ChannelPlan(ch, error=errors.get(ch, "not read")))
                continue
            resolution = await resolve(db, ch, items[ch])
            plan = plan_channel(
                ch,
                items[ch],
                resolution,
                desired,
                direction_off_only=off_only(),
                off_when_sizes_out=ch == DELIVEROO,
            )
            plan.skipped.extend(skipped.get(ch, []))
            plans.append(plan)
    return plans, context


async def apply_plans(plans: list[ChannelPlan], context: dict[str, Any]) -> None:
    """Write the live channels' changes. No DB session held."""
    tokens = live_tokens()
    for plan in plans:
        plan.live = plan.channel in tokens and plan.channel in (CAREEM, NOON, DELIVEROO)
        if plan.error or not plan.changes or not plan.live:
            continue
        if plan.channel == CAREEM:
            await write_careem(
                plan,
                context["sessions"][CAREEM],
                context["careem_ids"],
                context["careem_groups"],
                options_live=CAREEM_OPTIONS_TOKEN in tokens,
            )
        elif plan.channel == NOON:
            await write_noon(plan, context["sessions"][NOON], context["noon_outlet"])
        elif plan.channel == DELIVEROO:
            await write_deliveroo(
                plan,
                context["sessions"][DELIVEROO],
                context["deliveroo"]["auth"],
                context["deliveroo"]["menu"],
            )


# ── Keeta: planned on the worker's own read ───────────────────────────────────


async def plan_keeta_shop(
    db: AsyncSession, *, shop_id: str, payload: dict[str, Any]
) -> tuple[ChannelPlan, dict[str, Any]]:
    """Plan one Keeta shop from the worker's fresh in-page read, and the writes
    the worker should make: `{spu: {id: 0|1}, choice_skus: [{group_id, sku_id,
    status}], dry_run}`. Called from the worker's push-token route, so the read
    and the write happen in the one browser run with nothing stale between."""
    branch_id = (
        await db.execute(
            select(AggregatorBranchMap.branch_id).where(
                AggregatorBranchMap.channel == KEETA,
                AggregatorBranchMap.external_outlet_id == str(shop_id),
                AggregatorBranchMap.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()
    if branch_id is None:
        raise AggregatorUnavailableError(f"keeta shop {shop_id} is not mapped")
    items = parse_keeta_shop_menu(payload)
    desired = await desired_state(db, branch_id)
    resolution = await resolve(db, KEETA, items)
    plan = plan_channel(
        KEETA, items, resolution, desired, direction_off_only=off_only()
    )
    guard_keeta_min_selection(
        plan,
        items,
        keeta_group_minimums(payload),
        mapped=set(resolution.products),
    )
    plan.live = is_live(KEETA)
    writes: dict[str, Any] = {"spu": {}, "choice_skus": [], "dry_run": not plan.live}
    # Sizes going on before sizes going off: a group that swaps its one
    # available size never passes through zero, which Keeta refuses.
    for c in sorted(plan.changes, key=lambda c: not c.available):
        status = 1 if c.available else 0
        if c.kind == PRODUCT:
            writes["spu"][c.ref] = status
        else:
            group_id, _, sku_id = c.ref.partition(":")
            writes["choice_skus"].append(
                {"group_id": group_id, "sku_id": sku_id, "status": status}
            )
    return plan, writes


def keeta_group_minimums(payload: Any) -> dict[str, int]:
    """Each choice group's `minNumber` from the worker's read. Pure."""
    payload = payload if isinstance(payload, dict) else {}
    out: dict[str, int] = {}
    for g in payload.get("choiceGroups") or []:
        if not isinstance(g, dict) or g.get("id") is None:
            continue
        try:
            out[str(g["id"])] = int(g["minNumber"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def guard_keeta_min_selection(
    plan: ChannelPlan,
    items: list[PortalItem],
    group_min: dict[str, int],
    *,
    mapped: set[str],
) -> None:
    """Keep Keeta's writes inside its minimum-selection rule. Pure, in place.

    Keeta refuses a size write that leaves a choice group with fewer available
    sizes than the group's `minNumber` (107000602 "Total available options
    cannot be less than the minimum selections allowed"), so the last size of
    a product could never be written off: from 2026-12-16 every run failed on
    Kinder Cookies · 3 Pieces and the size stayed on sale on Keeta while MM
    had it out. A group the plan would leave short is "starved", and then:

    * enough of its "off" writes are dropped to keep `minNumber` sizes on, so
      every write the worker sends is one Keeta accepts;
    * every matched product carrying it is taken off (or left off, and an "on"
      for it is dropped) — with every size out nothing on it can be bought,
      which is what the size writes were for. `plan_channel` already counts an
      off product whose sizes are all out as in sync, so this does not flap.

    A group whose `minNumber` the read did not carry is taken to need one: the
    groups this loop writes are sizes, which a customer must pick.
    """
    final: dict[str, dict[str, bool]] = defaultdict(dict)
    current: dict[str, bool] = {}
    carriers: dict[str, list[PortalItem]] = defaultdict(list)
    spus: dict[str, PortalItem] = {}
    for it in items:
        if it.kind == PRODUCT:
            spus[it.ref] = it
        elif it.group_ref is not None:
            final[it.group_ref].setdefault(it.ref, it.available)
            current.setdefault(it.ref, it.available)
            carriers[it.group_ref].append(it)
    for c in plan.changes:
        if c.kind == OPTION and c.group_ref is not None:
            final[c.group_ref][c.ref] = c.available

    starved: dict[str, int] = {}
    for gid, skus in final.items():
        need = group_min.get(gid, 1)
        if need > 0 and sum(skus.values()) < need:
            starved[gid] = need
    if not starved:
        return

    # 1. Drop the "off" writes Keeta would refuse, keeping `need` sizes on
    #    (the first ones in the portal's order, so every tick keeps the same).
    for gid, need in starved.items():
        keep_on = max(0, need - sum(final[gid].values()))
        for c in [c for c in plan.changes if c.kind == OPTION and c.group_ref == gid]:
            if keep_on == 0:
                break
            if not c.available and current.get(c.ref):
                plan.changes.remove(c)
                plan.skipped.append(
                    f"{c.describe()} — kept on: Keeta needs {need} size(s) "
                    "available in the group; the product goes off instead"
                )
                keep_on -= 1

    # 2. The products carrying a starved group go off, and stay off.
    off: dict[str, str] = {}
    for gid in starved:
        for it in carriers[gid]:
            if it.parent_ref in mapped:
                off.setdefault(it.parent_ref, it.parent_name or it.parent_ref)
    for ref in off:
        for bucket in (plan.changes, plan.held):
            for c in [
                c for c in bucket if c.kind == PRODUCT and c.ref == ref and c.available
            ]:
                # Off on the portal is the right answer (see `plan_channel`).
                bucket.remove(c)
                plan.in_sync += 1
        spu = spus.get(ref)
        if spu is None or not spu.available:
            continue
        if any(c.kind == PRODUCT and c.ref == ref for c in plan.changes):
            continue
        plan.in_sync -= 1
        plan.changes.append(
            Change(
                channel=KEETA,
                kind=PRODUCT,
                ref=ref,
                name=spu.name,
                available=False,
                reason="every size out in MM (Keeta keeps one size on)",
            )
        )


async def _queue_keeta(refs: list[_BranchRef]) -> int:
    """Ask the worker to reconcile each mapped Keeta shop. Latest ask wins (the
    queue's pending-row index), so a slow worker never piles them up."""
    from app.services.aggregators import worker_commands

    queued = 0
    async with SchedulerSessionFactory() as db:
        for ref in refs:
            shop = (ref.outlets.get(KEETA) or (None, None, None))[2]
            if not shop:
                continue
            await worker_commands.queue(
                db,
                channel=KEETA,
                kind=worker_commands.KEETA_ITEM_STATUS,
                branch_id=ref.branch_id,
                external_shop_id=shop,
                desired="reconcile",
            )
            queued += 1
        # This loop owns the session; nothing else will commit it.
        await db.commit()
    return queued


# ── Reporting ─────────────────────────────────────────────────────────────────


def render(branch_name: str, plans: list[ChannelPlan]) -> str:
    """A plain-text report of one branch's plans (the dry-run log and script)."""
    lines = [f"== {branch_name} =="]
    for p in plans:
        s = p.summary()
        lines.append(
            f"-- {p.channel}: "
            + (
                f"ERROR {p.error}"
                if p.error
                else (
                    f"{s['in_sync']} in sync, {s['to_off']} to take off, "
                    f"{s['to_on']} to put on, {s['held_on']} held (off_only), "
                    f"{s['unmapped']} unmatched, {s['conflicts']} conflicts"
                    + (" [LIVE]" if p.live else " [dry run]")
                )
            )
        )
        for c in sorted(p.changes, key=lambda c: (c.available, c.describe())):
            lines.append(f"   {c.describe()}")
        for c in p.held:
            lines.append(f"   HELD {c.describe()}")
        for conflict in p.conflicts:
            lines.append(
                f"   CONFLICT {conflict['name']} [{conflict['ref']}]: on for "
                f"{conflict['on_for']}, off for {conflict['off_for']}"
            )
        for it in p.unmapped:
            where = f"{it.parent_name} · {it.name}" if it.parent_name else it.name
            lines.append(f"   UNMATCHED {it.kind} {where} [{it.ref}]")
        for note in p.skipped:
            lines.append(f"   SKIPPED {note}")
        for note in p.applied:
            lines.append(f"   APPLIED {note}")
        for note in p.write_errors:
            lines.append(f"   WRITE ERROR {note}")
    return "\n".join(lines)


# ── The loop ──────────────────────────────────────────────────────────────────

_last_keeta_queue: float | None = None


async def sweep_once(*, write: bool = True) -> dict[str, list[dict[str, Any]]]:
    """One pass over every direct-portal branch. `write=False` plans only (the
    operator script). Returns per-branch summaries — `{}` when the loop is off
    or another worker holds the lock."""
    global _last_keeta_queue
    if not settings.PORTAL_AVAILABILITY_RECONCILE_ENABLED and write:
        return {}
    async with advisory_lock.held(
        _ADVISORY_LOCK_KEY, name="portal availability reconcile"
    ) as mine:
        if not mine:
            return {}
        async with SchedulerSessionFactory() as db:
            refs = await direct_portal_branches(db)
        out: dict[str, list[dict[str, Any]]] = {}
        for ref in refs:
            # Per branch, so one branch's outage does not cost the others.
            try:
                plans, context = await plan_branch(ref)
                if write:
                    await apply_plans(plans, context)
            except Exception:  # noqa: BLE001 — one branch must not end the pass
                logger.exception(
                    "portal availability: reconcile failed for %s", ref.branch_name
                )
                continue
            if any(p.changes or p.held or p.conflicts or p.error for p in plans):
                logger.info(
                    "portal availability plan\n%s", render(ref.branch_name, plans)
                )
            out[ref.branch_name] = [p.summary() for p in plans]
        now = asyncio.get_running_loop().time()
        if write and (
            _last_keeta_queue is None or now - _last_keeta_queue >= KEETA_EVERY_SECONDS
        ):
            if any(KEETA in r.outlets for r in refs):
                await _queue_keeta(refs)
            _last_keeta_queue = now
        return out


async def run_forever() -> None:
    """The loop. Cancelled on shutdown; never allowed to die on an exception."""
    tick = settings.PORTAL_AVAILABILITY_RECONCILE_TICK_SECONDS
    logger.info("portal availability reconcile started (every %ss)", tick)
    while True:
        try:
            # Sleeps first: boot is the busiest moment the process has.
            await asyncio.sleep(background.jittered(tick))
            await heartbeat.beat("portal_availability")
            await sweep_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — one bad tick must not stop them all
            logger.exception("portal availability reconcile tick failed")
