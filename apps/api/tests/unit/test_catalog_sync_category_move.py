"""A product's integrator category (L1 menu group) changing in MM must MOVE it on
every marketplace, not just add it to the new one.

Before this, `sync_product` only ever added: FG0151 Cinnamon Roll Cookies moved
Cookies → Christmas on 2026-12-17 sat in both Grubtech subgroups (so in both
categories on every Foodics-fed marketplace) and stayed in Cookies on every
DSO portal until it was moved by hand. Each channel's move is tested here with
its provider mocked — nothing here talks to a portal.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.core.exceptions import BadRequestError
from app.services.aggregators import catalog_sync, session_store
from app.services.catalog import menu_group_service
from app.services.providers import careem_provider, foodics_provider, noon_provider
from app.services.providers.deliveroo_provider import DeliverooClient


def _product(**kw):
    base = dict(
        id=uuid4(),
        sku="FG0151",
        name="Cinnamon Roll Cookies",
        description="Soft cookies",
        translations={"ar": {"name": "كوكيز", "description": "كوكيز طرية"}},
        image_urls=[],
        base_price=Decimal("35"),
        aggregator_price=None,
        product_modifiers=[],
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ── Foodics: take the product out of its old Grubtech subgroup ────────────────


class _NoRowsDb:
    async def execute(self, _stmt):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))


def _foodics_fake(**overrides):
    fake = MagicMock()
    for name in (
        "set_price_tag_product_price",
        "ensure_group_name",
        "ensure_grubtech_subgroup",
        "ensure_product_in_group",
        "remove_product_from_groups",
        "set_product_branch_active",
        "update_product",
    ):
        setattr(fake, name, AsyncMock(return_value=None))
    fake.get_product = AsyncMock(return_value={"modifiers": []})
    fake._grubtech_subgroup_ids = AsyncMock(
        return_value=["sub-cookies", "sub-xmas", "sub-new-in"]
    )
    fake.remove_product_from_groups = AsyncMock(return_value=["sub-cookies"])
    for name, value in overrides.items():
        setattr(fake, name, value)
    return fake


@pytest.fixture
def foodics_parity(monkeypatch):
    product = _product()
    monkeypatch.setattr(
        catalog_sync, "_product_with_options", AsyncMock(return_value=product)
    )
    monkeypatch.setattr(
        menu_group_service,
        "marketplace_scope_for_product",
        AsyncMock(return_value=None),
    )

    def run(fake, *, managed, holding):
        monkeypatch.setattr(foodics_provider, "provider", fake)
        monkeypatch.setattr(
            catalog_sync,
            "_integrator_subgroup_refs",
            AsyncMock(return_value=(set(managed), set(holding))),
        )
        return catalog_sync._foodics_marketplace_parity(
            _NoRowsDb(),
            product,
            "foodics-fg0151",
            subgroup_id="sub-xmas",
            category=SimpleNamespace(
                name="Christmas", name_localized=None, translations={}
            ),
        )

    return run


@pytest.mark.asyncio
async def test_foodics_move_removes_the_old_managed_subgroup_only(foodics_parity):
    fake = _foodics_fake()
    out = await foodics_parity(
        fake,
        # MM manages Cookies + Christmas (+ a POS-ish ref that is no Grubtech
        # subgroup); "New In" is Grubtech's own, MM does not manage it.
        managed={"sub-cookies", "sub-xmas", "not-a-grubtech-group"},
        holding={"sub-xmas"},
    )

    fake.ensure_product_in_group.assert_awaited_once_with("foodics-fg0151", "sub-xmas")
    # Only the stale MANAGED Grubtech subgroup goes — never "New In", never a
    # group outside the Grubtech parent.
    fake.remove_product_from_groups.assert_awaited_once_with(
        "foodics-fg0151", ["sub-cookies"]
    )
    assert out["subgroup"] == "sub-xmas"
    assert out["subgroup_removed"] == ["sub-cookies"]
    # The Foodics category is the POS layout: the move never writes the product.
    fake.update_product.assert_not_awaited()


@pytest.mark.asyncio
async def test_foodics_no_move_reads_nothing_more(foodics_parity):
    fake = _foodics_fake()
    out = await foodics_parity(fake, managed={"sub-xmas"}, holding={"sub-xmas"})
    fake._grubtech_subgroup_ids.assert_not_awaited()
    fake.remove_product_from_groups.assert_not_awaited()
    assert "subgroup_removed" not in out


@pytest.mark.asyncio
async def test_foodics_failed_add_never_removes_the_old_subgroup(foodics_parity):
    """Removing first, or after a failed add, would leave the item in no
    category on every Foodics-fed marketplace."""
    fake = _foodics_fake(
        ensure_product_in_group=AsyncMock(side_effect=RuntimeError("foodics 500"))
    )
    out = await foodics_parity(
        fake, managed={"sub-cookies", "sub-xmas"}, holding={"sub-xmas"}
    )
    fake.remove_product_from_groups.assert_not_awaited()
    assert "error" in out["subgroup"]


@pytest.mark.asyncio
async def test_integrator_subgroup_refs_splits_managed_and_holding(monkeypatch):
    monkeypatch.setattr(
        menu_group_service,
        "integrator_root",
        AsyncMock(return_value=SimpleNamespace(id=uuid4())),
    )
    pid = uuid4()
    rows = [
        ("sub-cookies", True, None),  # old category, product no longer in it
        ("sub-xmas", True, pid),  # new category
        ("sub-retired", False, pid),  # switched-off category: managed, not holding
    ]

    class Db:
        async def execute(self, _stmt):
            return SimpleNamespace(all=lambda: rows)

    managed, holding = await catalog_sync._integrator_subgroup_refs(Db(), pid)
    assert managed == {"sub-cookies", "sub-xmas", "sub-retired"}
    assert holding == {"sub-xmas"}


# ── Careem: create in the new category, delete the old, drop its map row ──────


@pytest.fixture
def careem(monkeypatch):
    calls: list = []
    products = {
        "11": {"products": [{"id": 501, "status": "ACTIVE"}]},  # Cookies
        "22": {"products": []},  # Christmas
    }
    fake = MagicMock()
    fake.list_catalogs = AsyncMock(return_value=[{"id": 9}])
    fake.list_categories = AsyncMock(
        return_value={
            "subCategories": [
                {"id": 11, "name": "Cookies"},
                {"id": 22, "name": "Christmas"},
            ]
        }
    )

    async def list_products(session, company, brand, outlet, cid):
        return products[cid]

    fake.list_catalog_products = AsyncMock(side_effect=list_products)

    async def update(*args, **kwargs):
        calls.append(("update", args[4], kwargs))

    async def delete(*args):
        calls.append(("delete", args[4]))

    fake.update_product = AsyncMock(side_effect=update)
    fake.delete_product = AsyncMock(side_effect=delete)
    monkeypatch.setattr(careem_provider, "provider", fake)
    monkeypatch.setattr(
        "app.services.aggregators.menu_readers._careem_ids",
        AsyncMock(return_value=("c", "b", "o")),
    )
    monkeypatch.setattr(session_store, "load", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        catalog_sync, "_integrator_l1_name", AsyncMock(return_value="Christmas")
    )

    async def create(db, product, branch_id, dry_run, cat_name):
        calls.append(("create", cat_name, dry_run))
        return {"careem_id": 777}

    async def drop(db, *, system, external_ref):
        calls.append(("drop_map", system, external_ref))

    monkeypatch.setattr(catalog_sync, "_create_on_careem", create)
    monkeypatch.setattr(catalog_sync, "_drop_product_map", drop)
    return SimpleNamespace(calls=calls, products=products, fake=fake)


@pytest.mark.asyncio
async def test_careem_move_recreates_then_deletes_old_and_unmaps(careem):
    move = await catalog_sync._careem_category_move(None, _product(), "dso", "501")

    assert careem.calls == [
        ("create", "Christmas", False),
        # The old item was on sale, so the INACTIVE create is put back on sale.
        ("update", 777, {"status": "ACTIVE"}),
        ("delete", "501"),
        ("drop_map", "careem", "501"),
    ]
    assert move["from"] == "Cookies" and move["to"] == "Christmas"
    assert move["careem_id"] == 777 and move["old_careem_id"] == "501"


@pytest.mark.asyncio
async def test_careem_move_keeps_an_inactive_item_inactive(careem):
    careem.products["11"] = {"products": [{"id": 501, "status": "INACTIVE"}]}
    await catalog_sync._careem_category_move(None, _product(), "dso", "501")
    assert [c[0] for c in careem.calls] == ["create", "delete", "drop_map"]


@pytest.mark.asyncio
async def test_careem_item_already_in_its_category_is_left_alone(careem):
    careem.products["22"] = {"products": [{"id": 501, "status": "ACTIVE"}]}
    careem.products["11"] = {"products": []}
    assert (
        await catalog_sync._careem_category_move(None, _product(), "dso", "501") is None
    )
    assert careem.calls == []


@pytest.mark.asyncio
async def test_careem_failed_create_deletes_nothing(careem, monkeypatch):
    async def no_id(*args):
        careem.calls.append(("create",))
        return {"careem_id": None}

    monkeypatch.setattr(catalog_sync, "_create_on_careem", no_id)
    with pytest.raises(BadRequestError):
        await catalog_sync._careem_category_move(None, _product(), "dso", "501")
    assert careem.calls == [("create",)]


@pytest.mark.asyncio
async def test_careem_failed_delete_after_create_is_reported_not_raised(careem):
    """Raising here would roll back the new item's mapping, and the next sync
    would create the item a third time."""
    careem.fake.delete_product = AsyncMock(side_effect=RuntimeError("careem 502"))
    move = await catalog_sync._careem_category_move(None, _product(), "dso", "501")
    assert move["careem_id"] == 777
    assert "delete it on the portal" in move["delete_error"]
    assert careem.calls[-1] == ("drop_map", "careem", "501")


@pytest.mark.asyncio
async def test_careem_missing_target_category_is_reported_not_moved(careem):
    careem.fake.list_categories = AsyncMock(
        return_value={"subCategories": [{"id": 11, "name": "Cookies"}]}
    )
    move = await catalog_sync._careem_category_move(None, _product(), "dso", "501")
    assert "warning" in move and move["from"] == "Cookies"
    assert careem.calls == []


@pytest.mark.asyncio
async def test_careem_drop_product_map_deletes_the_id_keyed_row():
    seen: list = []

    class Db:
        async def execute(self, stmt):
            seen.append(stmt)

        async def flush(self):
            seen.append("flush")

    await catalog_sync._drop_product_map(Db(), system="careem", external_ref="501")
    sql = str(seen[0].compile(compile_kwargs={"literal_binds": True}))
    assert sql.startswith("DELETE FROM external_item_map")
    assert "'careem'" in sql and "'501'" in sql and "'product'" in sql
    assert seen[1] == "flush"


@pytest.mark.asyncio
async def test_careem_enrich_returns_after_a_move(monkeypatch):
    """A moved item was re-created with its full card; the old id it would
    otherwise PUT to no longer exists."""
    product = _product()
    branch = SimpleNamespace(id="dso", has_foodics=False, aggregators=["careem"])

    class Db:
        def __init__(self):
            self.answers = [product, [branch]]

        async def execute(self, _stmt):
            value = self.answers.pop(0)
            if isinstance(value, list):
                return SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: value)
                )
            return SimpleNamespace(scalar_one_or_none=lambda: value)

    monkeypatch.setattr(catalog_sync, "_ensure_write_enabled", lambda: None)
    monkeypatch.setattr(
        catalog_sync, "_careem_numeric_ref_for", AsyncMock(return_value="501")
    )
    monkeypatch.setattr(
        catalog_sync,
        "_careem_category_move",
        AsyncMock(
            return_value={"from": "Cookies", "to": "Christmas", "careem_id": 777}
        ),
    )
    fake = MagicMock()
    fake.update_product = AsyncMock()
    monkeypatch.setattr(careem_provider, "provider", fake)

    out = await catalog_sync.enrich_existing_item(
        Db(), product_id=product.id, target="careem", dry_run=False
    )
    assert out["careem_id"] == 777
    assert out["fields"] == {"action": "moved"}
    fake.update_product.assert_not_awaited()


# ── noon: the item edit carries the new categoryCode ──────────────────────────

_NOON_DETAILS = {
    "data": {
        "categories": [
            {"categoryCode": "CAT-COOKIES", "nameEn": "Cookies"},
            {"categoryCode": "CAT-XMAS", "nameEn": "Christmas"},
        ],
        "items": [
            {
                "itemCode": "IT-1",
                "nameEn": "Cinnamon Roll Cookies",
                "categoryCode": "CAT-COOKIES",
            }
        ],
    }
}


def test_noon_category_move_resolves_the_new_code_by_name():
    item = _NOON_DETAILS["data"]["items"][0]
    assert catalog_sync._noon_category_move(_NOON_DETAILS, item, "christmas") == {
        "from_code": "CAT-COOKIES",
        "to_code": "CAT-XMAS",
        "to": "christmas",
    }
    assert catalog_sync._noon_category_move(_NOON_DETAILS, item, "Cookies") is None
    assert catalog_sync._noon_category_move(_NOON_DETAILS, item, None) is None
    missing = catalog_sync._noon_category_move(_NOON_DETAILS, item, "Easter")
    assert missing["to_code"] is None and "warning" in missing


@pytest.mark.parametrize(
    ("l1_name", "expected_code"), [("Christmas", "CAT-XMAS"), ("Cookies", None)]
)
@pytest.mark.asyncio
async def test_noon_enrich_stages_the_category_move(
    monkeypatch, l1_name, expected_code
):
    product = _product()

    class Db:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: product)

    monkeypatch.setattr(catalog_sync, "_ensure_write_enabled", lambda: None)
    monkeypatch.setattr(session_store, "load", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        catalog_sync, "_integrator_l1_name", AsyncMock(return_value=l1_name)
    )
    fake = MagicMock()
    fake.list_menus = AsyncMock(
        return_value={"data": [{"menuCode": "M1", "menuName": "Melting Moments"}]}
    )
    fake.get_menu_details = AsyncMock(return_value=_NOON_DETAILS)
    fake.update_menu_item = AsyncMock()
    monkeypatch.setattr(noon_provider, "provider", fake)

    out = await catalog_sync.enrich_existing_item(
        Db(), product_id=product.id, target="noon", dry_run=False
    )

    kwargs = fake.update_menu_item.await_args.kwargs
    assert kwargs["category_code"] == expected_code
    # noon stages; publishing is a console approval.
    assert kwargs["publish"] is False
    assert ("category" in out["fields"]) is (expected_code is not None)


@pytest.mark.asyncio
async def test_noon_update_menu_item_sends_category_code(monkeypatch):
    client = noon_provider.NoonClient()
    sent = {}

    async def fake_request(session, method, url, *, headers=None, json_body=None):
        sent.update(json_body)
        return {}

    monkeypatch.setattr(client, "request_json", fake_request)
    monkeypatch.setattr(client, "_rms_headers", lambda s: {})
    await client.update_menu_item(
        object(),
        menu_code="M1",
        item=_NOON_DETAILS["data"]["items"][0],
        category_code="CAT-XMAS",
        publish=False,
    )
    assert sent["categoryCode"] == "CAT-XMAS"
    assert sent["itemCode"] == "IT-1"


# ── Deliveroo DSO: unlink from the old category, link into the new ───────────


def _draft(categories, item_id="itm-1"):
    return {
        "drn_id": "draft-1",
        "name": "Melting Moments",
        "updated_at": "1",
        "menu": {
            "items": [
                {
                    "id": item_id,
                    "plu": "FG0151",
                    "name": {"en": "Cinnamon Roll Cookies"},
                    "price_info": {"price": 3500},
                }
            ],
            "categories": categories,
        },
    }


async def _upsert(draft, category_name="Christmas"):
    captured = {}

    async def fake_patch(self, sess, draft_id, body):
        captured["body"] = body
        return {}

    client = DeliverooClient()
    original = DeliverooClient.selfserve_patch_draft
    DeliverooClient.selfserve_patch_draft = fake_patch
    try:
        result = await client.selfserve_upsert_item(
            object(),
            draft=draft,
            name_en="Cinnamon Roll Cookies",
            plu="FG0151",
            category_name=category_name,
        )
    finally:
        DeliverooClient.selfserve_patch_draft = original
    return result, captured["body"]["menu"]["categories"]


@pytest.mark.asyncio
async def test_deliveroo_existing_item_moves_between_categories():
    result, cats = await _upsert(
        _draft(
            [
                {"id": "c1", "name": {"en": "Cookies"}, "item_ids": ["x", "itm-1"]},
                {"id": "c2", "name": {"en": "Christmas"}, "item_ids": ["y"]},
            ]
        )
    )
    assert cats[0]["item_ids"] == ["x"]
    assert cats[1]["item_ids"] == ["y", "itm-1"]
    assert result["category_moved"] is True
    assert result["category"].startswith("moved from ['cookies']")


@pytest.mark.asyncio
async def test_deliveroo_move_into_a_new_category_creates_it():
    result, cats = await _upsert(
        _draft([{"id": "c1", "name": {"en": "Cookies"}, "item_ids": ["itm-1"]}])
    )
    assert cats[0]["item_ids"] == []
    assert cats[1]["name"]["en"] == "Christmas"
    assert cats[1]["item_ids"] == ["itm-1"]
    assert result["category_moved"] is True


@pytest.mark.asyncio
async def test_deliveroo_item_already_in_its_category_is_untouched():
    result, cats = await _upsert(
        _draft(
            [
                {"id": "c1", "name": {"en": "Cookies"}, "item_ids": ["x"]},
                {"id": "c2", "name": {"en": "Christmas"}, "item_ids": ["itm-1"]},
            ]
        )
    )
    assert cats[1]["item_ids"] == ["itm-1"]
    assert result["category"] == "already linked"
    assert result["category_moved"] is False


@pytest.mark.asyncio
async def test_deliveroo_never_unlinks_into_no_category():
    """No category to link into (and none can be created in this draft's
    shape): the item stays where it is — deliveroo drops an unlisted item."""
    result, cats = await _upsert(
        _draft([{"id": "c1", "name": {"en": "Cookies"}, "items": ["itm-1"]}])
    )
    assert cats[0]["items"] == ["itm-1"]
    assert result["category_moved"] is False
    assert result["category"].startswith("warning: not moved")


# ── Keeta DSO: the handoff says a move is needed, with the worker steps ───────


def _keeta_raw(*, status=0, cat_ids=(111,), shop="1644170195"):
    return {
        "shopId": shop,
        "categories": [
            {"id": 111, "name": "Cookies"},
            {"id": 222, "name": "Christmas"},
        ],
        "spus": [
            {
                "id": 9001,
                "name": "Cinnamon Roll Cookies",
                "status": status,
                "shopCategoryIdList": list(cat_ids),
            }
        ],
    }


def _keeta_move(raw, category_name="Christmas"):
    return catalog_sync.keeta_category_move(
        raw,
        shop_id="1644170195",
        product_name="Cinnamon Roll Cookies",
        sku="FG0151",
        category_name=category_name,
        branch_ref="DSO",
        image_url="https://storage.example/fg0151.jpg",
    )


def test_keeta_move_of_an_off_shelf_item_lists_every_worker_step():
    move = _keeta_move(_keeta_raw(status=0))
    assert move["from"] == "Cookies" and move["to"] == "Christmas"
    assert move["to_category_id"] == "222"
    assert move["off_shelf"] is True
    steps = move["steps"]
    assert steps[0] == (
        "aggregator-bootstrap delete-keeta-item --shop-id 1644170195 --spu-id 9001"
    )
    assert "--sku FG0151 --branch DSO" in steps[1]
    assert "create-keeta-sized-item --shop-id 1644170195 --category-id 222" in steps[2]
    assert "set-keeta-item-status" in steps[3] and "--unavailable" in steps[3]
    assert "set-keeta-image" in steps[4]


def test_keeta_move_of_an_on_shelf_item_skips_the_off_shelf_step():
    steps = _keeta_move(_keeta_raw(status=1))["steps"]
    assert not any("set-keeta-item-status" in s for s in steps)


def test_keeta_item_in_its_category_or_not_on_the_shop_needs_no_move():
    assert _keeta_move(_keeta_raw(cat_ids=(222,))) is None
    raw = _keeta_raw()
    raw["spus"] = []
    assert _keeta_move(raw) is None


def test_keeta_read_of_another_shop_is_unchecked_not_guessed():
    assert "unchecked" in _keeta_move(_keeta_raw(shop="1644336388"))


def test_keeta_missing_category_is_flagged():
    move = _keeta_move(_keeta_raw(), category_name="Easter")
    assert move["to_category_id"] is None and "warning" in move


@pytest.mark.asyncio
async def test_keeta_handoff_reports_the_move(monkeypatch):
    product = _product()

    class Db:
        def __init__(self):
            self.answers = [
                SimpleNamespace(scalar_one=lambda: product),
                SimpleNamespace(scalar_one_or_none=lambda: "DSO"),
                SimpleNamespace(
                    scalar_one_or_none=lambda: SimpleNamespace(raw=_keeta_raw())
                ),
            ]

        async def execute(self, _stmt):
            return self.answers.pop(0)

    monkeypatch.setattr(
        catalog_sync, "_non_foodics_branch_id", AsyncMock(return_value="dso")
    )
    monkeypatch.setattr(
        "app.services.aggregators.menu_readers._keeta_outlet_id",
        AsyncMock(return_value="1644170195"),
    )
    out = await catalog_sync._keeta_handoff(
        Db(), product_id=product.id, sku="FG0151", l1_name="Christmas"
    )
    assert out["handoff"].startswith("VM worker: MOVE")
    assert out["move"]["spu_id"] == "9001"


@pytest.mark.asyncio
async def test_keeta_handoff_check_failure_keeps_the_plain_handoff(monkeypatch):
    class Db:
        async def execute(self, _stmt):
            raise RuntimeError("db down")

    out = await catalog_sync._keeta_handoff(
        Db(), product_id=uuid4(), sku="FG0151", l1_name="Christmas"
    )
    assert out["handoff"] == catalog_sync._KEETA_HANDOFF
    assert out["category_check"].startswith("error")


@pytest.mark.asyncio
async def test_sync_product_asks_keeta_about_the_l1_category(monkeypatch):
    """sync_product hands keeta the product's integrator category so the
    handoff can tell a create from a move."""
    dso = uuid4()
    product = _product()

    class Db:
        def __init__(self):
            self.answers = [
                product,
                [SimpleNamespace(id=dso, has_foodics=False, aggregators=["keeta"])],
            ]

        async def execute(self, _stmt):
            value = self.answers.pop(0)
            if isinstance(value, list):
                return SimpleNamespace(scalars=lambda: iter(value))
            return SimpleNamespace(scalar_one_or_none=lambda: value)

        async def commit(self):
            pass

        async def rollback(self):
            pass

    monkeypatch.setattr(catalog_sync, "_ensure_write_enabled", lambda: None)
    monkeypatch.setattr(
        menu_group_service,
        "integrator_l1_group_for_product",
        AsyncMock(return_value=SimpleNamespace(reference="sub-xmas", name="Christmas")),
    )
    monkeypatch.setattr(
        menu_group_service,
        "marketplace_scope_for_product",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(catalog_sync, "_is_mapped", AsyncMock(return_value=False))
    handoff = AsyncMock(return_value={"handoff": "move"})
    monkeypatch.setattr(catalog_sync, "_keeta_handoff", handoff)

    res = await catalog_sync.sync_product(Db(), product_id=product.id, dry_run=True)
    assert res["keeta"] == {"handoff": "move"}
    assert handoff.await_args.kwargs["l1_name"] == "Christmas"
    assert handoff.await_args.kwargs["sku"] == "FG0151"
