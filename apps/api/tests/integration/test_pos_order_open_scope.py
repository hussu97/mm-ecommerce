"""
Opening a check is scoped to the caller's branch and that branch's things.

`POST /pos/orders` took `branch_id`, `till_id`, `device_id` and `table_id` from
the body. The till had an owner check; nothing tied any of them to the branch
or the caller to the branch. So anyone with register access could ring a check
up at a shop they do not work at, file it against another branch's terminal,
or seat it at another branch's table — and the register, the console and the
MCP server all reach this route.

The local-first counter sync does not come through here: it takes the branch
from the paired device and checks the till against it already
(`counter_ingest_service`).

Real Postgres; the branches, devices and cashiers come from the till test.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.deps import get_current_active_user, get_db
from app.models.order import Order
from app.models.pos_table import PosTable, Section
from app.models.role import Role
from app.models.till import Till
from app.models.user import User
from app.pos_main import app as pos_app
from tests.integration.test_till_open_scope import (  # noqa: F401 — fixtures
    Session,
    _open,
    pytestmark,
    world,
)


@pytest.fixture
async def shop(Session, world):  # noqa: F811
    """`world`, plus a table at each branch; removes the checks it opened."""
    async with Session() as s:
        for key in ("a", "b"):
            section = Section(branch_id=world[key]["branch"], name="Floor")
            s.add(section)
            await s.flush()
            table = PosTable(section_id=section.id, name=f"T-{key}")
            s.add(table)
            await s.flush()
            world[key]["section"] = section.id
            world[key]["table"] = table.id
        await s.commit()
    yield world
    branches = [world["a"]["branch"], world["b"]["branch"]]
    async with Session() as s:
        await s.execute(Order.__table__.delete().where(Order.branch_id.in_(branches)))
        await s.execute(
            PosTable.__table__.delete().where(
                PosTable.id.in_([world["a"]["table"], world["b"]["table"]])
            )
        )
        await s.execute(
            Section.__table__.delete().where(Section.branch_id.in_(branches))
        )
        await s.commit()


async def _ring(Session, user_id, body):  # noqa: F811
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
        email="cashier@example.com",
        is_active=True,
        is_staff=True,
        is_admin=False,
        role=Role(name="cashier", permissions=["pos.register.access"]),
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=pos_app), base_url="http://testserver"
        ) as client:
            return await client.post(
                "/api/v1/pos/orders",
                json={k: str(v) if v is not None else None for k, v in body.items()},
            )
    finally:
        pos_app.dependency_overrides.clear()


async def _my_till(Session, place):  # noqa: F811
    opened = await _open(Session, place["user"], place["branch"], place["device"])
    assert opened.status_code == 201, opened.text
    return uuid.UUID(opened.json()["id"])


async def test_a_cashier_opens_a_check_at_their_own_branch(Session, shop):  # noqa: F811
    a = shop["a"]
    till = await _my_till(Session, a)
    resp = await _ring(
        Session,
        a["user"],
        {
            "branch_id": a["branch"],
            "till_id": till,
            "device_id": a["device"],
            "table_id": a["table"],
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["branch_id"] == str(a["branch"])


async def test_not_at_a_branch_the_cashier_does_not_work_at(Session, shop):  # noqa: F811
    resp = await _ring(Session, shop["a"]["user"], {"branch_id": shop["b"]["branch"]})
    assert resp.status_code == 403
    assert "not assigned to this branch" in resp.json()["detail"]


async def test_not_into_a_till_at_another_branch(Session, shop):  # noqa: F811
    """An admin-free path to it: the cashier's own till, but at branch A, used
    for a check at branch B they also work at."""
    a, b = shop["a"], shop["b"]
    till = await _my_till(Session, a)
    async with Session() as s:
        from app.models.role import UserBranch

        s.add(UserBranch(user_id=a["user"], branch_id=b["branch"]))
        await s.commit()
    resp = await _ring(Session, a["user"], {"branch_id": b["branch"], "till_id": till})
    assert resp.status_code == 403
    assert "another branch" in resp.json()["detail"]
    async with Session() as s:
        assert (await s.get(Till, till)).branch_id == a["branch"]


async def test_not_on_another_branchs_terminal(Session, shop):  # noqa: F811
    a, b = shop["a"], shop["b"]
    resp = await _ring(
        Session, a["user"], {"branch_id": a["branch"], "device_id": b["device"]}
    )
    assert resp.status_code == 403
    assert "not a register at this branch" in resp.json()["detail"]


async def test_not_at_another_branchs_table(Session, shop):  # noqa: F811
    a, b = shop["a"], shop["b"]
    resp = await _ring(
        Session, a["user"], {"branch_id": a["branch"], "table_id": b["table"]}
    )
    assert resp.status_code == 403
    assert "table is not at this branch" in resp.json()["detail"]

    unknown = await _ring(
        Session, a["user"], {"branch_id": a["branch"], "table_id": uuid.uuid4()}
    )
    assert unknown.status_code == 403
