"""A product's modifier groups, in the neutral shape every portal writer takes.

The Foodics create already copies MM's modifiers (`_foodics_copy_modifiers`), so
the two Foodics branches get a sized item — base price 0, the price on each size
— for free. The non-Foodics outlets (DSO's careem / noon / keeta / deliveroo)
are written portal by portal, and every portal models the same thing its own
way:

* careem — a "customization group" whose options are hidden option-products;
* noon — a menu-level modifier listing `itemType: modifier` items, each priced
  per group (`isPriceOverriden`);
* keeta — a choice group (`choiceGroupSkuList`) attached to the SPU's sku;
* deliveroo — a `size-modification` modifier listing shared `CHOICE` items,
  each priced per modifier through `price_info.overrides`.

This module is the one place that decides what those writers are given: the
group's names, min/max, and each ACTIVE option's marketplace price and whether
it is sold out at the outlet. Option names stay exactly MM's ("250 grams"):
order ingest resolves an aggregator line's option by name *within the
product's own options* (`promote._build_modifier_snapshot`), so a renamed
option on a portal is an option no order can map.

Sold out is MM's own availability at the branch (`availability_service`), so a
size held out in MM (a staff hold, or auto off-sale) is created unavailable on
the portal instead of on sale. How each portal shows it differs: careem INACTIVE,
keeta choice-sku status 0, deliveroo leaves it off the group (its customer menu
hides sold-out sizes anyway), noon marks the option item out per OUTLET after the
menu version is approved (`noon_provider.set_outlet_items_oos`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.modifier import Modifier, ProductModifier
from app.models.product import Product
from app.services.catalog import aggregator_pricing, availability_service


@dataclass(frozen=True)
class PortalOption:
    sku: str | None
    name: str
    name_ar: str
    price: Decimal
    sold_out: bool = False


@dataclass(frozen=True)
class PortalGroup:
    reference: str | None
    name: str
    name_ar: str
    min_select: int
    max_select: int
    options: tuple[PortalOption, ...] = field(default_factory=tuple)

    @property
    def is_single_choice(self) -> bool:
        return self.max_select == 1


def _ar(row: Any) -> str | None:
    tr = getattr(row, "translations", None) or {}
    value = (tr.get("ar") or {}).get("name") if isinstance(tr, dict) else None
    return value or getattr(row, "name_localized", None) or None


def marketplace_links(product_modifiers: list[Any]) -> list[Any]:
    """The product's groups a marketplace can be given.

    A conditional group (`requires_option_id` — "sleeve, only with 9 Pieces")
    is left out: no portal can say "offer this group only when that option is
    picked", so pushing it would sell the sleeve on every size. It stays a
    website-and-register choice, where `modifier_rules` enforces it.
    """
    return [
        pm
        for pm in product_modifiers
        if getattr(pm, "requires_option_id", None) is None
    ]


def build_groups(
    product_modifiers: list[Any], *, sold_out_option_ids: set[uuid.UUID] | None = None
) -> list[PortalGroup]:
    """Pure: the ordered portal groups for a product's `product_modifiers`.

    Inactive options are dropped (they are sold nowhere); a group left with no
    option is dropped too. Prices are the marketplace price
    (`aggregator_pricing.option_price`), the same number the Foodics price tag
    carries for the Foodics branches."""
    out = sold_out_option_ids or set()
    groups: list[PortalGroup] = []
    for pm in sorted(
        marketplace_links(product_modifiers), key=lambda x: x.display_order or 0
    ):
        mod = pm.modifier
        options = tuple(
            PortalOption(
                sku=o.sku,
                name=o.name,
                name_ar=_ar(o) or o.name,
                price=Decimal(str(aggregator_pricing.option_price(o) or 0)),
                sold_out=o.id in out,
            )
            for o in sorted(mod.options, key=lambda x: x.display_order or 0)
            if o.is_active
        )
        if not options:
            continue
        groups.append(
            PortalGroup(
                reference=mod.reference,
                name=mod.name,
                name_ar=_ar(mod) or mod.name,
                min_select=int(pm.minimum_options or 0),
                max_select=int(pm.maximum_options or 0) or len(options),
                options=options,
            )
        )
    return groups


async def portal_groups(
    db: AsyncSession, product_id: Any, *, branch_id: Any | None = None
) -> list[PortalGroup]:
    """The portal groups for one product, sold-out state taken at `branch_id`
    (None = nothing sold out)."""
    product = (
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
    sold_out: set[uuid.UUID] = set()
    if branch_id is not None:
        sold_out = set(
            (
                await db.execute(
                    availability_service.unavailable_option_ids_at(branch_id)
                )
            )
            .scalars()
            .all()
        )
    return build_groups(list(product.product_modifiers), sold_out_option_ids=sold_out)


def groups_to_json(groups: list[PortalGroup]) -> list[dict[str, Any]]:
    """Plain-JSON form — what the keeta worker command takes (`--groups-json`)."""
    return [
        {
            "reference": g.reference,
            "name": g.name,
            "name_ar": g.name_ar,
            "min": g.min_select,
            "max": g.max_select,
            "options": [
                {
                    "sku": o.sku,
                    "name": o.name,
                    "name_ar": o.name_ar,
                    "price": str(o.price),
                    "sold_out": o.sold_out,
                }
                for o in g.options
            ],
        }
        for g in groups
    ]
