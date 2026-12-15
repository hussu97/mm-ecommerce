"""Editing a linked modifier's rules from the product page, against a real database.

The response is re-read after the write; with ``expire_on_commit=False`` a stale
identity map is how a write lands and the response describes the state before
it (see ``test_menu_group_crud``), so that is what this checks.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.exceptions import BadRequestError, NotFoundError
from app.models.modifier import Modifier, ModifierOption, ProductModifier
from app.models.product import Product
from app.schemas.product import ProductModifierLinkUpdate
from app.services.catalog import product_service

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]


@pytest.fixture
async def linked():
    engine = create_async_engine(DATABASE_URL)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as db:
        tag = uuid.uuid4().hex[:10]
        product = Product(name="Brownie box", slug=f"pytest-box-{tag}")
        modifier = Modifier(reference=f"pytest-mod-{tag}", name="Flavours")
        db.add_all([product, modifier])
        await db.flush()
        db.add(
            ModifierOption(
                modifier_id=modifier.id, name="Fudge", sku=f"pytest-opt-{tag}"
            )
        )
        db.add(
            ProductModifier(
                product_id=product.id,
                modifier_id=modifier.id,
                minimum_options=3,
                maximum_options=3,
            )
        )
        await db.flush()
        yield db, product, modifier
        await db.rollback()
    await engine.dispose()


async def test_a_partial_update_changes_only_what_was_sent(linked):
    db, product, modifier = linked
    out = await product_service.update_modifier_link(
        db,
        product.slug,
        modifier.id,
        ProductModifierLinkUpdate(maximum_options=6, free_options=1),
    )
    (link,) = out.product_modifiers
    assert (link.minimum_options, link.maximum_options) == (3, 6)
    assert link.free_options == 1
    assert link.unique_options is False


async def test_a_minimum_above_the_maximum_is_refused(linked):
    db, product, modifier = linked
    with pytest.raises(BadRequestError):
        await product_service.update_modifier_link(
            db,
            product.slug,
            modifier.id,
            ProductModifierLinkUpdate(minimum_options=4),
        )


async def test_an_unlinked_modifier_is_not_found(linked):
    db, product, _ = linked
    with pytest.raises(NotFoundError):
        await product_service.update_modifier_link(
            db, product.slug, uuid.uuid4(), ProductModifierLinkUpdate(maximum_options=1)
        )


# ─── A group unlocked by another group's option (migration 337) ───────────────


async def _sleeve(db, tag: str):
    sleeve = Modifier(reference=f"pytest-sleeve-{tag}", name="Sleeve")
    db.add(sleeve)
    await db.flush()
    db.add(ModifierOption(modifier_id=sleeve.id, name="Sleeve", sku=f"pytest-sl-{tag}"))
    await db.flush()
    return sleeve


async def test_a_group_can_be_unlocked_by_another_groups_option(linked):
    from sqlalchemy import select

    from app.schemas.product import ProductModifierLink

    db, product, modifier = linked
    fudge = (
        await db.execute(
            select(ModifierOption).where(ModifierOption.modifier_id == modifier.id)
        )
    ).scalar_one()
    sleeve = await _sleeve(db, uuid.uuid4().hex[:8])

    out = await product_service.link_modifier(
        db,
        product.slug,
        ProductModifierLink(modifier_id=sleeve.id, requires_option_id=fudge.id),
    )
    flavours, added = out.product_modifiers
    # A new group goes after the existing one, and carries its condition.
    assert (
        added.modifier_id == sleeve.id and added.display_order > flavours.display_order
    )
    assert added.requires_option_id == fudge.id

    # The unlocking group cannot be unlinked from under its dependant.
    from app.core.exceptions import ConflictError

    with pytest.raises(ConflictError):
        await product_service.unlink_modifier(db, product.slug, str(modifier.id))

    # Clearing makes it unconditional; the rest of the link is untouched.
    out = await product_service.update_modifier_link(
        db,
        product.slug,
        sleeve.id,
        ProductModifierLinkUpdate(clear_requires_option=True),
    )
    assert [pm.requires_option_id for pm in out.product_modifiers] == [None, None]


async def test_a_group_cannot_depend_on_its_own_or_a_foreign_option(linked):
    from app.schemas.product import ProductModifierLink

    db, product, _modifier = linked
    tag = uuid.uuid4().hex[:8]
    sleeve = await _sleeve(db, tag)
    from sqlalchemy import select

    own = (
        await db.execute(
            select(ModifierOption).where(ModifierOption.modifier_id == sleeve.id)
        )
    ).scalar_one()
    with pytest.raises(BadRequestError, match="its own options"):
        await product_service.link_modifier(
            db,
            product.slug,
            ProductModifierLink(modifier_id=sleeve.id, requires_option_id=own.id),
        )
    # An option of a group this product does not carry.
    other = Modifier(reference=f"pytest-other-{tag}", name="Other")
    db.add(other)
    await db.flush()
    foreign = ModifierOption(modifier_id=other.id, name="X", sku=f"pytest-x-{tag}")
    db.add(foreign)
    await db.flush()
    with pytest.raises(BadRequestError, match="does not have"):
        await product_service.link_modifier(
            db,
            product.slug,
            ProductModifierLink(modifier_id=sleeve.id, requires_option_id=foreign.id),
        )
