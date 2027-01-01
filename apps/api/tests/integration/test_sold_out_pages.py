"""
A sold-out category still has its page, and a sold-out row says so.

Eggless is one product. Every stockout used to take `/en/eggless` to a 404 and
out of the sitemap until the kitchen restocked, while the product's own page
stayed up with a breadcrumb pointing at it.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.exceptions import NotFoundError
from app.models.branch import Branch
from app.models.category import Category
from app.models.delivery_polygon import DeliveryPolygonVersion
from app.models.menu import BranchProduct
from app.models.product import WEB_CHANNEL, Product
from app.services.catalog import category_service, product_service

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]


@pytest.fixture
async def db():
    engine = create_async_engine(DATABASE_URL)
    async with engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        try:
            await session.execute(update(Branch).values(is_active=False))
            await session.execute(
                update(DeliveryPolygonVersion).values(is_active=False)
            )
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await engine.dispose()


async def _category(db, *, products: dict[str, bool]) -> Category:
    """A category whose products are in stock (True) or out (False) at the one
    online branch."""
    tag = uuid.uuid4().hex[:8]
    branch = Branch(
        name=f"pytest-page {tag}",
        reference=f"PG{tag}",
        receives_online_orders=True,
        is_active=True,
    )
    category = Category(name=f"pytest-page {tag}", slug=f"pytest-page-{tag}")
    db.add_all([branch, category])
    await db.flush()
    for name, in_stock in products.items():
        product = Product(
            name=name,
            slug=f"{name}-{tag}",
            category_id=category.id,
            base_price=Decimal("10.00"),
            is_active=True,
            sales_channels=[WEB_CHANNEL],
        )
        db.add(product)
        await db.flush()
        if not in_stock:
            db.add(
                BranchProduct(
                    branch_id=branch.id,
                    product_id=product.id,
                    is_in_stock=False,
                    is_active=True,
                    unavailable_source="staff",
                )
            )
    await db.flush()
    return category


async def test_a_sold_out_category_keeps_its_page_but_leaves_the_nav(db):
    category = await _category(db, products={"only": False})

    page = await category_service.get_by_slug(db, category.slug)
    nav = {c.slug for c in await category_service.get_all(db)}
    pages = {
        c.slug for c in await category_service.get_all(db, include_unavailable=True)
    }

    assert page.slug == category.slug and page.product_count == 0
    assert category.slug not in nav
    assert category.slug in pages


async def test_a_category_with_nothing_for_the_website_is_still_a_404(db):
    category = await _category(db, products={})

    with pytest.raises(NotFoundError):
        await category_service.get_by_slug(db, category.slug)
    pages = {
        c.slug for c in await category_service.get_all(db, include_unavailable=True)
    }
    assert category.slug not in pages


async def test_listing_pages_says_which_products_are_sold_out(db):
    category = await _category(db, products={"here": True, "gone": False})

    rows, total = await product_service.get_all(
        db, category_slugs=[category.slug], include_unavailable=True
    )

    assert total == 2
    assert {r.name: r.is_available for r in rows} == {"here": True, "gone": False}
