"""Print the item JSON the worker's `create-keeta-sized-item` takes, from MM.

Keeta writes are mtgsig-signed, so they run in the worker's browser, which has
no database. This is the API half: it reads the product (name EN/AR,
description EN/AR) and its modifier groups — sizes at their marketplace price,
a size held out of stock at `--branch` marked `sold_out` — exactly as every
other portal writer gets them (`portal_options`), and prints the JSON.

Usage (live api slot):
    docker exec -w /app <api> python -m scripts.keeta_item_payload --sku FG0146 \
        --branch DSO > /tmp/FG0146.keeta.json
then copy it into the worker and run
    aggregator-bootstrap create-keeta-sized-item --shop-id <shop> \
        --category-id <shopCategory> --item-json /tmp/FG0146.keeta.json
"""

from __future__ import annotations

import argparse
import asyncio
import json

from sqlalchemy import select

from app.core.database import AsyncSessionFactory
from app.models.branch import Branch
from app.models.product import Product
from app.services.aggregators import catalog_sync, portal_options


async def build(sku: str, branch_ref: str | None) -> dict:
    async with AsyncSessionFactory() as db:
        product = (
            await db.execute(select(Product).where(Product.sku == sku))
        ).scalar_one()
        branch_id = None
        if branch_ref:
            branch_id = (
                await db.execute(
                    select(Branch.id).where(Branch.reference == branch_ref)
                )
            ).scalar_one()
        i18n = catalog_sync._product_i18n(product)  # noqa: SLF001 — one builder
        groups = await portal_options.portal_groups(db, product.id, branch_id=branch_id)
        return {
            "sku": product.sku,
            "name": product.name,
            "name_ar": i18n["name_ar"],
            "description": i18n["description"],
            "description_ar": i18n["description_ar"],
            "image_url": i18n["image_url"],
            "groups": portal_options.groups_to_json(groups),
        }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sku", required=True)
    ap.add_argument(
        "--branch", default=None, help="Branch reference for sold-out state"
    )
    args = ap.parse_args()
    print(json.dumps(asyncio.run(build(args.sku, args.branch)), ensure_ascii=False))


if __name__ == "__main__":
    main()
