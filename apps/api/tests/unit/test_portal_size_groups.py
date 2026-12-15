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
