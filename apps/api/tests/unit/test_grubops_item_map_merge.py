"""The GrubOps→external_item_map merge: the column mapping the live paths depend on.

GrubOps' item map was folded into the generalized `external_item_map`. The matcher
now writes ExternalItemMap rows, and the order-ingest resolver / OOS push read them.
These pin the 1:1 column mapping (brand→scope, recipe→external_ref,
modifier→external_sub_ref, type→external_type) that keeps the live behaviour
unchanged, since the existing suite mocks those paths.
"""

from __future__ import annotations

import uuid

from app.models.external_item_map import ExternalItemMap
from app.services.grubops.grubops_mapping import Candidate, SyncSummary, _upsert


class _CaptureDB:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)


def test_matcher_writes_a_recipe_as_a_grubops_product_row():
    db = _CaptureDB()
    pid = uuid.uuid4()
    recipe = Candidate(
        item_id="r1", name="Pistachio Kunafa", brand_id="brand-9", grubops_type="RECIPE"
    )

    _upsert(
        db,
        None,
        SyncSummary(),
        kind="product",
        product_id=pid,
        option_id=None,
        candidate=recipe,
        score=1.0,
        method="exact",
    )

    row = db.added[0]
    assert isinstance(row, ExternalItemMap)
    assert row.system == "grubops"
    assert row.mm_kind == "product"
    assert row.product_id == pid
    assert row.modifier_option_id is None
    assert row.scope == "brand-9"  # brand → scope
    assert row.external_ref == "r1"  # recipe id is the primary key
    assert row.external_sub_ref is None
    assert row.external_type == "RECIPE"
    assert row.external_name == "Pistachio Kunafa"
    assert row.approved is False


def test_matcher_writes_a_modifier_pinned_to_its_recipe():
    db = _CaptureDB()
    oid = uuid.uuid4()
    modifier = Candidate(
        item_id="m1",
        name="3 Pieces",
        brand_id="brand-9",
        grubops_type="MODIFIER",
        parent_recipe_id="r1",
    )

    _upsert(
        db,
        None,
        SyncSummary(),
        kind="option",
        product_id=None,
        option_id=oid,
        candidate=modifier,
        score=0.9,
        method="fuzzy",
    )

    row = db.added[0]
    assert row.system == "grubops"
    assert row.mm_kind == "option"
    assert row.modifier_option_id == oid
    assert row.product_id is None
    # A modifier keeps its recipe (external_ref) AND its own id (external_sub_ref):
    # the modifier id alone is ambiguous, so the resolver keys options on sub_ref.
    assert row.external_ref == "r1"
    assert row.external_sub_ref == "m1"
    assert row.external_type == "MODIFIER"


def test_matcher_refreshes_name_and_repairs_only_a_missing_brand_scope():
    """A menu read does not overrule a human mapping, but its authoritative
    provider identity may fill the absent brand scope older rows did not carry."""
    db = _CaptureDB()
    existing = ExternalItemMap(
        system="grubops",
        mm_kind="product",
        external_ref="r1",
        external_name="Old Name",
        external_type="RECIPE",
        match_method="manual",
        approved=True,
    )
    summary = SyncSummary()
    _upsert(
        db,
        existing,
        summary,
        kind="product",
        product_id=uuid.uuid4(),
        option_id=None,
        candidate=Candidate(
            item_id="r1", name="New Name", brand_id="b", grubops_type="RECIPE"
        ),
        score=1.0,
        method="exact",
    )
    assert db.added == []  # nothing inserted
    assert existing.external_name == "New Name"  # only the name refreshed
    assert existing.scope == "b"  # missing provider identity repaired
    assert existing.approved is True  # approval untouched
    assert existing.match_method == "manual"  # a human's correction stands
    assert summary.refreshed == 1


def test_matcher_never_overwrites_an_existing_brand_scope():
    db = _CaptureDB()
    existing = ExternalItemMap(
        system="grubops",
        scope="human-brand",
        mm_kind="product",
        external_ref="r1",
        external_type="RECIPE",
        match_method="manual",
        approved=True,
    )

    _upsert(
        db,
        existing,
        SyncSummary(),
        kind="product",
        product_id=uuid.uuid4(),
        option_id=None,
        candidate=Candidate(
            item_id="r1", name="Name", brand_id="provider-brand", grubops_type="RECIPE"
        ),
        score=1.0,
        method="exact",
    )

    assert existing.scope == "human-brand"


def test_approved_grubops_rows_have_a_database_brand_scope_guard():
    constraint = next(
        item
        for item in ExternalItemMap.__table__.constraints
        if item.name == "ck_external_item_map_grubops_scope"
    )

    assert "scope IS NOT NULL" in str(constraint.sqltext)
    assert "btrim(scope) <> ''" in str(constraint.sqltext)


# ─── Rows whose GrubOps item left the menu are retired (2026-12-15) ───────────


async def test_vanished_items_are_unapproved_and_live_ones_kept():
    """The ten retired Cookie Melt sizes stayed approved after GrubOps dropped
    them, so the reconcile pushed them out of stock every tick for ever."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.services.grubops import grubops_mapping

    def row(kind, ref, sub=None, notes=None):
        return SimpleNamespace(
            external_type=kind,
            external_ref=ref,
            external_sub_ref=sub,
            approved=True,
            notes=notes,
        )

    gone_recipe = row("RECIPE", "r-gone")
    live_recipe = row("RECIPE", "r-live")
    gone_option = row("MODIFIER", "r-live", "m-gone", notes="hand-fixed")
    live_option = row("MODIFIER", "r-live", "m-live")
    nested = row("NESTED_MODIFIER", "r-live", "m-live")  # never judged here
    result = MagicMock()
    result.scalars.return_value.all.return_value = [
        gone_recipe,
        live_recipe,
        gone_option,
        live_option,
        nested,
    ]
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)

    retired = await grubops_mapping._retire_vanished(db, {"r-live", "m-live"})

    assert retired == 2
    assert (gone_recipe.approved, gone_option.approved) == (False, False)
    assert live_recipe.approved and live_option.approved and nested.approved
    assert gone_option.notes.startswith("hand-fixed\n")
    assert "no longer on the GrubOps menu" in gone_recipe.notes
