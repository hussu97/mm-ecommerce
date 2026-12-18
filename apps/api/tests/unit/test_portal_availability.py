"""The direct-portal availability reconcile (DSO's Careem / noon / Keeta).

The planner, the portal parsers and the writers are pure or stubbed, so these
run without a database or a portal. What they pin down is the behaviour the
2026-12-16 audit needed: MM's answer reaches each portal either way, a product
scoped away from the branch is only ever taken off, a shared size code is never
written on a guess, nothing unmatched is written, and nothing is written at all
unless the channel is listed live.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.aggregators import portal_availability as pa
from app.services.aggregators.portal_availability import (
    OPTION,
    PRODUCT,
    DesiredState,
    PortalItem,
    Resolution,
    plan_channel,
)

P_FUDGE = uuid.uuid4()
P_SLICE = uuid.uuid4()
P_COFFEE = uuid.uuid4()
P_BOX = uuid.uuid4()
P_BOX2 = uuid.uuid4()
O_BOX_6 = uuid.uuid4()
O_BOX_9 = uuid.uuid4()
O_BOX2_9 = uuid.uuid4()


def _desired(
    off_products=(), away=(), off_options=(), until_products=None, until_options=None
) -> DesiredState:
    return DesiredState(
        off_products=frozenset(set(off_products) | set(away)),
        away_products=frozenset(away),
        off_options=frozenset(off_options),
        until_products=until_products or {},
        until_options=until_options or {},
    )


def _p(ref, name, available, channel="careem"):
    return PortalItem(channel, PRODUCT, ref, name, available)


def _o(ref, name, available, parent_ref, parent_name, group="g1", channel="careem"):
    return PortalItem(
        channel,
        OPTION,
        ref,
        name,
        available,
        parent_ref=parent_ref,
        parent_name=parent_name,
        group_ref=group,
    )


# ── planner ───────────────────────────────────────────────────────────────────


def test_pushes_mm_either_way_and_counts_what_already_agrees():
    items = [
        _p("1", "Fudge Brownies", False),  # stock exists, held off on the portal
        _p("2", "Lemon Cake Slice", True),  # 0 stock, live on the portal
        _p("3", "Mix Brownies Box", True),
    ]
    res = Resolution(products={"1": P_FUDGE, "2": P_SLICE, "3": P_BOX}, options={})
    plan = plan_channel("careem", items, res, _desired(off_products=[P_SLICE]))

    by_ref = {c.ref: c.available for c in plan.changes}
    assert by_ref == {"1": True, "2": False}
    assert plan.in_sync == 1
    assert not plan.unmapped and not plan.conflicts


def test_scoped_away_product_is_held_off_never_put_on():
    items = [_p("c", "Spanish Latte", True), _p("d", "Iced Latte", False)]
    res = Resolution(products={"c": P_COFFEE, "d": P_COFFEE}, options={})
    plan = plan_channel("careem", items, res, _desired(away=[P_COFFEE]))

    assert [(c.ref, c.available) for c in plan.changes] == [("c", False)]
    assert "scope" in plan.changes[0].reason
    assert plan.in_sync == 1


def test_off_only_holds_back_every_put_on():
    items = [_p("1", "Fudge Brownies", False), _p("2", "Slice", True)]
    res = Resolution(products={"1": P_FUDGE, "2": P_SLICE}, options={})
    plan = plan_channel(
        "careem", items, res, _desired(off_products=[P_SLICE]), direction_off_only=True
    )
    assert [(c.ref, c.available) for c in plan.changes] == [("2", False)]
    assert [(c.ref, c.available) for c in plan.held] == [("1", True)]


def test_unmatched_items_are_reported_never_planned():
    items = [_p("1", "Mystery Cake", True), _o("o1", "6 Pieces", True, "1", "Mystery")]
    plan = plan_channel("careem", items, Resolution({}, {}), _desired())
    assert plan.changes == []
    # The product is reported; its options are skipped with it.
    assert [i.ref for i in plan.unmapped] == ["1"]


def test_option_follows_mm_and_is_left_alone_while_its_product_is_off():
    items = [
        _p("b", "Mix Brownies Box", True),
        _o("b6", "6 Pieces", True, "b", "Mix Brownies Box"),
        _o("b9", "9 Pieces", True, "b", "Mix Brownies Box"),
        _p("x", "Off Box", False),
        _o("x9", "9 Pieces", True, "x", "Off Box"),
    ]
    res = Resolution(
        products={"b": P_BOX, "x": P_BOX2},
        options={("b", "b6"): O_BOX_6, ("b", "b9"): O_BOX_9, ("x", "x9"): O_BOX2_9},
    )
    plan = plan_channel(
        "careem",
        items,
        res,
        _desired(off_products=[P_BOX2], off_options=[O_BOX_9, O_BOX2_9]),
    )
    assert [(c.ref, c.available) for c in plan.changes] == [("b9", False)]
    assert plan.changes[0].group_ref == "g1"


def test_shared_option_code_written_only_when_every_carrier_agrees():
    # noon reuses one option item code across products.
    items = [
        _p("A", "Brownie Box", True, channel="noon"),
        _p("B", "Cookie Box", True, channel="noon"),
        _o("SHARED9", "9 Pieces", True, "A", "Brownie Box", channel="noon"),
        _o("SHARED9", "9 Pieces", True, "B", "Cookie Box", channel="noon"),
    ]
    res = Resolution(
        products={"A": P_BOX, "B": P_BOX2},
        options={("A", "SHARED9"): O_BOX_9, ("B", "SHARED9"): O_BOX2_9},
    )
    disagree = plan_channel("noon", items, res, _desired(off_options=[O_BOX_9]))
    assert disagree.changes == []
    assert disagree.conflicts == [
        {
            "ref": "SHARED9",
            "name": "9 Pieces",
            "on_for": ["Cookie Box"],
            "off_for": ["Brownie Box"],
        }
    ]

    agree = plan_channel("noon", items, res, _desired(off_options=[O_BOX_9, O_BOX2_9]))
    assert [(c.ref, c.available) for c in agree.changes] == [("SHARED9", False)]
    assert agree.changes[0].parent_name == "2 products"


def test_until_carries_mm_back_in_stock_time_on_off_changes_only():
    back = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc)
    items = [_p("2", "Slice", True)]
    res = Resolution(products={"2": P_SLICE}, options={})
    plan = plan_channel(
        "noon",
        items,
        res,
        _desired(off_products=[P_SLICE], until_products={P_SLICE: back}),
    )
    assert plan.changes[0].until == back


# ── parsers ───────────────────────────────────────────────────────────────────


def test_noon_outlet_menu_reads_outlet_oos_and_options_per_parent():
    details = {
        "data": {
            "menu": {
                "items": [
                    {
                        "itemCode": "I1A",
                        "itemType": "main",
                        "nameEn": "Brownie Box",
                        "isActive": True,
                        "isOos": False,
                        "modifiers": ["MD1"],
                    },
                    {
                        "itemCode": "I2A",
                        "itemType": "main",
                        "nameEn": "Retired",
                        "isActive": False,
                        "isOos": False,
                    },
                    {"itemCode": "I6B", "itemType": "modifier", "nameEn": "6 Pieces"},
                    {
                        "itemCode": "I9B",
                        "itemType": "modifier",
                        "nameEn": "9 Pieces",
                        "isOos": True,
                    },
                ],
                "modifiers": [
                    {
                        "modifierCode": "MD1",
                        "options": [{"itemCode": "I6B"}, {"itemCode": "I9B"}],
                    }
                ],
            }
        }
    }
    items, skipped = pa.parse_noon_outlet_menu(details)
    assert [(i.kind, i.ref, i.available, i.parent_ref) for i in items] == [
        (PRODUCT, "I1A", True, None),
        (OPTION, "I6B", True, "I1A"),
        (OPTION, "I9B", False, "I1A"),
    ]
    assert skipped and "Retired" in skipped[0]


def test_keeta_shop_menu_expands_shared_choice_groups():
    payload = {
        "spus": [
            {
                "id": 11,
                "name": "Lotus Cookie Melt",
                "status": 1,
                "skuList": [{"choiceGroupIdList": [500]}],
            },
            {
                "id": 12,
                "name": "Nutella Cookie Melt",
                "status": 0,
                "skuList": [{"choiceGroupIdList": [500]}],
            },
        ],
        "choiceGroups": [
            {
                "id": 500,
                "choiceGroupSkuList": [
                    {"id": 1, "name": "250 grams", "status": 1},
                    {"id": 2, "name": "500 grams", "status": 0},
                ],
            },
        ],
    }
    items = pa.parse_keeta_shop_menu(payload)
    products = [(i.ref, i.available) for i in items if i.kind == PRODUCT]
    options = [(i.ref, i.parent_ref, i.available) for i in items if i.kind == OPTION]
    assert products == [("11", True), ("12", False)]
    assert options == [
        ("500:1", "11", True),
        ("500:2", "11", False),
        ("500:1", "12", True),
        ("500:2", "12", False),
    ]


def test_noon_minutes_follows_mm_until_else_a_standing_day():
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert pa.noon_minutes(None, now) == pa.NOON_STANDING_OOS_MINUTES
    assert pa.noon_minutes(now + timedelta(minutes=90, seconds=5), now) == 91
    assert pa.noon_minutes(now - timedelta(minutes=5), now) == 1
    assert pa.noon_minutes(now + timedelta(days=3), now) == pa.NOON_STANDING_OOS_MINUTES


# ── gates + writers ───────────────────────────────────────────────────────────


@pytest.fixture
def live(monkeypatch):
    def _set(value: str, direction: str = "both"):
        monkeypatch.setattr(pa.settings, "PORTAL_AVAILABILITY_LIVE_CHANNELS", value)
        monkeypatch.setattr(pa.settings, "PORTAL_AVAILABILITY_DIRECTION", direction)

    return _set


def _plan_with(channel, *changes):
    plan = pa.ChannelPlan(channel)
    plan.changes.extend(changes)
    return plan


def _change(channel, kind, ref, available, group=None, until=None):
    return pa.Change(channel, kind, ref, ref, available, group_ref=group, until=until)


async def test_nothing_is_written_unless_the_channel_is_live(live, monkeypatch):
    live("")
    careem = AsyncMock()
    noon = AsyncMock()
    monkeypatch.setattr(pa, "write_careem", careem)
    monkeypatch.setattr(pa, "write_noon", noon)
    plans = [
        _plan_with("careem", _change("careem", PRODUCT, "1", False)),
        _plan_with("noon", _change("noon", PRODUCT, "I1A", False)),
    ]
    await pa.apply_plans(plans, {"sessions": {}})
    careem.assert_not_awaited()
    noon.assert_not_awaited()
    assert [p.live for p in plans] == [False, False]

    live("noon")
    await pa.apply_plans(plans, {"sessions": {"noon": object()}, "noon_outlet": "X"})
    careem.assert_not_awaited()
    noon.assert_awaited_once()


async def test_careem_writes_products_and_gates_sizes_on_their_own_token(monkeypatch):
    from app.services.providers import careem_provider as cp

    update = AsyncMock()
    sizes = AsyncMock()
    monkeypatch.setattr(cp.provider, "update_product", update)
    monkeypatch.setattr(cp.provider, "set_customization_option_statuses", sizes)
    group = {"id": 77, "options": [{"id": 1, "status": "ACTIVE"}]}
    plan = _plan_with(
        "careem",
        _change("careem", PRODUCT, "10", False),
        _change("careem", OPTION, "1", False, group="77"),
    )
    await pa.write_careem(plan, "s", ("c", "b", "o"), {"77": group}, options_live=False)
    update.assert_awaited_once()
    assert update.await_args.kwargs["status"] == "INACTIVE"
    sizes.assert_not_awaited()
    assert any("careem:options" in s for s in plan.skipped)

    plan2 = _plan_with("careem", _change("careem", OPTION, "1", False, group="77"))
    await pa.write_careem(plan2, "s", ("c", "b", "o"), {"77": group}, options_live=True)
    sizes.assert_awaited_once()
    assert sizes.await_args.args[4] is group
    assert sizes.await_args.args[5] == {"1": "INACTIVE"}


async def test_careem_size_write_echoes_the_group_changing_only_status(monkeypatch):
    from app.services.providers import careem_provider as cp

    raw = AsyncMock()
    monkeypatch.setattr(cp.provider, "request_raw", raw)
    group = {
        "id": 9,
        "name": "Size",
        "options": [
            {
                "id": 1,
                "name": "6 Pieces",
                "price": 100,
                "priority": 1,
                "catalogId": 5,
                "status": "ACTIVE",
                "nestedGroups": [],
            },
            {
                "id": 2,
                "name": "9 Pieces",
                "price": 145,
                "priority": 2,
                "catalogId": 5,
                "status": "ACTIVE",
            },
        ],
    }
    await cp.provider.set_customization_option_statuses(
        "s", "c", "b", "o", group, {"2": "INACTIVE"}
    )
    method, url = raw.await_args.args[1], raw.await_args.args[2]
    body = raw.await_args.kwargs["json_body"]
    assert method == "PUT" and url.endswith("/catalog-customization-groups/9")
    assert body == {
        "options": [
            {
                "id": 1,
                "name": "6 Pieces",
                "price": 100,
                "priority": 1,
                "catalogId": 5,
                "status": "ACTIVE",
            },
            {
                "id": 2,
                "name": "9 Pieces",
                "price": 145,
                "priority": 2,
                "catalogId": 5,
                "status": "INACTIVE",
            },
        ]
    }


async def test_noon_batches_on_and_off_with_their_own_minutes(monkeypatch):
    from app.services.providers import noon_provider as np

    oos = AsyncMock()
    monkeypatch.setattr(np.provider, "set_outlet_items_oos", oos)
    plan = _plan_with(
        "noon",
        _change("noon", PRODUCT, "I1A", False),
        _change("noon", OPTION, "I9B", False),
        _change("noon", PRODUCT, "I3A", True),
    )
    await pa.write_noon(plan, "s", "MLTNGMG2B1")
    calls = {
        c.kwargs["minutes"]: sorted(c.kwargs["item_codes"]) for c in oos.await_args_list
    }
    assert calls == {pa.NOON_STANDING_OOS_MINUTES: ["I1A", "I9B"], 0: ["I3A"]}
    assert all(c.kwargs["outlet_code"] == "MLTNGMG2B1" for c in oos.await_args_list)
    assert len(plan.applied) == 3


async def test_a_failed_write_is_recorded_and_the_rest_still_go(monkeypatch):
    from app.services.providers import careem_provider as cp

    update = AsyncMock(side_effect=[RuntimeError("boom"), None])
    monkeypatch.setattr(cp.provider, "update_product", update)
    plan = _plan_with(
        "careem",
        _change("careem", PRODUCT, "1", False),
        _change("careem", PRODUCT, "2", True),
    )
    await pa.write_careem(plan, "s", ("c", "b", "o"), {}, options_live=False)
    assert len(plan.write_errors) == 1 and len(plan.applied) == 1


async def test_keeta_plan_turns_changes_into_worker_writes(monkeypatch, live):
    live("keeta")
    db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = uuid.uuid4()
    db.execute.return_value = found
    monkeypatch.setattr(
        pa, "desired_state", AsyncMock(return_value=_desired(off_options=[O_BOX_9]))
    )
    monkeypatch.setattr(
        pa,
        "resolve",
        AsyncMock(
            return_value=Resolution(
                products={"11": P_BOX, "12": P_SLICE},
                options={("11", "500:2"): O_BOX_9},
            )
        ),
    )
    payload = {
        "spus": [
            {
                "id": 11,
                "name": "Box",
                "status": 1,
                "skuList": [{"choiceGroupIdList": [500]}],
            },
            {"id": 12, "name": "Slice", "status": 0, "skuList": [{}]},
        ],
        "choiceGroups": [
            {
                "id": 500,
                "minNumber": 1,
                # A second size stays on, so the group is never left empty.
                "choiceGroupSkuList": [
                    {"id": 2, "name": "9", "status": 1},
                    {"id": 3, "name": "6", "status": 1},
                ],
            }
        ],
    }
    plan, writes = await pa.plan_keeta_shop(db, shop_id="1644170195", payload=payload)
    assert writes == {
        "spu": {"12": 1},
        "choice_skus": [{"group_id": "500", "sku_id": "2", "status": 0}],
        "dry_run": False,
    }

    live("")
    _, writes = await pa.plan_keeta_shop(db, shop_id="1644170195", payload=payload)
    assert writes["dry_run"] is True


# ── Keeta's minimum-selection rule (107000602) ────────────────────────────────

P_KINDER = uuid.uuid4()
O_KINDER_3 = uuid.uuid4()
O_KINDER_6 = uuid.uuid4()


def _kinder_payload(spu_on, three_on, six_on, *, min_number=1, extra_spu=False):
    group = {
        "id": 115768373,
        "choiceGroupSkuList": [
            {"id": 679733627, "name": "3 Pieces", "status": 1 if three_on else 0},
            {"id": 679733628, "name": "6 Pieces", "status": 1 if six_on else 0},
        ],
    }
    if min_number is not None:
        group["minNumber"] = min_number
    spus = [
        {
            "id": 75328984,
            "name": "Kinder Cookies",
            "status": 1 if spu_on else 0,
            "skuList": [{"choiceGroupIdList": [115768373]}],
        }
    ]
    if extra_spu:
        spus.append(
            {
                "id": 75328985,
                "name": "Kinder Cookies Box",
                "status": 1,
                "skuList": [{"choiceGroupIdList": [115768373]}],
            }
        )
    return {"spus": spus, "choiceGroups": [group]}


async def _plan_kinder(monkeypatch, payload, *, off_options, extra_spu=False):
    db = AsyncMock()
    found = MagicMock()
    found.scalar_one_or_none.return_value = uuid.uuid4()
    db.execute.return_value = found
    monkeypatch.setattr(
        pa, "desired_state", AsyncMock(return_value=_desired(off_options=off_options))
    )
    products = {"75328984": P_KINDER}
    options = {
        ("75328984", "115768373:679733627"): O_KINDER_3,
        ("75328984", "115768373:679733628"): O_KINDER_6,
    }
    if extra_spu:
        products["75328985"] = P_BOX
        options[("75328985", "115768373:679733627")] = O_KINDER_3
        options[("75328985", "115768373:679733628")] = O_KINDER_6
    monkeypatch.setattr(
        pa,
        "resolve",
        AsyncMock(return_value=Resolution(products=products, options=options)),
    )
    return await pa.plan_keeta_shop(db, shop_id="1644170195", payload=payload)


async def test_keeta_last_size_out_takes_the_product_off_not_the_size(
    monkeypatch, live
):
    """The 2026-12-16 failure: 6 Pieces already off, 3 Pieces going off would
    leave the required group empty, which Keeta refuses (107000602) — so the
    product goes off and no size write that leaves zero is sent."""
    live("keeta")
    plan, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(spu_on=True, three_on=True, six_on=False),
        off_options=[O_KINDER_3, O_KINDER_6],
    )
    assert writes["spu"] == {"75328984": 0}
    assert writes["choice_skus"] == []
    assert any("3 Pieces" in s and "kept on" in s for s in plan.skipped)
    assert plan.summary()["to_off"] == 1 and plan.summary()["to_on"] == 0

    # The next tick: product off, the kept size still on — nothing to write.
    plan, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(spu_on=False, three_on=True, six_on=False),
        off_options=[O_KINDER_3, O_KINDER_6],
    )
    assert writes["spu"] == {} and writes["choice_skus"] == []


async def test_keeta_every_size_going_out_at_once_keeps_one_on(monkeypatch, live):
    live("keeta")
    _, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(spu_on=True, three_on=True, six_on=True),
        off_options=[O_KINDER_3, O_KINDER_6],
    )
    assert writes["spu"] == {"75328984": 0}
    # One size off is fine (one stays on); the second would empty the group.
    assert writes["choice_skus"] == [
        {"group_id": "115768373", "sku_id": "679733628", "status": 0}
    ]


async def test_keeta_product_coming_back_turns_a_size_on_with_it(monkeypatch, live):
    """Back in MM with 6 Pieces: the size goes on (before the stale 3 Pieces
    goes off, so the group never empties) and the product goes on."""
    live("keeta")
    plan, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(spu_on=False, three_on=True, six_on=False),
        off_options=[O_KINDER_3],
    )
    assert writes["spu"] == {"75328984": 1}
    assert writes["choice_skus"] == [
        {"group_id": "115768373", "sku_id": "679733628", "status": 1},
        {"group_id": "115768373", "sku_id": "679733627", "status": 0},
    ]
    assert plan.skipped == []


async def test_keeta_mixed_sizes_are_written_as_before(monkeypatch, live):
    live("keeta")
    plan, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(spu_on=True, three_on=True, six_on=True),
        off_options=[O_KINDER_3],
    )
    assert writes["spu"] == {}
    assert writes["choice_skus"] == [
        {"group_id": "115768373", "sku_id": "679733627", "status": 0}
    ]
    assert plan.skipped == []


async def test_keeta_starved_shared_group_takes_every_carrier_off(monkeypatch, live):
    """A group with no `minNumber` in the read is taken to need one size, and
    every matched product carrying it goes off."""
    live("keeta")
    _, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(
            spu_on=True, three_on=True, six_on=False, min_number=None, extra_spu=True
        ),
        off_options=[O_KINDER_3, O_KINDER_6],
        extra_spu=True,
    )
    assert writes["spu"] == {"75328984": 0, "75328985": 0}
    assert writes["choice_skus"] == []


async def test_keeta_optional_group_may_go_all_off(monkeypatch, live):
    live("keeta")
    _, writes = await _plan_kinder(
        monkeypatch,
        _kinder_payload(spu_on=True, three_on=True, six_on=False, min_number=0),
        off_options=[O_KINDER_3, O_KINDER_6],
    )
    assert writes["spu"] == {}
    assert writes["choice_skus"] == [
        {"group_id": "115768373", "sku_id": "679733627", "status": 0}
    ]


async def test_sweep_is_a_no_op_when_the_loop_is_off(monkeypatch):
    monkeypatch.setattr(pa.settings, "PORTAL_AVAILABILITY_RECONCILE_ENABLED", False)
    assert await pa.sweep_once() == {}


def test_render_lists_every_line_the_owner_reviews():
    plan = pa.ChannelPlan("careem")
    plan.changes.append(_change("careem", PRODUCT, "1", False))
    plan.held.append(_change("careem", PRODUCT, "2", True))
    plan.conflicts.append({"ref": "S", "name": "9", "on_for": ["a"], "off_for": ["b"]})
    plan.unmapped.append(_p("3", "Mystery", True))
    text = pa.render("Dubai Silicon Oasis", [plan, pa.ChannelPlan("noon", error="x")])
    assert "OFF 1" in text and "HELD ON 2" in text and "CONFLICT 9" in text
    assert "UNMATCHED product Mystery" in text and "noon: ERROR x" in text
    assert "[dry run]" in text


def test_product_with_every_size_out_is_not_pushed_on():
    # noon marks a product out when all its sizes are out and ignores an "on"
    # (Lotus Cookie Melt at DSO, 2026-12-16); re-sending it every tick is noise.
    items = [
        _p("L", "Lotus Cookie Melt", False, channel="noon"),
        _o("L250", "250 grams", False, "L", "Lotus Cookie Melt", channel="noon"),
        _o("L500", "500 grams", False, "L", "Lotus Cookie Melt", channel="noon"),
    ]
    res = Resolution(
        products={"L": P_BOX},
        options={("L", "L250"): O_BOX_6, ("L", "L500"): O_BOX_9},
    )
    all_out = plan_channel("noon", items, res, _desired(off_options=[O_BOX_6, O_BOX_9]))
    assert all_out.changes == [] and all_out.in_sync == 3

    # One size back in stock: the product and that size go on.
    one_back = plan_channel("noon", items, res, _desired(off_options=[O_BOX_9]))
    assert {(c.ref, c.available) for c in one_back.changes} == {
        ("L", True),
        ("L250", True),
    }

    # A size MM cannot match: not known to be all out, so MM's "on" stands.
    partial = Resolution(products={"L": P_BOX}, options={("L", "L250"): O_BOX_6})
    unknown = plan_channel("noon", items, partial, _desired(off_options=[O_BOX_6]))
    assert ("L", True) in {(c.ref, c.available) for c in unknown.changes}


# ── Deliveroo (webrom availability + self-serve draft structure) ─────────────

#: The shapes read live from DSO on 2026-12-18: the webrom menu lists products in
#: top-level categories and every choice flat in "Modifiers"; the draft says
#: which product offers which choice. "3 Pieces" is ONE item shared by every
#: brownie and cookie, and it being Off the menu took all of them off.
ROO_MENU = {
    "categories": [
        {
            "id": 1,
            "name": "Modifiers",
            "top_level": False,
            "items": [
                {"id": 900, "name": "3 Pieces", "status": "NOT_OFFERED"},
                {"id": 901, "name": "6 Pieces", "status": "NOT_OFFERED"},
                {"id": 950, "name": "250 grams", "status": "ACTIVE"},
                {"id": 960, "name": "Kinder Cookie", "status": "UNAVAILABLE"},
            ],
        },
        {
            "id": 2,
            "name": "Brownies",
            "top_level": True,
            "items": [
                {"id": 100, "name": "Ferrero Brownies", "status": "ACTIVE"},
                {"id": 101, "name": "Lindor Brownies", "status": "ACTIVE"},
            ],
        },
        {
            "id": 3,
            "name": "Cookie Melt",
            "top_level": True,
            "items": [{"id": 200, "name": "Lotus Cookie Melt", "status": "ACTIVE"}],
        },
        {
            "id": 4,
            "name": "Cakes",
            "top_level": True,
            "items": [{"id": 300, "name": "Basque Cheesecake", "status": "ACTIVE"}],
        },
    ]
}
ROO_DRAFT = {
    "drn_id": "d",
    "menu": {
        "items": [
            {
                "id": "a",
                "type": "ITEM",
                "name": {"en": "Ferrero Brownies"},
                "modifier_ids": ["q"],
            },
            {
                "id": "b",
                "type": "ITEM",
                "name": {"en": "Lindor Brownies"},
                "modifier_ids": ["q"],
            },
            {
                "id": "c",
                "type": "ITEM",
                "name": {"en": "Lotus Cookie Melt"},
                "modifier_ids": ["s"],
            },
            {
                "id": "d",
                "type": "ITEM",
                "name": {"en": "Basque Cheesecake"},
                "modifier_ids": [],
            },
            {"id": "x3", "type": "CHOICE", "name": {"en": "3 Pieces"}},
            {"id": "x6", "type": "CHOICE", "name": {"en": "6 Pieces"}},
            {"id": "g250", "type": "CHOICE", "name": {"en": "250 grams"}},
            {"id": "g500", "type": "CHOICE", "name": {"en": "500 grams"}},
        ],
        "modifiers": [
            {"id": "q", "item_ids": ["x3", "x6"]},
            {"id": "s", "item_ids": ["g250", "g500"]},
        ],
    },
}
P_FERRERO, P_LINDOR, P_LOTUS = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
O_F3, O_F6, O_L3, O_L6, O_LOTUS250 = (uuid.uuid4() for _ in range(5))


def _roo_items():
    items, notes = pa.parse_deliveroo_availability(ROO_MENU, ROO_DRAFT)
    return items, notes


def _roo_resolution():
    return Resolution(
        products={"100": P_FERRERO, "101": P_LINDOR, "200": P_LOTUS, "300": P_SLICE},
        options={
            ("100", "900"): O_F3,
            ("100", "901"): O_F6,
            ("101", "900"): O_L3,
            ("101", "901"): O_L6,
            ("200", "950"): O_LOTUS250,
        },
    )


def test_deliveroo_reads_status_and_links_shared_sizes_through_the_draft():
    items, notes = _roo_items()
    by = {(i.kind, i.parent_ref, i.ref): i for i in items}
    assert by[(PRODUCT, None, "100")].available is True
    # One shared choice, one carrier row per product that offers it.
    assert by[(OPTION, "100", "900")].available is False
    assert by[(OPTION, "101", "900")].available is False
    assert by[(OPTION, "100", "900")].group_ref == "q"
    # A choice only in the Modifiers list (box flavour) is no product's size.
    assert not any(i.ref == "960" for i in items)
    # 500 grams is in the draft but not on the live menu: noted, not invented.
    assert any("500 grams" in n and "not on the live menu" in n for n in notes)
    assert not any(i.kind == OPTION and i.name == "500 grams" for i in items)


def test_deliveroo_puts_shared_sizes_back_when_every_carrier_has_them_on():
    # The 2026-12-18 state: products ACTIVE, 3/6 Pieces Off the menu, MM all on.
    items, _ = _roo_items()
    plan = plan_channel(
        "deliveroo", items, _roo_resolution(), _desired(), off_when_sizes_out=True
    )
    assert {(c.ref, c.available) for c in plan.changes} == {
        ("900", True),
        ("901", True),
    }
    assert all(c.parent_name == "2 products" for c in plan.changes)


def test_deliveroo_shared_size_disagreement_is_a_conflict_not_a_guess():
    items, _ = _roo_items()
    plan = plan_channel(
        "deliveroo",
        items,
        _roo_resolution(),
        _desired(off_options=[O_L6]),  # Lindor's 6 out, Ferrero's 6 on
        off_when_sizes_out=True,
    )
    assert {(c.ref, c.available) for c in plan.changes} == {("900", True)}
    assert [c["ref"] for c in plan.conflicts] == ["901"]


def test_deliveroo_product_with_every_size_out_goes_off_and_stops_voting():
    # Lindor sold out in every size: Lindor itself goes off (it must not wait on
    # a choice Ferrero still sells), and its sizes no longer block Ferrero's.
    items, _ = _roo_items()
    until = datetime(2026, 12, 19, 6, tzinfo=timezone.utc)
    plan = plan_channel(
        "deliveroo",
        items,
        _roo_resolution(),
        _desired(off_options=[O_L3, O_L6], until_options={O_L3: until, O_L6: until}),
        off_when_sizes_out=True,
    )
    changes = {(c.ref, c.available): c for c in plan.changes}
    assert set(changes) == {("101", False), ("900", True), ("901", True)}
    assert changes[("101", False)].until == until
    assert changes[("101", False)].reason == "every size out in MM"
    assert plan.conflicts == []

    # Without the flag (Careem/noon/Keeta behaviour) the sizes conflict instead.
    other = plan_channel(
        "deliveroo", items, _roo_resolution(), _desired(off_options=[O_L3, O_L6])
    )
    assert ("101", False) not in {(c.ref, c.available) for c in other.changes}
    assert sorted(c["ref"] for c in other.conflicts) == ["900", "901"]


def test_deliveroo_product_out_in_mm_and_scoped_away_go_off():
    items, _ = _roo_items()
    plan = plan_channel(
        "deliveroo",
        items,
        _roo_resolution(),
        _desired(off_products=[P_SLICE], away=[P_LOTUS]),
        off_when_sizes_out=True,
    )
    offs = {c.ref for c in plan.changes if not c.available}
    assert offs == {"300", "200"}


def test_deliveroo_target_sets_keep_unplanned_items_and_pick_the_off_state():
    until = datetime(2026, 12, 19, tzinfo=timezone.utc)
    changes = [
        _change("deliveroo", OPTION, "900", True),  # was Off the menu → on
        _change("deliveroo", PRODUCT, "100", False),  # standing → Off the menu
        _change("deliveroo", PRODUCT, "101", False, until=until),  # → Sold out today
    ]
    unavailable, not_offered = pa.deliveroo_target_sets(ROO_MENU, changes)
    # 960 (unplanned, Sold out today) and 901 (unplanned, Off the menu) stay put.
    assert unavailable == ["101", "960"]
    assert not_offered == ["100", "901"]


async def test_deliveroo_writes_one_full_put_only_when_live(monkeypatch, live):
    from app.services.providers import deliveroo_provider as dp

    put = AsyncMock()
    monkeypatch.setattr(dp.provider, "webrom_set_unavailable", put)
    context = {
        "sessions": {"deliveroo": "s"},
        "deliveroo": {"auth": ("693361", "tok"), "menu": ROO_MENU},
    }
    plan = _plan_with("deliveroo", _change("deliveroo", OPTION, "900", True))

    live("careem,noon,keeta")
    await pa.apply_plans([plan], context)
    put.assert_not_awaited()
    assert plan.live is False

    live("careem,noon,keeta,deliveroo")
    await pa.apply_plans([plan], context)
    put.assert_awaited_once()
    assert put.await_args.args[1:] == ("693361", "tok")
    assert put.await_args.kwargs == {"unavailable": ["960"], "not_offered": ["901"]}
    assert plan.applied and not plan.write_errors


async def test_deliveroo_failed_put_is_recorded(monkeypatch):
    from app.services.providers import deliveroo_provider as dp

    monkeypatch.setattr(
        dp.provider,
        "webrom_set_unavailable",
        AsyncMock(side_effect=RuntimeError("429")),
    )
    plan = _plan_with("deliveroo", _change("deliveroo", OPTION, "900", True))
    await pa.write_deliveroo(plan, "s", ("693361", "tok"), ROO_MENU)
    assert len(plan.write_errors) == 1 and not plan.applied


async def test_deliveroo_read_fails_the_channel_without_a_draft(monkeypatch):
    from app.services.providers import deliveroo_provider as dp

    monkeypatch.setattr(
        dp.provider, "webrom_logon", AsyncMock(return_value=("693361", "drn", "tok"))
    )
    monkeypatch.setattr(dp.provider, "webrom_menu", AsyncMock(return_value=ROO_MENU))
    monkeypatch.setattr(
        dp.provider, "selfserve_draft_for_branch", AsyncMock(return_value=None)
    )
    with pytest.raises(pa.AggregatorUnavailableError):
        await pa.read_deliveroo("s", "693361")

    monkeypatch.setattr(
        dp.provider, "selfserve_draft_for_branch", AsyncMock(return_value=ROO_DRAFT)
    )
    items, _, ctx = await pa.read_deliveroo("s", "693361")
    assert ctx["auth"] == ("693361", "tok") and ctx["menu"] is ROO_MENU
    assert dp.provider.selfserve_draft_for_branch.await_args.args[1] == "drn"
    assert any(i.kind == OPTION for i in items)
