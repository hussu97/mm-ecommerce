from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.core import search as search_text
from app.core.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models.category import Category
from app.models.modifier import Modifier, ModifierOption, ProductModifier
from app.models.product import (
    BESTSELLER_LABEL,
    WEB_CHANNEL,
    Product,
    has_label,
    sells_on,
)
from app.models.tax import TaxGroup
from app.schemas.product import (
    ProductCreate,
    ProductModifierLink,
    ProductModifierLinkUpdate,
    ProductResponse,
    ProductUpdate,
)
from app.services import indexnow_service
from app.services.catalog import (
    availability_service,
    menu_group_service,
    product_cost_service,
)
from app.services.catalog.storefront_visibility import (
    active_website_category_clause,
    resolve_union_ids,
    website_availability_clause,
    website_product_page_clause,
    website_product_visibility_clause,
)

# Imported from the module, not the package: `app.services.__init__` is still
# executing this file when it runs, so `from app.services import redirect_service`
# would look for an attribute that is not set yet (see `category_service`).
from app.services.redirect_service import record_rename

logger = logging.getLogger(__name__)

__all__ = [
    "create",
    "delete",
    "get_all",
    "get_by_slug",
    "get_by_slug_admin",
    "get_by_sku",
    "get_featured",
    "link_modifier",
    "unlink_modifier",
    "update",
]


def _from_price():
    """
    The number the card actually prints, as something the database can sort on.

    Sorting on `base_price` is sorting on a column that is **zero for half the
    catalogue**. Every brownie and every cookie is priced entirely through its
    size modifier — 9 of 9 and 7 of 7 — so on those pages "Price: low to high"
    ordered nine identical zeroes and rendered them in whatever order the
    planner felt like, under a heading promising otherwise. The storefront had
    always shown a sensible "From 55.00 AED" there, because `computeFromPrice`
    walks the modifiers; the sort never did, and nothing noticed until this
    release put a sort control in front of a customer.

    Mirrors `apps/web/lib/pricing.ts::computeFromPrice`, which is the definition
    of the price being displayed:

      1. `base_price`, plus the cheapest active option of every **required**
         group (`minimum_options > 0`) — those are choices the customer cannot
         decline, so their cost is part of the floor.
      2. If that is still zero, the cheapest non-zero active option on **any**
         group. This is the modifier-priced case, where the options are not a
         surcharge on a price but are the price.

    Two correlated subqueries rather than a join, so the ordering cannot
    multiply the rows it is ordering — a product with three modifier groups must
    not appear three times in a catalogue listing.
    """
    cheapest_active = (
        select(func.min(ModifierOption.price))
        .where(
            ModifierOption.modifier_id == ProductModifier.modifier_id,
            ModifierOption.is_active.is_(True),
        )
        .scalar_subquery()
    )

    required_floor = (
        select(func.coalesce(func.sum(cheapest_active), 0))
        .where(
            ProductModifier.product_id == Product.id,
            ProductModifier.minimum_options > 0,
        )
        .scalar_subquery()
    )

    any_priced_option = (
        select(func.min(ModifierOption.price))
        .select_from(ProductModifier)
        .join(ModifierOption, ModifierOption.modifier_id == ProductModifier.modifier_id)
        .where(
            ProductModifier.product_id == Product.id,
            ModifierOption.is_active.is_(True),
            ModifierOption.price > 0,
        )
        .scalar_subquery()
    )

    floor = func.coalesce(Product.base_price, 0) + func.coalesce(required_floor, 0)
    return case((floor > 0, floor), else_=func.coalesce(any_priced_option, 0))


#: `price_asc`/`price_desc` are built per call because `_from_price()` composes
#: correlated subqueries; the rest are plain columns and can be module-level.
_SORT_MAP = {
    "newest": Product.created_at.desc(),
    "oldest": Product.created_at.asc(),
    "name": Product.name.asc(),
    "category": None,  # handled specially — needs outerjoin
}


def _order_for(sort: str):
    if sort == "price_asc":
        # `name` as the tie-break, so two products at the same price hold a
        # stable order across pages instead of the planner reshuffling them and
        # showing the customer one item twice while hiding another.
        return (_from_price().asc(), Product.name.asc())
    if sort == "price_desc":
        return (_from_price().desc(), Product.name.asc())
    return (_SORT_MAP.get(sort, Product.created_at.desc()),)


def _product_load_options():
    return [
        selectinload(Product.product_modifiers)
        .joinedload(ProductModifier.modifier)
        .selectinload(Modifier.options),
        joinedload(Product.category),
    ]


async def _mark_sold_out_options(
    db: AsyncSession,
    responses: list[ProductResponse],
    *,
    branch_id: uuid.UUID | None,
    union_ids: Sequence[uuid.UUID] | None,
) -> list[ProductResponse]:
    """Flag options the shopper cannot get (`is_available=False`) on product
    responses, over the same branch set the product's own availability used:
    the one kitchen when the pin resolved to one, else the union. One query for
    the whole page. Without it the storefront offered a held-out size (750 g
    Cookie Melt, 2026-11-30) that the basket then refused at checkout."""
    branches = [branch_id] if branch_id is not None else list(union_ids or [])
    options = [
        opt
        for r in responses
        for pm in (getattr(r, "product_modifiers", None) or [])
        for opt in (pm.modifier.options or [])
    ]
    if not branches or not options:
        return responses
    out = await availability_service.sold_out_option_ids(
        db, [o.id for o in options], branch_ids=branches
    )
    for opt in options:
        if opt.id in out:
            opt.is_available = False
    return responses


async def get_all(
    db: AsyncSession,
    *,
    category_slugs: list[str] | None = None,
    search: str | None = None,
    featured: bool | None = None,
    sort: str = "newest",
    page: int = 1,
    per_page: int = 20,
    include_inactive: bool = False,
    is_active: bool | None = None,
    channel: str = "web",
    staff: bool = False,
    include_unavailable: bool = False,
    branch_id: uuid.UUID | None = None,
    branch_ids: Sequence[uuid.UUID] | None = None,
) -> tuple[list[ProductResponse], int]:
    """
    List products for one sales channel.

    `channel` defaults to "web" on purpose. The storefront and the terminal
    share this query, and defaulting the other way would mean a forgotten
    parameter puts bottled water on a cake website. Asking for the POS
    catalogue is explicit; leaking to the web is not possible by omission.

    `staff` decides whether availability applies. A shopper's list is what can
    be bought; the console's list is what exists, out-of-stock rows included,
    because hiding a product from the screen where it is put back is how it
    never gets put back.

    `branch_id` is the kitchen the shopper's pin resolves to, and narrows the
    list to what that kitchen can make. Ignored for staff, who are not shopping.

    `include_unavailable` lists every product that has a page, sold out or not
    (`website_product_page_clause`) — for the sitemap, prerendering and the
    `llms-full.txt` catalogue, which enumerate pages rather than show a shopper
    what they can buy. Each row's `is_available` says which it is, as on
    `get_by_slug`.
    """
    # Built in two halves on purpose. Everything that decides *which* rows match
    # goes on `stmt`; the ordering and the eager loads go on afterwards, and only
    # onto the query that actually returns rows.
    #
    # The count used to be taken off the finished statement, ordering and all.
    # `ORDER BY` inside a subquery is not dropped by the planner, so `price_asc`
    # had Postgres evaluate `_from_price()` — two correlated subqueries over
    # product_modifiers and modifier_options — for every row in the catalogue
    # and then sort them, all to produce a number that cannot depend on order.
    # `joinedload(Product.category)` was adding a LEFT JOIN to it too.
    stmt = select(Product)
    shopper_union: Sequence[uuid.UUID] | None = None
    shopper = False

    if sort == "category":
        stmt = stmt.outerjoin(Category, Product.category_id == Category.id)

    if is_active is not None:
        stmt = stmt.where(Product.is_active == is_active)  # noqa: E712
    elif not include_inactive:
        stmt = stmt.where(Product.is_active == True)  # noqa: E712

    if channel == "web":
        # The shopper's catalogue is the shared definition, availability
        # included. It used to be these two clauses spelled out inline, which
        # is the same list minus `out_at_every_branch_subquery` — so a product
        # both branches had marked out went on being listed and searched while
        # `get_by_slug`, which does use the shared clause, answered 404 for it.
        # Nine cakes were in that state: on the category page, gone when
        # clicked, which is worse than either answer on its own.
        if staff:
            web_clauses = (sells_on(WEB_CHANNEL), active_website_category_clause())
        elif include_unavailable:
            union_ids = await resolve_union_ids(db, branch_id, branch_ids=branch_ids)
            shopper, shopper_union = True, union_ids
            web_clauses = website_product_page_clause()
        else:
            # Resolved once, for both the count and the page below.
            union_ids = await resolve_union_ids(db, branch_id, branch_ids=branch_ids)
            shopper, shopper_union = True, union_ids
            web_clauses = website_product_visibility_clause(
                branch_id, branch_ids=branch_ids, union_ids=union_ids
            )
        stmt = stmt.where(*web_clauses)
    elif channel == "pos":
        # Purely the menu tree now — a product is on a register because a group
        # in that branch's tree holds it. Scoped to the terminal's branch when
        # we know it; unioned across shops for the admin's estate-wide list.
        stmt = stmt.where(menu_group_service.pos_visibility_clause(branch_id))

    if category_slugs:
        if sort != "category":
            stmt = stmt.join(Product.category).where(Category.slug.in_(category_slugs))
        else:
            stmt = stmt.where(Category.slug.in_(category_slugs))

    if search:
        # The admin console (channel "all", staff-only) looks products up by SKU
        # too. The website always lists channel "web" and searches names only —
        # even for a signed-in staff member browsing it.
        match = search_text.contains(Product.name, search)
        if staff and channel != "web":
            match = match | search_text.contains(Product.sku, search)
        stmt = stmt.where(match)

    if featured is not None:
        # "Featured" is now "carries the bestseller label" — the flag became a
        # value in `labels`. `featured=false` means "does not carry it".
        clause = has_label(BESTSELLER_LABEL)
        stmt = stmt.where(clause if featured else ~clause)

    # Count the matching rows — no ordering, no loaders, nothing to sort.
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total_result = await db.execute(count_stmt)
    total = total_result.scalar() or 0

    offset = (page - 1) * per_page
    if sort in product_cost_service.COST_SORTS:
        # Cost is a recipe expansion, not a column, so it cannot be an ORDER BY.
        # Cost the whole match once — the same fixed handful of queries as one
        # page of the cost column, for a catalogue of a few hundred rows — order
        # it here, then load just the page.
        matched = (
            await db.execute(stmt.with_only_columns(Product.id, Product.name))
        ).all()
        names = {row.id: row.name for row in matched}
        entries = await product_cost_service.product_costs(db, list(names))
        page_ids = product_cost_service.order_by_cost(entries, names, sort)[
            offset : offset + per_page
        ]
        loaded = {
            p.id: p
            for p in (
                await db.execute(
                    select(Product)
                    .where(Product.id.in_(page_ids))
                    .options(*_product_load_options())
                )
            )
            .scalars()
            .unique()
        }
        return [
            ProductResponse.model_validate(loaded[i]) for i in page_ids if i in loaded
        ], total

    # Now the page itself, which is the only query that needs either.
    if sort == "category":
        stmt = stmt.order_by(Category.name.asc(), Product.name.asc())
    else:
        stmt = stmt.order_by(*_order_for(sort))

    stmt = stmt.options(*_product_load_options()).offset(offset).limit(per_page)
    result = await db.execute(stmt)
    products = result.scalars().unique().all()

    responses = [ProductResponse.model_validate(p) for p in products]
    if shopper:
        if include_unavailable and responses:
            on_sale = set(
                (
                    await db.execute(
                        select(Product.id).where(
                            Product.id.in_([r.id for r in responses]),
                            website_availability_clause(
                                branch_id,
                                branch_ids=branch_ids,
                                union_ids=shopper_union,
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for response in responses:
                response.is_available = response.id in on_sale
        await _mark_sold_out_options(
            db, responses, branch_id=branch_id, union_ids=shopper_union
        )
    return responses, total


async def get_by_slug(
    db: AsyncSession,
    slug: str,
    *,
    branch_id: uuid.UUID | None = None,
    branch_ids: Sequence[uuid.UUID] | None = None,
) -> ProductResponse:
    """The product page: found whether or not it is in stock, and says which.

    Resolves against `website_product_page_clause`, not the listing's
    visibility rule, so a product sold out at every kitchen is a page marked
    unavailable rather than a 404. Listings, search and the basket still hide
    and refuse it; this only stops the page itself disappearing.
    """
    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(Product.slug == slug, *website_product_page_clause())
    )
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        raise NotFoundError(f"Product '{slug}' not found")
    union_ids = await resolve_union_ids(db, branch_id, branch_ids=branch_ids)
    available = await db.scalar(
        select(Product.id).where(
            Product.id == product.id,
            website_availability_clause(
                branch_id, branch_ids=branch_ids, union_ids=union_ids
            ),
        )
    )
    response = ProductResponse.model_validate(product).model_copy(
        update={"is_available": available is not None}
    )
    await _mark_sold_out_options(
        db, [response], branch_id=branch_id, union_ids=union_ids
    )
    return response


async def get_by_slug_admin(db: AsyncSession, slug: str) -> ProductResponse:
    """Get product by slug without active filter (for admin)."""
    stmt = select(Product).options(*_product_load_options()).where(Product.slug == slug)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        raise NotFoundError(f"Product '{slug}' not found")
    return ProductResponse.model_validate(product)


async def get_featured(
    db: AsyncSession,
    limit: int = 8,
    *,
    branch_id: uuid.UUID | None = None,
    branch_ids: Sequence[uuid.UUID] | None = None,
) -> list[ProductResponse]:
    union_ids = await resolve_union_ids(db, branch_id, branch_ids=branch_ids)
    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(
            has_label(BESTSELLER_LABEL),
            *website_product_visibility_clause(
                branch_id, branch_ids=branch_ids, union_ids=union_ids
            ),
        )
        .order_by(Product.display_order, Product.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    products = result.scalars().unique().all()
    return await _mark_sold_out_options(
        db,
        [ProductResponse.model_validate(p) for p in products],
        branch_id=branch_id,
        union_ids=union_ids,
    )


async def get_cart_addons(
    db: AsyncSession,
    limit: int = 8,
    *,
    branch_id: uuid.UUID | None = None,
    branch_ids: Sequence[uuid.UUID] | None = None,
) -> list[ProductResponse]:
    """
    The small things the cart offers alongside the basket — a gift note today.

    Sold-out add-ons are left out rather than shown greyed. The tray is a
    suggestion the customer did not ask for, and a suggestion that cannot be
    taken is just a smaller basket page.
    """
    union_ids = await resolve_union_ids(db, branch_id, branch_ids=branch_ids)
    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(
            Product.is_cart_addon == True,  # noqa: E712
            *website_product_visibility_clause(
                branch_id, branch_ids=branch_ids, union_ids=union_ids
            ),
        )
        .order_by(Product.display_order, Product.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(stmt)
    products = result.scalars().unique().all()
    return [
        ProductResponse.model_validate(p)
        for p in products
        if not (p.is_stock_product and p.stock_quantity <= 0)
    ]


async def default_tax_group_id(db: AsyncSession) -> uuid.UUID | None:
    """The tax group a new product is sold under: the shop's default one.

    The create form has no tax field, and a product with no group is taxed at
    nothing on the counter (`pos_order_service._resolve_tax`). Five products
    added in Sept 2026 (FG0133–FG0137, Classic Cake among them) sold that way
    at Sharjah, a VAT-registered counter, until they were fixed by hand. With
    more than one default the newest wins, deterministically.
    """
    return await db.scalar(
        select(TaxGroup.id)
        .where(
            TaxGroup.is_default.is_(True),
            TaxGroup.is_active.is_(True),
            TaxGroup.deleted_at.is_(None),
        )
        .order_by(TaxGroup.created_at.desc())
        .limit(1)
    )


async def create(db: AsyncSession, data: ProductCreate) -> ProductResponse:
    existing = await db.execute(select(Product).where(Product.slug == data.slug))
    if existing.scalar_one_or_none():
        raise ConflictError(f"Product with slug '{data.slug}' already exists")

    if data.sku:
        sku_existing = await db.execute(select(Product).where(Product.sku == data.sku))
        if sku_existing.scalar_one_or_none():
            raise ConflictError(f"Product with SKU '{data.sku}' already exists")

    product = Product(**data.model_dump())
    product.tax_group_id = await default_tax_group_id(db)
    db.add(product)
    await db.flush()

    # Reload with relationships
    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(Product.id == product.id)
    )
    result = await db.execute(stmt)
    product = result.scalar_one()
    await _enqueue_integrator_sync(db, product.id, "created")
    return ProductResponse.model_validate(product)


async def _enqueue_integrator_sync(db: AsyncSession, product_id, reason: str) -> None:
    """Queue the product to fan out to every integrator (create-or-update: name
    EN/AR, description EN/AR, price, image) — the admin just saves; the sync is a
    consequence. Writes one outbox row in THIS transaction (the request commits it),
    drained by the catalog-sync scheduler. Never raises past a product save."""
    from app.services.aggregators import catalog_sync

    try:
        await catalog_sync.enqueue_product_sync(
            db, product_id=product_id, reason=reason
        )
    except Exception:  # noqa: BLE001 — a sync-queue hiccup must not fail the save
        logger.warning("integrator sync enqueue failed for %s", product_id)


async def update(db: AsyncSession, slug: str, data: ProductUpdate) -> ProductResponse:
    stmt = select(Product).options(*_product_load_options()).where(Product.slug == slug)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        raise NotFoundError(f"Product '{slug}' not found")

    updates = data.model_dump(exclude_unset=True)
    new_slug = updates.get("slug")
    if new_slug and new_slug != slug:
        existing = await db.execute(select(Product).where(Product.slug == new_slug))
        if existing.scalar_one_or_none():
            raise ConflictError(f"Product with slug '{new_slug}' already exists")

    new_sku = updates.get("sku")
    if new_sku and new_sku != product.sku:
        sku_existing = await db.execute(select(Product).where(Product.sku == new_sku))
        if sku_existing.scalar_one_or_none():
            raise ConflictError(f"Product with SKU '{new_sku}' already exists")

    # The category the product currently lives under, captured before any
    # category change in this same call moves it. A product's canonical URL is
    # /{locale}/{category}/{slug}, so a redirect needs the old category slug.
    old_category_slug = product.category.slug if product.category else None

    for key, val in updates.items():
        setattr(product, key, val)

    # Keep the old product URLs working when the slug changes — the same promise
    # a category rename keeps (F-INV-12). A product page is /{locale}/{category}/
    # {slug}, so this records one leaf redirect per locale rather than the bare,
    # locale-less prefix a category uses. In this transaction on purpose: a
    # rename that does not commit must not leave a redirect claiming it did.
    if new_slug and new_slug != slug and old_category_slug:
        for locale in indexnow_service.LOCALES:
            await record_rename(
                db,
                f"{locale}/{old_category_slug}/{slug}",
                f"{locale}/{old_category_slug}/{new_slug}",
                is_prefix=False,
                source="product_rename",
                note=f"Product slug renamed from '{slug}' to '{new_slug}'.",
            )

    await db.flush()

    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(Product.id == product.id)
    )
    result = await db.execute(stmt)
    product = result.scalar_one()
    await _enqueue_integrator_sync(db, product.id, "updated")
    return ProductResponse.model_validate(product)


async def delete(db: AsyncSession, slug: str) -> None:
    result = await db.execute(select(Product).where(Product.slug == slug))
    product = result.scalar_one_or_none()
    if not product:
        raise NotFoundError(f"Product '{slug}' not found")
    product.is_active = False
    await db.flush()


async def link_modifier(
    db: AsyncSession, slug: str, data: ProductModifierLink
) -> ProductResponse:
    stmt = select(Product).options(*_product_load_options()).where(Product.slug == slug)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        raise NotFoundError(f"Product '{slug}' not found")

    # Check modifier exists
    mod_result = await db.execute(
        select(Modifier).where(Modifier.id == data.modifier_id)
    )
    if not mod_result.scalar_one_or_none():
        raise NotFoundError(f"Modifier '{data.modifier_id}' not found")

    # Check no duplicate
    existing = await db.execute(
        select(ProductModifier).where(
            ProductModifier.product_id == product.id,
            ProductModifier.modifier_id == data.modifier_id,
        )
    )
    if existing.scalar_one_or_none():
        raise ConflictError("Modifier already linked to this product")

    if data.requires_option_id is not None:
        await _check_requires_option(
            db,
            product_id=product.id,
            modifier_id=data.modifier_id,
            option_id=data.requires_option_id,
        )

    # A new group goes after the ones already there. Every link used to get 0,
    # so the order two groups rendered in was the planner's — and an add-on
    # could come up above the size it belongs to.
    last_order = (
        await db.execute(
            select(func.max(ProductModifier.display_order)).where(
                ProductModifier.product_id == product.id
            )
        )
    ).scalar()
    pm = ProductModifier(
        product_id=product.id,
        modifier_id=data.modifier_id,
        minimum_options=data.minimum_options,
        maximum_options=data.maximum_options,
        free_options=data.free_options,
        unique_options=data.unique_options,
        requires_option_id=data.requires_option_id,
        display_order=0 if last_order is None else last_order + 1,
    )
    db.add(pm)
    await db.flush()
    await _enqueue_integrator_sync(db, product.id, "modifier linked")

    # `populate_existing`: the product was loaded above with its links, and a
    # plain re-select hands back that same identity with the old collection —
    # so the response described the product before the link changed.
    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(Product.id == product.id)
        .execution_options(populate_existing=True)
    )
    result = await db.execute(stmt)
    product = result.scalar_one()
    return ProductResponse.model_validate(product)


async def _check_requires_option(
    db: AsyncSession,
    *,
    product_id: uuid.UUID,
    modifier_id: uuid.UUID,
    option_id: uuid.UUID,
) -> None:
    """A group may depend only on an option of **another** group already on the
    same product. Anything else is a group no customer can ever reach: an option
    of its own group (picking it needs the group shown first), or of a group the
    product does not carry."""
    owner = (
        await db.execute(
            select(ModifierOption.modifier_id).where(ModifierOption.id == option_id)
        )
    ).scalar_one_or_none()
    if owner is None:
        raise NotFoundError(f"Modifier option '{option_id}' not found")
    if owner == modifier_id:
        raise BadRequestError("A group cannot depend on one of its own options")
    on_product = (
        await db.execute(
            select(ProductModifier.id).where(
                ProductModifier.product_id == product_id,
                ProductModifier.modifier_id == owner,
            )
        )
    ).first()
    if on_product is None:
        raise BadRequestError(
            "That option belongs to a group this product does not have"
        )


async def update_modifier_link(
    db: AsyncSession,
    slug: str,
    modifier_id: uuid.UUID,
    data: ProductModifierLinkUpdate,
) -> ProductResponse:
    """Change a link's choice rules in place. Before this the only way to move
    a group's maximum was to unlink it and link it again."""
    product_id = (
        await db.execute(select(Product.id).where(Product.slug == slug))
    ).scalar_one_or_none()
    if product_id is None:
        raise NotFoundError(f"Product '{slug}' not found")

    pm = (
        await db.execute(
            select(ProductModifier).where(
                ProductModifier.product_id == product_id,
                ProductModifier.modifier_id == modifier_id,
            )
        )
    ).scalar_one_or_none()
    if pm is None:
        raise NotFoundError("Modifier is not linked to this product")

    changes = data.model_dump(
        exclude_unset=True, exclude_none=True, exclude={"clear_requires_option"}
    )
    if data.clear_requires_option:
        changes.pop("requires_option_id", None)
        pm.requires_option_id = None
    elif changes.get("requires_option_id") is not None:
        await _check_requires_option(
            db,
            product_id=product_id,
            modifier_id=modifier_id,
            option_id=changes["requires_option_id"],
        )
    for key, val in changes.items():
        setattr(pm, key, val)
    # A group whose minimum exceeds its maximum can never be satisfied, so the
    # product would be unsellable everywhere that enforces the rules.
    if pm.minimum_options > pm.maximum_options:
        raise BadRequestError(
            "The minimum cannot be more than the maximum "
            f"({pm.minimum_options} > {pm.maximum_options})"
        )
    await db.flush()
    await _enqueue_integrator_sync(db, product_id, "modifier link updated")

    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(Product.id == product_id)
    )
    return ProductResponse.model_validate((await db.execute(stmt)).scalar_one())


async def unlink_modifier(
    db: AsyncSession, slug: str, modifier_id: str
) -> ProductResponse:
    stmt = select(Product).options(*_product_load_options()).where(Product.slug == slug)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        raise NotFoundError(f"Product '{slug}' not found")

    pm_result = await db.execute(
        select(ProductModifier).where(
            ProductModifier.product_id == product.id,
            ProductModifier.modifier_id == modifier_id,
        )
    )
    pm = pm_result.scalar_one_or_none()
    if not pm:
        raise NotFoundError("Modifier is not linked to this product")

    # A group another group depends on cannot go while the dependant stays:
    # the cascade would delete the dependant's link with no one having asked.
    dependants = (
        await db.execute(
            select(ProductModifier.id)
            .join(
                ModifierOption, ModifierOption.id == ProductModifier.requires_option_id
            )
            .where(
                ProductModifier.product_id == product.id,
                ModifierOption.modifier_id == pm.modifier_id,
            )
        )
    ).first()
    if dependants is not None:
        raise ConflictError(
            "Another group on this product is offered only with one of this "
            "group's options — unlink or change that group first"
        )

    await db.delete(pm)
    await db.flush()
    await _enqueue_integrator_sync(db, product.id, "modifier unlinked")

    # `populate_existing`: the product was loaded above with its links, and a
    # plain re-select hands back that same identity with the old collection —
    # so the response described the product before the link changed.
    stmt = (
        select(Product)
        .options(*_product_load_options())
        .where(Product.id == product.id)
        .execution_options(populate_existing=True)
    )
    result = await db.execute(stmt)
    product = result.scalar_one()
    return ProductResponse.model_validate(product)


async def get_by_sku(db: AsyncSession, sku: str) -> ProductResponse | None:
    stmt = select(Product).options(*_product_load_options()).where(Product.sku == sku)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        return None
    return ProductResponse.model_validate(product)
