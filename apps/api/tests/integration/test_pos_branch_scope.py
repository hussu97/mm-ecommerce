"""
Register routes that take a branch from the request check it.

After `/tills/open` and `/pos/orders`, the rest of the register surface that
read a `branch_id` from the query string or body and used it as given:

* writes — marking a product or modifier option in or out at a branch, moving
  a local check to the server (`/pos/counter/promote`), and the employee-code
  check (which answers with a colleague's name and allowance);
* reads — the order list, the dispatch board, open checks, the terminals and
  stock dashboards, and the sales forecast. A cashier holds `orders.read`, so
  the order list handed any of them every branch's orders, customer phones
  included.

The rule is `access_service.branch_filter`: a named branch must be one of the
caller's; no branch means all of them for an estate-wide caller (console admin,
super-admin role) and the caller's own for everyone else.

Console configuration routes (branches, devices, printers, kitchen flows,
promotions, staff, settings, menu groups) take a branch too, but to say *what*
is being configured; their permissions are estate-wide by design.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient

from app.core.deps import get_current_active_user, get_db
from app.models.role import Role
from app.models.user import User
from app.pos_main import app as pos_app
from tests.integration.test_pos_order_open_scope import (  # noqa: F401 — fixtures
    _ring,
    shop,
)
from tests.integration.test_till_open_scope import (  # noqa: F401 — fixtures
    Session,
    pytestmark,
    world,
)

PERMISSIONS = [
    "pos.register.access",
    "orders.read",
    "dashboard.access",
    "reports.sales",
    "pos.products.availability",
    "catalogue.manage",
    "pos.promotions.apply",
]


async def _call(Session, user_id, method, path, **kwargs):  # noqa: F811
    """One request to the POS app as a branch-bound staff member holding every
    permission these routes ask for — so only the branch can refuse it."""

    async def db():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    pos_app.dependency_overrides[get_db] = db
    pos_app.dependency_overrides[get_current_active_user] = lambda: User(
        id=user_id,
        email="manager@example.com",
        is_active=True,
        is_staff=True,
        is_admin=False,
        role=Role(name="manager", permissions=PERMISSIONS),
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=pos_app), base_url="http://testserver"
        ) as client:
            return await client.request(method, "/api/v1" + path, **kwargs)
    finally:
        pos_app.dependency_overrides.clear()


async def test_reads_refuse_a_branch_the_caller_does_not_work_at(Session, shop):  # noqa: F811
    a, b = shop["a"], shop["b"]
    for path in (
        "/pos/orders",
        "/pos/orders/dispatch/board",
        "/pos/kitchen/open-checks",
        "/pos/dashboard/devices",
        "/pos/dashboard/inventory",
        "/pos/reports/sales-predictions",
    ):
        theirs = await _call(
            Session, a["user"], "GET", path, params={"branch_id": str(b["branch"])}
        )
        assert theirs.status_code == 403, (path, theirs.text)
        mine = await _call(
            Session, a["user"], "GET", path, params={"branch_id": str(a["branch"])}
        )
        assert mine.status_code == 200, (path, mine.text)


async def test_with_no_branch_a_branch_bound_caller_sees_only_their_own(Session, shop):  # noqa: F811
    a, b = shop["a"], shop["b"]
    mine = await _ring(Session, a["user"], {"branch_id": a["branch"]})
    theirs = await _ring(Session, b["user"], {"branch_id": b["branch"]})
    assert mine.status_code == theirs.status_code == 201

    listed = await _call(
        Session, a["user"], "GET", "/pos/orders", params={"limit": 500}
    )
    assert listed.status_code == 200, listed.text
    ids = {o["id"] for o in listed.json()}
    assert mine.json()["id"] in ids
    assert theirs.json()["id"] not in ids
    assert {o["branch_id"] for o in listed.json()} <= {str(a["branch"])}

    devices = await _call(Session, a["user"], "GET", "/pos/dashboard/devices")
    assert devices.status_code == 200, devices.text
    assert str(b["branch"]) not in devices.text

    # One branch's forecast or the estate's; the estate is not this caller's.
    forecast = await _call(Session, a["user"], "GET", "/pos/reports/sales-predictions")
    assert forecast.status_code == 403


async def test_availability_at_another_branch_is_refused_even_with_catalogue_manage(
    Session,  # noqa: F811
    shop,  # noqa: F811
):
    """The cashier role carries `catalogue.manage`, so it cannot be the waiver."""
    a, b = shop["a"], shop["b"]
    product = await _call(
        Session,
        a["user"],
        "PUT",
        f"/products/{uuid.uuid4()}/availability",
        json={"branch_id": str(b["branch"]), "is_in_stock": False},
    )
    assert product.status_code == 403, product.text
    option = await _call(
        Session,
        a["user"],
        "PUT",
        f"/products/modifier-options/{uuid.uuid4()}/availability",
        json={"branch_id": str(b["branch"]), "is_in_stock": False},
    )
    assert option.status_code == 403, option.text

    # At their own branch the branch is fine; the made-up product is not.
    own = await _call(
        Session,
        a["user"],
        "PUT",
        f"/products/{uuid.uuid4()}/availability",
        json={"branch_id": str(a["branch"]), "is_in_stock": False},
    )
    assert own.status_code == 404, own.text


async def test_employee_code_check_is_refused_at_another_branch(Session, shop):  # noqa: F811
    a, b = shop["a"], shop["b"]
    resp = await _call(
        Session,
        a["user"],
        "POST",
        "/pos/promotions/employee-code",
        json={
            "promotion_id": str(uuid.uuid4()),
            "branch_id": str(b["branch"]),
            "code": "x",
        },
    )
    assert resp.status_code == 403, resp.text


async def test_promoting_a_check_is_scoped_like_opening_one(Session, shop):  # noqa: F811
    a, b = shop["a"], shop["b"]
    headers = {"X-App-Build": "999999"}

    at_their_branch = await _call(
        Session,
        a["user"],
        "POST",
        "/pos/counter/promote",
        headers=headers,
        json={"id": str(uuid.uuid4()), "branch_id": str(b["branch"])},
    )
    assert at_their_branch.status_code == 403, at_their_branch.text
    assert "not assigned to this branch" in at_their_branch.text

    on_their_ipad = await _call(
        Session,
        a["user"],
        "POST",
        "/pos/counter/promote",
        headers=headers,
        json={
            "id": str(uuid.uuid4()),
            "branch_id": str(a["branch"]),
            "device_id": str(b["device"]),
        },
    )
    assert on_their_ipad.status_code == 403, on_their_ipad.text
    assert "not a register at this branch" in on_their_ipad.text
