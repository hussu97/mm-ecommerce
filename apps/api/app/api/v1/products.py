from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cache_get, cache_set
from app.core.deps import (
    browsing_branch,
    browsing_branch_ids,
    get_current_active_user,
    get_db,
    get_db_lazy,
    get_optional_user,
)
from app.core.exceptions import BadRequestError, ForbiddenError, NotFoundError
from app.core.permissions import ensure, require, require_any
from app.models.branch import Branch
from app.models.menu import BranchModifierOption, BranchProduct
from app.models.modifier import ModifierOption
from app.models.product import Product
from app.models.user import User
from app.schemas.product import (
    ProductCostResponse,
    ProductCreate,
    ProductModifierLink,
    ProductModifierLinkUpdate,
    ProductResponse,
    ProductUpdate,
)
from app.services import audit_service, indexnow_service, storefront_cache
from app.services.catalog import (
    availability_service,
    catalogue_cache,
    product_cost_service,
    product_service,
)
from app.services.grubops import grubops_service
from app.services.inventory import access_service

logger = logging.getLogger(__name__)

router = APIRouter()

# 30 min, not 5: `_invalidate_catalogue_caches()` (below) fires on every product
# edit and the categories module also busts `products:featured:*` on a category
# edit, so this TTL never gates a real change — it only bounds staleness when
# nothing moved. Featured/cart-addon lists change a few times a day, so 5 min
# was ~12 needless recomputes/hour each. Client caching is `_PUBLIC_CACHE_CONTROL`
# (60s), separate from this.
_FEATURED_TTL = 1800


def _branch_cache_token(
    branch: uuid.UUID | None, branch_ids: list[uuid.UUID] | None
) -> str:
    """A stable cache-key fragment for who this catalogue answer is for.

    The priority set wins when present: its union is what the answer reflects,
    and it is order-independent, so the ids are sorted to collapse two pins with
    the same serving branches onto one entry. Falls back to the single browsing
    branch, then to the whole-estate 'any'.
    """
    if branch_ids:
        return "set:" + ",".join(sorted(str(b) for b in branch_ids))
    return str(branch or "any")


async def _invalidate_catalogue_caches() -> None:
    """
    Retire what a product edit can have changed.

    Not only the featured list: whether a category is listed at all depends on
    whether it still has something to sell on that channel, so flipping the
    last item in "Juices" off the register has to retire the register's
    category list too. Otherwise the chip survives its own contents for the
    rest of the TTL and the cashier taps into an empty grid.
    """
    await catalogue_cache.retire()


class ProductListResponse(BaseModel):
    items: list[ProductResponse]
    total: int
    page: int
    per_page: int
    pages: int


@router.get("", response_model=ProductListResponse)
async def list_products(
    category: list[str] | None = Query(None, description="Filter by category slug"),
    search: str | None = Query(None, description="Search by product name"),
    featured: bool | None = Query(None, description="Filter featured products"),
    sort: str = Query(
        "newest",
        description=(
            "Sort order: newest|oldest|price_asc|price_desc|name|category; staff "
            "with catalogue.recipes.read also cost_asc|cost_desc|cost_pct_asc|"
            "cost_pct_desc"
        ),
    ),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=2000),
    include_inactive: bool = Query(False),
    is_active: bool | None = Query(None),
    include_unavailable: bool = Query(
        False,
        description=(
            "Also list website products that are sold out at every kitchen. "
            "For the sitemap and prerendering, which enumerate product pages; "
            "a shopper's catalogue leaves it off. Never widens the channel, "
            "active or category rules."
        ),
    ),
    channel: Literal["web", "pos", "all"] = Query(
        "web",
        description=(
            "Which catalogue to list. 'web' is the storefront and is the "
            "default so POS-only items can never leak onto the website by a "
            "forgotten parameter; the terminal asks for 'pos'."
        ),
    ),
    branch: uuid.UUID | None = Depends(browsing_branch),
    branch_ids: list[uuid.UUID] | None = Depends(browsing_branch_ids),
    db: AsyncSession = Depends(get_db),
    viewer: User | None = Depends(get_optional_user),
):
    """List products with filtering, search, and pagination."""
    # The counter and inactive catalogue are staff-facing. A customer must not
    # be able to turn a UI filter into a visibility bypass by changing query
    # parameters in their browser.
    is_catalogue_staff = bool(viewer and (viewer.is_staff or viewer.is_admin))
    if channel != "web" and not is_catalogue_staff:
        raise ForbiddenError("Staff access is required for the POS catalogue")
    if not is_catalogue_staff:
        include_inactive = False
        is_active = True
    if sort in product_cost_service.COST_SORTS:
        # Inline, not a route dependency: only these sort values need it, and
        # an ordering by cost discloses cost, so it takes the permission that
        # reads it (`/products/costs`). The storefront never sends them.
        if viewer is None:
            raise ForbiddenError("Staff access is required to sort by cost")
        ensure(viewer, "catalogue.recipes.read")

    items, total = await product_service.get_all(
        db,
        category_slugs=category,
        search=search,
        featured=featured,
        sort=sort,
        page=page,
        per_page=per_page,
        include_inactive=include_inactive,
        is_active=is_active,
        channel=channel,
        staff=is_catalogue_staff,
        include_unavailable=include_unavailable,
        branch_id=branch,
        branch_ids=branch_ids,
    )
    pages = max(1, (total + per_page - 1) // per_page)
    return ProductListResponse(
        items=items, total=total, page=page, per_page=per_page, pages=pages
    )


#: CDN caching for these public, cacheable product lists (WP5, F-OPS-3).
_PUBLIC_CACHE_CONTROL = "public, max-age=60, stale-while-revalidate=600"


@router.get("/featured", response_model=list[ProductResponse])
async def list_featured(
    response: Response,
    limit: int = Query(8, ge=1, le=50),
    branch: uuid.UUID | None = Depends(browsing_branch),
    branch_ids: list[uuid.UUID] | None = Depends(browsing_branch_ids),
    db: AsyncSession = Depends(get_db_lazy),
):
    """Get featured products."""
    response.headers["Cache-Control"] = _PUBLIC_CACHE_CONTROL
    # The branch is part of the key, not a variation the key ignores. Two
    # kitchens have two answers here, and one cache entry serving both would
    # put whichever was asked for first in front of every shopper for the TTL.
    # The priority set is part of it too: the union over one pin's branches is a
    # different answer from another's, and from the whole-estate union.
    cache_key = f"products:featured:{limit}:{_branch_cache_token(branch, branch_ids)}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    result = await product_service.get_featured(
        db, limit=limit, branch_id=branch, branch_ids=branch_ids
    )
    await cache_set(
        cache_key,
        [r.model_dump(mode="json") for r in result],
        ttl=_FEATURED_TTL,
    )
    return result


@router.get("/cart-addons", response_model=list[ProductResponse])
async def list_cart_addons(
    response: Response,
    limit: int = Query(8, ge=1, le=20),
    branch: uuid.UUID | None = Depends(browsing_branch),
    branch_ids: list[uuid.UUID] | None = Depends(browsing_branch_ids),
    db: AsyncSession = Depends(get_db_lazy),
):
    """
    Products the cart offers as add-ons.

    Declared above `/{slug}` deliberately: FastAPI matches in order, and below
    it this path would be read as a product whose slug is "cart-addons".
    """
    response.headers["Cache-Control"] = _PUBLIC_CACHE_CONTROL
    cache_key = (
        f"products:cart_addons:{limit}:{_branch_cache_token(branch, branch_ids)}"
    )
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached

    result = await product_service.get_cart_addons(
        db, limit=limit, branch_id=branch, branch_ids=branch_ids
    )
    await cache_set(
        cache_key,
        [r.model_dump(mode="json") for r in result],
        ttl=_FEATURED_TTL,
    )
    return result


# ─── Per-branch availability ──────────────────────────────────────────────────


class BranchProductResponse(BaseModel):
    branch_id: uuid.UUID
    product_id: uuid.UUID
    is_in_stock: bool
    is_active: bool
    price: Decimal | None = None
    #: When it comes back, or null for "until somebody puts it back". Only
    #: meaningful while `is_in_stock` is false — the column is cleared on the
    #: way back in, and a CHECK refuses a row that is available and still
    #: counting down.
    out_of_stock_until: datetime | None = None
    #: Who has it off sale: "staff", "auto" (a produced good in its active
    #: recipe ran out at this branch), or null while on sale. Additive.
    unavailable_source: Literal["staff", "auto"] | None = None
    #: A person put an auto-off row back on sale; the system leaves it alone
    #: until every trigger item is back above zero.
    staff_override_until_restock: bool = False

    model_config = {"from_attributes": True}


class SetAvailabilityRequest(BaseModel):
    branch_id: uuid.UUID
    is_in_stock: bool | None = None
    is_active: bool | None = None
    #: A branch-specific price; null leaves the catalogue price in force.
    price: Decimal | None = Field(None, ge=0)
    #: How long a stockout lasts: `one_hour`, `end_of_day` or `indefinite`.
    #: The same three words the register sends, because they are the same three
    #: answers and a console that invented a fourth would be describing a state
    #: no terminal can produce or explain.
    duration: str = availability_service.DURATION_INDEFINITE


@router.get("/availability", response_model=list[BranchProductResponse])
async def list_all_branch_availability(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("catalogue.manage")),
):
    """
    Every branch override in the estate, for the console's product list.

    One call rather than one per product: these tables are exception-only, so
    the whole answer is a few dozen rows however large the catalogue gets, and
    the list needs all of them at once to draw a column.

    **Declared up here, above `/{slug}`, and not down with the rest of the
    availability section.** FastAPI matches in declaration order, so this route
    sitting beside its siblings was read as a product whose slug is
    "availability" and answered 404 to every caller — while its two-segment
    neighbour `/availability/{branch_id}` was unaffected, which is exactly what
    made the difference easy to miss. Its models come with it, because a
    decorator cannot name a class defined below it.
    """
    rows = (await db.execute(select(BranchProduct))).scalars().all()
    return [BranchProductResponse.model_validate(r) for r in rows]


class BranchModifierOptionResponse(BaseModel):
    branch_id: uuid.UUID
    modifier_option_id: uuid.UUID
    is_in_stock: bool
    #: When it comes back, or null for "until somebody puts it back". Only
    #: meaningful while `is_in_stock` is false — the same convention as
    #: `BranchProductResponse`.
    out_of_stock_until: datetime | None = None
    #: "staff", "auto", or null while on sale — as `BranchProductResponse`.
    unavailable_source: Literal["staff", "auto"] | None = None
    staff_override_until_restock: bool = False

    model_config = {"from_attributes": True}


@router.get("/modifier-availability", response_model=list[BranchModifierOptionResponse])
async def list_all_modifier_availability(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("catalogue.manage")),
):
    """
    Every modifier-option override in the estate, for the console.

    The option-level twin of `/availability`: `branch_modifier_options` is
    exception-only too, so one call returns the whole picture — which the
    product list needs to say "5 of 8 fillings in stock at this branch" and the
    edit screen needs to draw its per-option, per-branch grid. Declared above
    `/{slug}` for the same reason `/availability` is: a one-segment GET would
    otherwise be read as a product whose slug is "modifier-availability".
    """
    rows = (await db.execute(select(BranchModifierOption))).scalars().all()
    return [BranchModifierOptionResponse.model_validate(r) for r in rows]


#: A page of the console's product list at its largest (W8).
_MAX_COST_IDS = 2000


@router.get("/costs", response_model=list[ProductCostResponse])
async def product_costs(
    ids: list[uuid.UUID] = Query(..., description="Product ids (repeat the param)"),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("catalogue.recipes.read")),
):
    """
    Recipe cost against price for the given products — product-level for a
    product without options, per option (with the product's base) for one with.

    The console asks once per page of its product list, with that page's ids,
    so the cost never rides on the public `/products` response. A fixed handful
    of queries however many ids (`product_cost_service`). Declared above
    `/{slug}` so it is not read as a product called "costs".
    """
    if len(ids) > _MAX_COST_IDS:
        raise BadRequestError(f"At most {_MAX_COST_IDS} products per request")
    rows = await product_cost_service.product_costs(db, list(dict.fromkeys(ids)))
    return [
        ProductCostResponse(
            product_id=row.product_id,
            price=float(row.price),
            consumes_stock=row.consumes_stock,
            cost=None if row.cost is None else float(row.cost),
            cost_pct=None if row.cost_pct is None else float(row.cost_pct),
            missing_recipe=row.missing_recipe,
            options=[
                {
                    "modifier_option_id": o.modifier_option_id,
                    "modifier_name": o.modifier_name,
                    "name": o.name,
                    "price": float(o.price),
                    "cost": None if o.cost is None else float(o.cost),
                    "cost_pct": None if o.cost_pct is None else float(o.cost_pct),
                }
                for o in row.options
            ],
        )
        for row in rows
    ]


#: Ceiling on a cached product page answer. Never what decides freshness: every
#: committed catalogue write retires these (`storefront_cache`, plus
#: `catalogue_cache.retire()`), and the entry is never kept past the next
#: stockout expiry (`seconds_to_next_catalogue_boundary`), so a cached answer is
#: always the one the query would give. This only bounds what nothing saw —
#: raw SQL, a Redis hiccup on the delete.
_PAGE_TTL = 300


@router.get("/{slug}", response_model=ProductResponse)
async def get_product(
    slug: str,
    branch: uuid.UUID | None = Depends(browsing_branch),
    branch_ids: list[uuid.UUID] | None = Depends(browsing_branch_ids),
    db: AsyncSession = Depends(get_db_lazy),
    viewer: User | None = Depends(get_optional_user),
):
    """
    Get a product by slug with all modifiers.

    Staff see the product whatever its channel or status; a shopper sees it
    only if it is live on the website. Without the distinction the console
    could list a counter item and then 404 trying to open it — and every
    inactive product was unreachable for editing, which is precisely when
    someone needs to reach it.

    The shopper's answer is cached in Redis, keyed like the featured list by
    who it is for (the branch or the pin's branch set). Nothing in it depends on
    *which* shopper asked — a signed-in customer and a guest get the same page —
    and the staff answer, which does differ, is never cached. A 404 is not
    cached either. Lazy DB, so a hit checks out no connection.
    """
    if viewer is not None and (viewer.is_staff or viewer.is_admin):
        return await product_service.get_by_slug_admin(db, slug)
    cache_key = f"products:page:{slug}:{_branch_cache_token(branch, branch_ids)}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached
    result = await product_service.get_by_slug(
        db, slug, branch_id=branch, branch_ids=branch_ids
    )
    ttl = await storefront_cache.seconds_to_next_catalogue_boundary(db, _PAGE_TTL)
    await cache_set(cache_key, result.model_dump(mode="json"), ttl=ttl)
    return result


def _announce(product: ProductResponse) -> None:
    """
    Tell Bing and friends this product page changed.

    Beside `_invalidate_catalogue_caches` because it is the same kind of thing —
    an external copy of this page that is now out of date — and it fails the same
    way, which is silently and without troubling the admin who clicked save. A
    product with no category has no public URL yet, so there is nothing to
    announce.
    """
    if product.category and product.category.slug:
        indexnow_service.submit_in_background(
            indexnow_service.product_urls(product.category.slug, product.slug)
        )


@router.post("", response_model=ProductResponse, status_code=status.HTTP_201_CREATED)
async def create_product(
    request: Request,
    data: ProductCreate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("catalogue.manage")),
):
    """Create a new product (admin only)."""
    result = await product_service.create(db, data)
    await _invalidate_catalogue_caches()
    _announce(result)
    await audit_service.log_action(
        db,
        action="CREATE",
        entity_type="product",
        entity_id=result.slug,
        entity_label=result.name,
        admin=admin,
        changes={"created": data.model_dump(mode="json")},
        request=request,
    )
    return result


@router.put("/{slug}", response_model=ProductResponse)
async def update_product(
    request: Request,
    slug: str,
    data: ProductUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("catalogue.manage")),
):
    """Update a product (admin only)."""
    result = await product_service.update(db, slug, data)
    await _invalidate_catalogue_caches()
    _announce(result)
    await audit_service.log_action(
        db,
        action="UPDATE",
        entity_type="product",
        entity_id=slug,
        entity_label=result.name,
        admin=admin,
        changes={"data": data.model_dump(mode="json", exclude_unset=True)},
        request=request,
    )
    return result


@router.delete("/{slug}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_product(
    request: Request,
    slug: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("catalogue.manage")),
):
    """Delete a product (admin only)."""
    await product_service.delete(db, slug)
    await _invalidate_catalogue_caches()
    await audit_service.log_action(
        db,
        action="DELETE",
        entity_type="product",
        entity_id=slug,
        entity_label=slug,
        admin=admin,
        changes={"deleted_slug": slug},
        request=request,
    )


@router.post(
    "/{slug}/modifiers",
    response_model=ProductResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_modifier(
    slug: str,
    data: ProductModifierLink,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require("catalogue.manage")),
):
    """Link a modifier to a product (admin only)."""
    # A modifier link changes the product's add-on tray and can move its "from"
    # price, both cached per branch — retire them so the storefront does not keep
    # serving the pre-link answer (F-INV-17).
    linked = await product_service.link_modifier(db, slug, data)
    await _invalidate_catalogue_caches()
    return linked


@router.put("/{slug}/modifiers/{modifier_id}", response_model=ProductResponse)
async def update_modifier_link(
    slug: str,
    modifier_id: uuid.UUID,
    data: ProductModifierLinkUpdate,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require("catalogue.manage")),
):
    """Change a linked modifier's min / max / free / unique rules (admin only)."""
    updated = await product_service.update_modifier_link(db, slug, modifier_id, data)
    # The rules are part of the cached product payload (and of what the cart
    # validates against), so retire them like a link or unlink does.
    await _invalidate_catalogue_caches()
    return updated


@router.delete("/{slug}/modifiers/{modifier_id}", response_model=ProductResponse)
async def unlink_modifier(
    slug: str,
    modifier_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require("catalogue.manage")),
):
    """Unlink a modifier from a product (admin only)."""
    unlinked = await product_service.unlink_modifier(db, slug, modifier_id)
    await _invalidate_catalogue_caches()
    return unlinked


@router.get("/availability/{branch_id}", response_model=list[BranchProductResponse])
async def list_branch_availability(
    branch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_any("pos.register.access", "catalogue.manage")),
):
    """
    Every product this branch has overridden.

    Absent means "as the catalogue says" — only differences are stored, so a
    branch that sells the standard menu has no rows here at all.
    """
    rows = (
        (
            await db.execute(
                select(BranchProduct).where(BranchProduct.branch_id == branch_id)
            )
        )
        .scalars()
        .all()
    )
    return [BranchProductResponse.model_validate(r) for r in rows]


@router.put("/{product_id}/availability", response_model=BranchProductResponse)
async def set_branch_availability(
    product_id: uuid.UUID,
    data: SetAvailabilityRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
):
    """
    Mark a product in or out of stock at one branch.

    Two callers with one meaning. The register's version of this is the "86 it"
    button — the kitchen runs out of pistachio kunafa and the cashier needs it
    off the menu at this branch within seconds, without touching the catalogue
    every other branch sells from. The console's version is the same fact
    entered by somebody who is not standing in that kitchen: a manager closing
    an item across the estate, or putting back something a terminal marked out
    last night and nobody cleared.

    Either permission opens it, and that is deliberate rather than lax. They are
    two ways of describing the same authority over the same column, and
    requiring the register's permission from a console user meant an
    administrator could see the state on their screen and not change it.

    **The stock half goes through `availability_service`, not through this
    row.** That function owns the clock — what `end_of_day` means for a shop
    trading past midnight, and the rule that putting something back clears the
    countdown as well as the flag, which a CHECK constraint enforces. Setting
    the column here would be a second implementation of a rule the register
    already has, and the two would drift.
    """
    if not (user.can("pos.products.availability") or user.can("catalogue.manage")):
        raise ForbiddenError("You do not have permission to change availability")

    branch = await db.get(Branch, data.branch_id)
    if branch is None or branch.deleted_at is not None:
        raise NotFoundError("Branch not found")
    # Either permission says what may be changed; this says where. Not waived
    # for `catalogue.manage`: the cashier role carries it, so it would let any
    # cashier switch items off at every shop. Estate-wide is a console admin or
    # a super-admin role.
    await access_service.assert_branch_access(db, user, branch.id)

    product = await db.get(Product, product_id)
    if product is None:
        raise NotFoundError("Product not found")

    if data.duration not in availability_service.DURATIONS:
        raise BadRequestError(
            f"Unknown duration {data.duration!r}. "
            f"Expected one of {', '.join(availability_service.DURATIONS)}"
        )

    if data.is_in_stock is not None:
        # Audited inside the writer (source, reason, before/after), like every
        # other availability change — so it is not logged again below.
        row = await availability_service.set_product_stock(
            db,
            branch=branch,
            product_id=product_id,
            in_stock=data.is_in_stock,
            duration=data.duration,
            actor=user,
            entity_label=f"{product.name} @ {branch.reference}",
            request=request,
        )
    else:
        row = (
            await db.execute(
                select(BranchProduct).where(
                    BranchProduct.branch_id == data.branch_id,
                    BranchProduct.product_id == product_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = BranchProduct(branch_id=data.branch_id, product_id=product_id)
            db.add(row)

    before = {
        "is_active": row.is_active,
        "price": str(row.price) if row.price is not None else None,
    }
    if data.is_active is not None:
        row.is_active = data.is_active
    if data.price is not None:
        row.price = data.price

    await db.flush()
    await db.refresh(row)

    # The website answers per branch, and its cached answers are keyed by the
    # branch that just changed.
    await catalogue_cache.retire()

    # The stock half is on the trail already (the writer logs it). What only
    # this route writes — the branch price and the per-branch listing switch —
    # is logged here, and only when it was sent: a cake that vanished from one
    # emirate's website overnight is a question with a name and a time on the
    # answer.
    if data.is_active is not None or data.price is not None:
        await audit_service.log_action(
            db,
            action="UPDATE",
            entity_type="branch_product",
            entity_id=str(row.id),
            entity_label=f"{product.name} @ {branch.reference}",
            admin=user,
            changes={
                "before": before,
                "after": {
                    "is_active": row.is_active,
                    "price": str(row.price) if row.price is not None else None,
                },
            },
            request=request,
        )

    # The aggregators are fed from the same fact. Effective availability rather
    # than the flag that was sent: this route can also deactivate the row, and
    # `availability_service` counts an inactive branch-product as unavailable —
    # pushing `is_in_stock` alone would leave a deactivated item on Talabat.
    grubops_service.push_change_in_background(
        branch_id=branch.id,
        product_ids=[product_id],
        in_stock=bool(row.is_in_stock and row.is_active),
        until=row.out_of_stock_until,
    )
    return BranchProductResponse.model_validate(row)


class SetOptionAvailabilityRequest(BaseModel):
    branch_id: uuid.UUID
    is_in_stock: bool
    #: `one_hour`, `end_of_day` or `indefinite` — the same three the register and
    #: the product-level setter use.
    duration: str = availability_service.DURATION_INDEFINITE


@router.put(
    "/modifier-options/{option_id}/availability",
    response_model=BranchModifierOptionResponse,
)
async def set_modifier_option_availability(
    option_id: uuid.UUID,
    data: SetOptionAvailabilityRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_active_user),
):
    """
    Mark one modifier option (a filling, a flavour) in or out at one branch.

    The option-level sibling of `set_branch_availability`, and the same two
    callers with one meaning: the register's "86 it" on a single filling, and a
    manager doing the same from the console without standing in that kitchen. The
    stock half goes through `availability_service.set_option_stock`, which owns
    the clock and the CHECK that a put-back clears the countdown — so this route
    never touches the column itself and cannot drift from the register.
    """
    if not (user.can("pos.products.availability") or user.can("catalogue.manage")):
        raise ForbiddenError("You do not have permission to change availability")

    branch = await db.get(Branch, data.branch_id)
    if branch is None or branch.deleted_at is not None:
        raise NotFoundError("Branch not found")
    # Either permission says what may be changed; this says where. Not waived
    # for `catalogue.manage`: the cashier role carries it, so it would let any
    # cashier switch items off at every shop. Estate-wide is a console admin or
    # a super-admin role.
    await access_service.assert_branch_access(db, user, branch.id)

    option = await db.get(ModifierOption, option_id)
    if option is None:
        raise NotFoundError("Modifier option not found")

    if data.duration not in availability_service.DURATIONS:
        raise BadRequestError(
            f"Unknown duration {data.duration!r}. "
            f"Expected one of {', '.join(availability_service.DURATIONS)}"
        )

    # Audited inside the writer, like every other availability change.
    row = await availability_service.set_option_stock(
        db,
        branch=branch,
        option_id=option_id,
        in_stock=data.is_in_stock,
        duration=data.duration,
        actor=user,
        entity_label=f"{option.name} @ {branch.reference}",
        request=request,
    )
    await db.refresh(row)

    # The website resolves a product's sellability from its options, and its
    # per-branch answers are cached by the branch that just changed.
    await catalogue_cache.retire()

    # GrubOps is fed the same fact per option (its push already speaks option ids).
    grubops_service.push_change_in_background(
        branch_id=branch.id,
        option_ids=[option_id],
        in_stock=bool(row.is_in_stock),
        until=row.out_of_stock_until,
    )
    return BranchModifierOptionResponse.model_validate(row)
