"""Sized items on non-Foodics portals: the neutral groups + the deliveroo draft upsert."""

import uuid
from decimal import Decimal
from types import SimpleNamespace as NS

from app.services.aggregators import portal_options
from app.services.providers.deliveroo_provider import _upsert_size_modifiers


def _opt(name, price, order, *, active=True, agg=None, ar=None):
    return NS(
        id=uuid.uuid4(),
        sku=f"FM-{name}",
        name=name,
        price=Decimal(price),
        aggregator_price=agg,
        is_active=active,
        display_order=order,
        translations={"ar": {"name": ar}} if ar else {},
    )


def _size_pm(options):
    mod = NS(
        reference="mod_x_cm",
        name="Your Choice of Size",
        translations={"ar": {"name": "اختيارك للحجم"}},
        options=options,
    )
    return NS(modifier=mod, minimum_options=1, maximum_options=1, display_order=0)


def test_build_groups_prices_order_soldout_and_inactive():
    o250 = _opt("250 grams", "45", 0, ar="250 غرام")
    o500 = _opt("500 grams", "75", 1, agg=Decimal("80"))
    o750 = _opt("750 grams", "105", 2)
    old = _opt("1 kg", "150", 3, active=False)
    groups = portal_options.build_groups(
        [_size_pm([o750, old, o500, o250])], sold_out_option_ids={o750.id}
    )
    assert len(groups) == 1
    g = groups[0]
    assert (g.name, g.name_ar, g.min_select, g.max_select) == (
        "Your Choice of Size",
        "اختيارك للحجم",
        1,
        1,
    )
    assert [(o.name, o.price, o.sold_out) for o in g.options] == [
        ("250 grams", Decimal("45"), False),
        ("500 grams", Decimal("80"), False),  # the marketplace price wins
        ("750 grams", Decimal("105"), True),
    ]
    assert g.options[0].name_ar == "250 غرام"
    assert g.options[1].name_ar == "500 grams"  # no Arabic → English


def test_build_groups_drops_a_group_with_no_live_option():
    assert (
        portal_options.build_groups([_size_pm([_opt("x", "1", 0, active=False)])]) == []
    )


def _groups_json(sold_750=True):
    return [
        {
            "name": "Your Choice of Size",
            "name_ar": "اختيارك للحجم",
            "min": 1,
            "max": 1,
            "options": [
                {
                    "name": "250 grams",
                    "name_ar": "250 غرام",
                    "price": "45",
                    "sold_out": False,
                },
                {
                    "name": "500 grams",
                    "name_ar": "500 غرام",
                    "price": "75",
                    "sold_out": False,
                },
                {
                    "name": "750 grams",
                    "name_ar": "750 غرام",
                    "price": "105",
                    "sold_out": sold_750,
                },
            ],
        }
    ]


def test_deliveroo_size_modifier_created_with_minor_overrides():
    template = {
        "id": "c0",
        "type": "CHOICE",
        "name": {"en": "3 Pieces"},
        "price_info": {"price": 0, "overrides": []},
        "product_type": None,
        "image": {"is_ai_enhanced": False},
    }
    item = {"id": "it1", "type": "ITEM", "modifier_ids": []}
    menu = {"items": [template, item], "modifiers": []}
    rep = _upsert_size_modifiers(menu, item, _groups_json())
    assert len(menu["modifiers"]) == 1
    mod = menu["modifiers"][0]
    assert mod["type"] == "size-modification"
    assert (mod["min_selection"], mod["max_selection"]) == (1, 1)
    assert item["modifier_ids"] == [mod["id"]]
    choices = {c["id"]: c for c in menu["items"] if c["type"] == "CHOICE"}
    names = [choices[i]["name"]["en"] for i in mod["item_ids"]]
    assert names == ["250 grams", "500 grams"]  # sold-out 750 g left off
    prices = [choices[i]["price_info"]["overrides"][0] for i in mod["item_ids"]]
    assert [(p["type"], p["id"], p["price"]) for p in prices] == [
        ("MODIFIER", mod["id"], 4500),
        ("MODIFIER", mod["id"], 7500),
    ]
    assert rep["Your Choice of Size"]["omitted_sold_out"] == ["750 grams"]


def test_deliveroo_upsert_is_idempotent_and_shares_choices():
    item_a = {"id": "a", "type": "ITEM", "modifier_ids": []}
    item_b = {"id": "b", "type": "ITEM", "modifier_ids": []}
    menu = {"items": [item_a, item_b], "modifiers": []}
    _upsert_size_modifiers(menu, item_a, _groups_json(sold_750=False))
    _upsert_size_modifiers(
        menu, item_a, _groups_json(sold_750=False)
    )  # again: no dupes
    _upsert_size_modifiers(menu, item_b, _groups_json(sold_750=False))
    assert len(menu["modifiers"]) == 2  # one per item
    choices = [c for c in menu["items"] if c["type"] == "CHOICE"]
    assert len(choices) == 3  # "250/500/750 grams" shared by both items' groups
    for c in choices:
        assert len(c["price_info"]["overrides"]) == 2  # one override per group


def test_deliveroo_unlink_items_only_touches_targets():
    from app.services.providers.deliveroo_provider import _unlink_items

    menu = {
        "categories": [
            {"id": "c1", "item_ids": ["old1", "new1", "old2"]},
            {"id": "c2", "item_ids": ["x"]},
        ]
    }
    assert _unlink_items(menu, {"old1", "old2"}) == ["old1", "old2"]
    assert menu["categories"][0]["item_ids"] == ["new1"]
    assert menu["categories"][1]["item_ids"] == ["x"]


def test_a_conditional_group_never_reaches_a_marketplace():
    """ "Sleeve — only with 9 Pieces" cannot be said on a portal, so it stays
    off every portal rather than being sold on every size (migration 337)."""
    size = _size_pm([_opt("9 Pieces", "135", 0)])
    sleeve = NS(
        modifier=NS(
            reference="mod_xmas_sleeve",
            name="Christmas Box Sleeve",
            translations={},
            options=[_opt("Christmas Box Sleeve", "10", 0)],
        ),
        minimum_options=0,
        maximum_options=1,
        display_order=1,
        requires_option_id=size.modifier.options[0].id,
    )
    assert [g.name for g in portal_options.build_groups([size, sleeve])] == [
        "Your Choice of Size"
    ]
    sleeve.requires_option_id = None  # on a mix box it is unconditional
    groups = portal_options.build_groups([size, sleeve])
    assert [(g.name, g.min_select, g.max_select) for g in groups] == [
        ("Your Choice of Size", 1, 1),
        ("Christmas Box Sleeve", 0, 1),
    ]


def test_deliveroo_optional_single_pick_is_a_variation_not_a_size():
    item = {"id": "it1", "type": "ITEM", "modifier_ids": []}
    menu = {"items": [item], "modifiers": []}
    group = {
        "name": "Christmas Box Sleeve",
        "name_ar": "غلاف علبة الكريسماس",
        "min": 0,
        "max": 1,
        "options": [
            {
                "name": "Christmas Box Sleeve",
                "name_ar": "غلاف",
                "price": "10",
                "sold_out": False,
            }
        ],
    }
    _upsert_size_modifiers(menu, item, [group])
    mod = menu["modifiers"][0]
    assert mod["type"] == "product-variation"  # "add-on" is not a Deliveroo type
    assert (mod["min_selection"], mod["max_selection"]) == (0, 1)


# ── no sellable size on the DSO draft (FG0151, 2026-12-17) ─────────────────────
# A sized item is priced 0 with its price on a required size group. When every
# size is out, the group would be left with no option and the item listed for
# AED 0; these pin the pure helpers that stop that.


def _all_sold_out():
    groups = _groups_json(sold_750=True)
    for o in groups[0]["options"]:
        o["sold_out"] = True
    return groups


def test_deliveroo_all_sizes_out_leaves_an_empty_required_group_that_is_dropped():
    from app.services.providers.deliveroo_provider import (
        _drop_empty_required_groups,
        _unsellable_reason,
    )

    item = {"id": "it1", "type": "ITEM", "price_info": {"price": 0}}
    menu = {"items": [item], "modifiers": []}
    rep = _upsert_size_modifiers(menu, item, _all_sold_out())
    assert rep["Your Choice of Size"]["listed"] == []
    dropped = _drop_empty_required_groups(menu, item)
    assert dropped == ["Your Choice of Size"]
    # never left on the item nor in the draft
    assert item["modifier_ids"] == []
    assert menu["modifiers"] == []
    reason = _unsellable_reason(menu, item, dropped=dropped, check_price=True)
    assert reason and "Your Choice of Size" in reason


def test_deliveroo_a_size_that_goes_out_comes_off_an_existing_group():
    item = {"id": "it1", "type": "ITEM", "modifier_ids": []}
    menu = {"items": [item], "modifiers": []}
    _upsert_size_modifiers(menu, item, _groups_json(sold_750=False))
    mod = menu["modifiers"][0]
    assert len(mod["item_ids"]) == 3
    _upsert_size_modifiers(menu, item, _groups_json(sold_750=True))
    names = {
        c["id"]: c["name"]["en"] for c in menu["items"] if c.get("type") == "CHOICE"
    }
    assert [names[i] for i in mod["item_ids"]] == ["250 grams", "500 grams"]
    # back in stock: listed again, in the same group, not a duplicate
    _upsert_size_modifiers(menu, item, _groups_json(sold_750=False))
    assert len(menu["modifiers"]) == 1
    assert sorted(names[i] for i in mod["item_ids"]) == [
        "250 grams",
        "500 grams",
        "750 grams",
    ]


def test_deliveroo_existing_group_emptied_is_dropped_with_its_overrides():
    from app.services.providers.deliveroo_provider import _drop_empty_required_groups

    item = {"id": "it1", "type": "ITEM", "modifier_ids": []}
    menu = {"items": [item], "modifiers": []}
    _upsert_size_modifiers(menu, item, _groups_json(sold_750=False))
    mod_id = menu["modifiers"][0]["id"]
    _upsert_size_modifiers(menu, item, _all_sold_out())
    assert menu["modifiers"][0]["item_ids"] == []
    assert _drop_empty_required_groups(menu, item) == ["Your Choice of Size"]
    assert item["modifier_ids"] == [] and menu["modifiers"] == []
    for c in menu["items"]:
        if c.get("type") == "CHOICE":
            assert all(
                ov.get("id") != mod_id for ov in c["price_info"]["overrides"]
            )  # no override left pointing at a deleted group


def test_deliveroo_shared_empty_group_is_detached_but_kept_for_its_other_item():
    from app.services.providers.deliveroo_provider import _drop_empty_required_groups

    mod = {"id": "m1", "name": {"en": "Size"}, "min_selection": 1, "item_ids": []}
    a = {"id": "a", "modifier_ids": ["m1"]}
    b = {"id": "b", "modifier_ids": ["m1"]}
    menu = {"items": [a, b], "modifiers": [mod]}
    assert _drop_empty_required_groups(menu, a) == ["Size"]
    assert a["modifier_ids"] == [] and b["modifier_ids"] == ["m1"]
    assert menu["modifiers"] == [mod]


def test_deliveroo_optional_empty_group_is_not_a_reason_to_unlist():
    from app.services.providers.deliveroo_provider import (
        _drop_empty_required_groups,
        _unsellable_reason,
    )

    size = {"id": "s", "min_selection": 1, "item_ids": ["c1"], "name": {"en": "S"}}
    extra = {"id": "x", "min_selection": 0, "item_ids": [], "name": {"en": "X"}}
    item = {"id": "it1", "modifier_ids": ["s", "x"], "price_info": {"price": 0}}
    menu = {"items": [item], "modifiers": [size, extra]}
    assert _drop_empty_required_groups(menu, item) == []
    assert item["modifier_ids"] == ["s", "x"]
    assert _unsellable_reason(menu, item, dropped=[], check_price=True) is None


def test_deliveroo_unsellable_reason_zero_price_needs_a_priced_size():
    from app.services.providers.deliveroo_provider import _unsellable_reason

    menu = {"modifiers": []}
    zero = {"id": "z", "price_info": {"price": 0}, "modifier_ids": []}
    assert _unsellable_reason(menu, zero, dropped=[], check_price=True) == (
        "priced 0 with no size to choose"
    )
    # caller did not describe the groups: an unset price is the reviewer's
    assert _unsellable_reason(menu, zero, dropped=[], check_price=False) is None
    priced = {"id": "p", "price_info": {"price": 4500}, "modifier_ids": []}
    assert _unsellable_reason(menu, priced, dropped=[], check_price=True) is None


def test_deliveroo_unlink_items_handles_the_items_link_shape():
    from app.services.providers.deliveroo_provider import _unlink_items

    menu = {
        "categories": [
            {"id": "c1", "items": [{"id": "a"}, {"id": "b"}]},
            {"id": "c2", "items": ["a", "c"]},
        ]
    }
    assert _unlink_items(menu, {"a"}) == ["a"]
    assert menu["categories"][0]["items"] == [{"id": "b"}]
    assert menu["categories"][1]["items"] == ["c"]
